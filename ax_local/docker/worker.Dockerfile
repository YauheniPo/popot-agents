FROM --platform=$BUILDPLATFORM python-base AS build-versions
WORKDIR /build
COPY pyproject.toml ./
COPY ax_local/cluster/build_versions.py ax_local/cluster/build_versions.py
RUN python ax_local/cluster/build_versions.py > /build-versions.env

FROM --platform=$BUILDPLATFORM go-base AS ax-runner

ARG TARGETOS
ARG TARGETARCH
COPY --from=build-versions /build-versions.env /build-versions.env
RUN . /build-versions.env \
    && git clone --depth 1 --branch "$AX_VERSION" https://github.com/google/ax.git /src/ax \
    && test "$(git -C /src/ax rev-parse HEAD)" = "$AX_COMMIT"
WORKDIR /src/ax
RUN CGO_ENABLED=0 GOOS="$TARGETOS" GOARCH="$TARGETARCH" \
    go build -trimpath -o /ax-task-runner ./cmd/ax-task-runner

FROM python-base
LABEL com.popot.project="popot-agents"
COPY --from=build-versions /build-versions.env /tmp/build-versions.env
RUN . /tmp/build-versions.env \
    && mkdir -p /etc/postgresql-common \
    && echo 'create_main_cluster = false' > /etc/postgresql-common/createcluster.conf \
    && apt-get update && apt-get install -y --no-install-recommends \
    "postgresql-$POSTGRES_VERSION" \
    bash build-essential ca-certificates curl git jq pkg-config ripgrep rsync unzip \
    && ln -s "/usr/lib/postgresql/$POSTGRES_VERSION/bin/initdb" /usr/local/bin/initdb \
    && ln -s "/usr/lib/postgresql/$POSTGRES_VERSION/bin/postgres" /usr/local/bin/postgres \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml ./
RUN python -m pip install --no-cache-dir --only-binary=:all: --upgrade pip==26.3 \
    && python -m pip install --no-cache-dir --only-binary=:all: \
        --group ci --group browser
COPY --from=node-worker /usr/local/bin/node /usr/local/bin/node
COPY --from=node-worker /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY --from=go-base /usr/local/go /usr/local/go
ENV PATH=/usr/local/go/bin:$PATH
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN python -m playwright install --with-deps chromium \
    && chmod -R a+rX /opt/playwright \
    && rm -rf /var/lib/apt/lists/*
# AX remaps image ownership; use its writable durable workspace for both HOME
# and passwd lookups (Ansible expands ~agent independently of the environment).
RUN mkdir /workspace && useradd --no-create-home --home-dir /workspace --uid 10001 agent \
    && mkdir -m 0700 /run/popot
COPY --from=ax-runner /ax-task-runner /usr/local/bin/ax-task-runner
COPY --from=ax-runner /src/ax/cmd/ax-task-runner/antigravity_bootstrap.py /usr/local/bin/antigravity_bootstrap.py
COPY popot_agents/__init__.py popot_agents/tools.py popot_agents/runtime_config.py popot_agents/role_env.py /app/popot_agents/
COPY popot_agents/skills.py /app/popot_agents/
COPY popot_agents/prompts.py /app/popot_agents/
COPY popot_agents/progress.py popot_agents/network.py /app/popot_agents/
COPY popot_agents/telemetry.py /app/popot_agents/
COPY popot_agents/pr_checks.py popot_agents/pr_readiness.py popot_agents/work_evidence.py popot_agents/child_results.py /app/popot_agents/
COPY popot_agents/workflow_config.py /app/popot_agents/
COPY popot_agents/artifacts.py /app/popot_agents/
COPY popot_agents/repository_handoff.py /app/popot_agents/
COPY skills /app/skills
COPY popot_agents/worker /app/popot_agents/worker
RUN npm ci --prefix /app/popot_agents/worker/pi --omit=optional --ignore-scripts --no-audit --no-fund
COPY ax_local/__init__.py /app/ax_local/
COPY ax_local/worker /app/ax_local/worker
COPY config/runtime.json /app/config/runtime.json
COPY memory/config.json /app/memory/config.json
COPY config/prompts /app/config/prompts
COPY evals/__init__.py evals/runtime.py evals/trace_analysis.py evals/rating_policy.py evals/rating-policy.json evals/operator_tools.py evals/config.json /app/evals/
RUN python -c 'import popot_agents.worker.pi_session, ax_local.worker.entrypoint'
ENV PYTHONPATH=/app
ENTRYPOINT ["/usr/local/bin/ax-task-runner"]
