FROM --platform=$BUILDPLATFORM python-base AS build-versions
WORKDIR /build
COPY pyproject.toml ./
COPY ax_local/cluster/build_versions.py ax_local/cluster/build_versions.py
# Keep unrelated service pins out of the expensive OS and browser layers.
RUN python ax_local/cluster/build_versions.py > /pins \
    && grep '^POSTGRES_VERSION=' /pins > /build-versions.env \
    && sed '/^\[tool\./,$d' pyproject.toml > /dependencies.toml

FROM python-base
LABEL com.popot.project="popot-agents"
COPY --from=build-versions /build-versions.env /tmp/build-versions.env
RUN . /tmp/build-versions.env \
    && mkdir -p /etc/postgresql-common \
    && echo 'create_main_cluster = false' > /etc/postgresql-common/createcluster.conf \
    && apt-get update && apt-get install -y --no-install-recommends \
    "postgresql-$POSTGRES_VERSION" \
    bash build-essential ca-certificates curl git jq pkg-config ripgrep rsync shellcheck unzip \
    && ln -s "/usr/lib/postgresql/$POSTGRES_VERSION/bin/initdb" /usr/local/bin/initdb \
    && ln -s "/usr/lib/postgresql/$POSTGRES_VERSION/bin/postgres" /usr/local/bin/postgres \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=build-versions /dependencies.toml pyproject.toml
RUN python -m pip install --no-cache-dir --only-binary=:all: --upgrade pip==26.3 \
    && python -m pip install --no-cache-dir --only-binary=:all: \
        --group ci --group browser --group selective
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
COPY popot_agents/worker/pi/package*.json /app/popot_agents/worker/pi/
RUN npm ci --prefix /app/popot_agents/worker/pi --omit=optional --ignore-scripts --no-audit --no-fund
COPY pyproject.toml ./
COPY popot_agents/__init__.py popot_agents/tools.py popot_agents/runtime_config.py popot_agents/role_env.py /app/popot_agents/
COPY popot_agents/skills.py /app/popot_agents/
COPY popot_agents/prompts.py /app/popot_agents/
COPY popot_agents/progress.py popot_agents/network.py /app/popot_agents/
COPY popot_agents/telemetry.py /app/popot_agents/
COPY popot_agents/coverage_gaps.py popot_agents/pr_checks.py popot_agents/pr_readiness.py popot_agents/work_evidence.py popot_agents/child_results.py /app/popot_agents/
COPY popot_agents/workflow_config.py /app/popot_agents/
COPY popot_agents/artifacts.py /app/popot_agents/
COPY popot_agents/repository_handoff.py /app/popot_agents/
COPY skills /app/skills
COPY popot_agents/worker /app/popot_agents/worker
COPY ax_local/__init__.py /app/ax_local/
COPY ax_local/worker /app/ax_local/worker
COPY config/runtime.json config/git_checks.json /app/config/
COPY memory/config.json /app/memory/config.json
COPY config/prompts /app/config/prompts
COPY evals/__init__.py evals/runtime.py evals/metrics.py evals/trace_analysis.py \
    evals/rating_policy.py evals/rating-policy.json evals/operator_tools.py evals/config.json /app/evals/
COPY --from=cognee-base /app/.venv/bin/enola /usr/local/bin/enola
RUN ENOLA_NO_UPDATE_CHECK=1 enola --version \
    && python -c 'import popot_agents.worker.pi_session, ax_local.worker.entrypoint' \
    && python -c 'from evals.metrics import request_diagnostics'
ENV PYTHONPATH=/app
ENTRYPOINT ["python", "-u", "-m", "ax_local.worker.entrypoint"]
