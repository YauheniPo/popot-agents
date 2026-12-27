#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="localhost:5001/popot-agent-ax:ax04"
IMAGE_FILE="$ROOT/ax_local/.local/ax04/worker-image"

for program in docker go python3 kubectl; do
  if ! command -v "$program" >/dev/null 2>&1; then
    echo "Missing prerequisite: $program" >&2
    exit 1
  fi
done
BUILD_VERSIONS="$(python3 "$ROOT/ax_local/cluster/build_versions.py")"
eval "$BUILD_VERSIONS"
if [[ ! -s "$(dirname "$IMAGE_FILE")/kubeconfig-container" ]]; then
  echo "AX local cluster is not bootstrapped; run ax_local/bootstrap.sh first" >&2
  exit 1
fi
python3 "$ROOT/ax_local/cluster/router_timeout.py" "$(dirname "$IMAGE_FILE")/kubeconfig" "$ROOT/ax_local/config.json"
python3 "$ROOT/ax_local/cluster/worker_health.py"

(
  build_log="$(mktemp)"
  trap 'rm -f "$build_log"' EXIT
  for delay in 5 10 0; do
    if docker build --platform "linux/$(go env GOARCH)" \
      --build-context "python-base=docker-image://$PYTHON_IMAGE" \
      --build-context "go-base=docker-image://$GO_IMAGE" \
      --build-context "node-worker=docker-image://$WORKER_NODE_IMAGE" \
      --build-context "cognee-base=docker-image://cognee/cognee:$COGNEE_VERSION" \
      -f "$ROOT/ax_local/docker/worker.Dockerfile" -t "$IMAGE" "$ROOT" 2>&1 | tee "$build_log" >&2; then
      break
    else
      status=$?
    fi
    if (( delay == 0 )) || ! grep -Eq 'failed to resolve source metadata .*lookup .*(no such host|i/o timeout|temporary failure in name resolution)' "$build_log"; then
      exit "$status"
    fi
    echo "Docker registry DNS lookup failed. Retrying worker build in ${delay}s." >&2
    sleep "$delay"
  done
)
docker run --rm --env-file "$ROOT/.env" \
  -v "$ROOT/config:/app/config:ro" --entrypoint python "$IMAGE" \
  -m ax_local.worker.tool_preflight
docker push "$IMAGE"
IMAGE_DIGEST="$(docker image inspect "$IMAGE" --format '{{range .RepoDigests}}{{println .}}{{end}}' | grep '^localhost:5001/popot-agent-ax@sha256:')"
if [[ ! "$IMAGE_DIGEST" =~ ^localhost:5001/popot-agent-ax@sha256:[0-9a-f]{64}$ ]]; then
  echo "Could not resolve the pushed worker image digest" >&2
  exit 1
fi
printf '%s\n' "$IMAGE_DIGEST" > "$IMAGE_FILE"

bash "$ROOT/ax_local/compose.sh" up --build --force-recreate -d --wait --wait-timeout 300 api mcp-server
python3 "$ROOT/ax_local/cluster/resource_monitoring.py" install
echo "AX worker and local API/MCP rebuilt"
