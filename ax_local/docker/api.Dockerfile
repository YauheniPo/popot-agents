# Named build contexts cannot carry a tag, so the pinned Go image is also
# passed as an argument to keep every FROM reference versioned.
ARG GO_IMAGE=golang:1.27.3-bookworm
FROM --platform=$BUILDPLATFORM python-base AS build-versions
WORKDIR /build
COPY pyproject.toml ./
COPY ax_local/cluster/build_versions.py ax_local/cluster/build_versions.py
RUN python ax_local/cluster/build_versions.py > /build-versions.env

FROM --platform=$BUILDPLATFORM go-base AS ax-cli

ARG TARGETOS
ARG TARGETARCH
COPY --from=build-versions /build-versions.env /build-versions.env
RUN . /build-versions.env \
    && git clone --depth 1 --branch "$AX_VERSION" https://github.com/google/ax.git /src/ax \
    && test "$(git -C /src/ax rev-parse HEAD)" = "$AX_COMMIT"
WORKDIR /src/ax
RUN . /build-versions.env && CGO_ENABLED=0 GOOS="$TARGETOS" GOARCH="$TARGETARCH" \
    go build -trimpath -ldflags "-X github.com/google/ax/internal/version.Version=$AX_VERSION" -o /ax ./cmd/ax

FROM --platform=$BUILDPLATFORM ${GO_IMAGE} AS substrate-cli
ARG TARGETOS
ARG TARGETARCH
COPY --from=build-versions /build-versions.env /build-versions.env
RUN . /build-versions.env \
    && git clone --depth 1 --branch "$SUBSTRATE_VERSION" https://github.com/agent-substrate/substrate.git /src/substrate \
    && git -C /src/substrate checkout "$SUBSTRATE_COMMIT" \
    && test "$(git -C /src/substrate rev-parse HEAD)" = "$SUBSTRATE_COMMIT"
WORKDIR /src/substrate
RUN . /build-versions.env && CGO_ENABLED=0 GOOS="$TARGETOS" GOARCH="$TARGETARCH" \
    go build -mod=vendor -trimpath -o /kubectl-ate ./cmd/kubectl-ate

FROM python-base
LABEL com.popot.project="popot-agents"
ARG TARGETARCH
COPY --from=build-versions /build-versions.env /build-versions.env
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN . /build-versions.env \
    && curl --proto '=https' --proto-redir '=https' -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl" \
      -o /usr/local/bin/kubectl \
    && curl --proto '=https' --proto-redir '=https' -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${TARGETARCH}/kubectl.sha256" \
      -o /tmp/kubectl.sha256 \
    && printf '%s  %s\n' "$(cat /tmp/kubectl.sha256)" /usr/local/bin/kubectl | sha256sum -c - \
    && chmod +x /usr/local/bin/kubectl \
    && rm /tmp/kubectl.sha256
WORKDIR /app
COPY pyproject.toml ./
RUN python -m pip install --no-cache-dir --only-binary=:all: --upgrade pip==26.3 \
    && python -m pip install --no-cache-dir --only-binary=:all: --group build --group orchestrator --group ax
COPY --from=ax-cli /ax /usr/local/bin/ax
COPY --from=substrate-cli /kubectl-ate /usr/local/bin/kubectl-ate
COPY popot_agents/__init__.py popot_agents/tools.py popot_agents/runtime_config.py popot_agents/role_env.py /app/popot_agents/
COPY popot_agents/skills.py /app/popot_agents/
COPY popot_agents/prompts.py /app/popot_agents/
COPY popot_agents/progress.py popot_agents/network.py /app/popot_agents/
COPY popot_agents/telemetry.py /app/popot_agents/
COPY popot_agents/pr_checks.py popot_agents/work_evidence.py popot_agents/child_results.py /app/popot_agents/
COPY popot_agents/artifacts.py /app/popot_agents/
COPY popot_agents/repository_handoff.py /app/popot_agents/
COPY popot_agents/workflow_config.py /app/popot_agents/
COPY skills /app/skills
COPY popot_agents/orchestrator /app/popot_agents/orchestrator
COPY ax_local/__init__.py ax_local/config.py ax_local/config.json /app/ax_local/
COPY ax_local/api /app/ax_local/api
COPY ax_local/worker/__init__.py ax_local/worker/remote_client.py /app/ax_local/worker/
COPY popot_agents/worker/__init__.py popot_agents/worker/cognee_memory.py popot_agents/worker/verification.py \
    popot_agents/worker/harness2.py popot_agents/worker/turn_memory.py \
    popot_agents/worker/task_contract.py popot_agents/worker/user_input.py popot_agents/worker/model_transport.py /app/popot_agents/worker/
COPY ax_local/omniroute.py ax_local/resource_config.py /app/ax_local/
COPY ax_local/cluster/holmes.py ax_local/cluster/build_versions.py /app/ax_local/cluster/
COPY ax_local/holmes /app/ax_local/holmes
COPY pyproject.toml /app/pyproject.toml
COPY config /app/config
COPY memory/config.json /app/memory/config.json
COPY evals/config.json evals/metrics.py /app/evals/
ENV PYTHONPATH=/app
EXPOSE 8002
CMD ["python", "-u", "-m", "ax_local.api.server"]
