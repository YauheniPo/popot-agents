#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOCAL="${ROOT}/ax_local/.local/ax04"

for program in docker git go kubectl python3; do
  if ! command -v "$program" >/dev/null 2>&1; then
    echo "Missing prerequisite: $program" >&2
    exit 1
  fi
done
BUILD_VERSIONS="$(python3 "$ROOT/ax_local/cluster/build_versions.py")"
eval "$BUILD_VERSIONS"
CLUSTER="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["context"].removeprefix("kind-"))' "$ROOT/ax_local/config.json")"
ATESPACE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["atespace"])' "$ROOT/ax_local/config.json")"
docker info >/dev/null
mkdir -p "$LOCAL/src" "$LOCAL/bin"
export PATH="$LOCAL/bin:$PATH"
export KUBECONFIG="$LOCAL/kubeconfig"

if [[ ! -d "$LOCAL/src/ax/.git" ]]; then
  git clone --depth 1 --branch "$AX_VERSION" https://github.com/google/ax.git "$LOCAL/src/ax"
fi
if [[ "$(git -C "$LOCAL/src/ax" rev-parse HEAD)" != "$AX_COMMIT" ]]; then
  echo "Unexpected AX checkout; expected $AX_VERSION at $AX_COMMIT" >&2
  exit 1
fi
if [[ ! -d "$LOCAL/src/substrate/.git" ]]; then
  git clone --depth 1 --branch "$SUBSTRATE_VERSION" https://github.com/agent-substrate/substrate.git "$LOCAL/src/substrate"
fi
if [[ "$(git -C "$LOCAL/src/substrate" rev-parse HEAD)" != "$SUBSTRATE_COMMIT" ]]; then
  echo "Unexpected Substrate checkout; expected $SUBSTRATE_VERSION at $SUBSTRATE_COMMIT" >&2
  exit 1
fi

(cd "$LOCAL/src/ax" && go build -trimpath -ldflags "-X github.com/google/ax/internal/version.Version=$AX_VERSION" -o "$LOCAL/bin/ax" ./cmd/ax)
(cd "$LOCAL/src/substrate" && go build -mod=vendor -trimpath -o "$LOCAL/bin/kubectl-ate" ./cmd/kubectl-ate)
# Only the installer needs the upstream Substrate 1.1 update. Keep the
# runtime CLI, server and runner on the matching AX release.
if [[ ! -d "$LOCAL/src/installer" ]]; then
  git -C "$LOCAL/src/ax" fetch --depth 1 origin "$AX_INSTALLER_COMMIT"
  git -C "$LOCAL/src/ax" worktree add --detach "$LOCAL/src/installer" "$AX_INSTALLER_COMMIT"
fi
if [[ "$(git -C "$LOCAL/src/installer" rev-parse HEAD)" != "$AX_INSTALLER_COMMIT" ||
      "$(cat "$LOCAL/src/installer/internal/install/substrate/manifests/version.txt")" != "$SUBSTRATE_VERSION" ]]; then
  echo "Unexpected AX installer or embedded Substrate version" >&2
  exit 1
fi
(cd "$LOCAL/src/installer" && go build -trimpath -o "$LOCAL/bin/ax-installer" ./cmd/ax)
export AX_SERVER_IMAGE AX_RUNNER_VOLUME_IMAGE
ax-installer local start --name "$CLUSTER" --workers 1
python3 "$ROOT/ax_local/container_kubeconfig.py" "$KUBECONFIG" "$LOCAL/kubeconfig-container"

# The stock kind installer rewrites localhost:5001 to kind-registry:5000.
if ! docker inspect kind-registry >/dev/null 2>&1; then
  docker run -d --restart=always -p 127.0.0.1:5001:5000 --name kind-registry registry:3
fi
if [[ "$(docker inspect -f '{{.State.Running}}' kind-registry)" != true ]]; then
  docker start kind-registry
fi
if ! docker port kind-registry 5000/tcp | grep -Eq '^127\.0\.0\.1:5001$'; then
  echo "kind-registry must publish port 5000 on localhost:5001" >&2
  exit 1
fi
if [[ "$(docker inspect -f '{{if .NetworkSettings.Networks.kind}}yes{{end}}' kind-registry)" != yes ]]; then
  docker network connect kind kind-registry
fi
ax --context="kind-$CLUSTER" --atespace="$ATESPACE" get tasks
