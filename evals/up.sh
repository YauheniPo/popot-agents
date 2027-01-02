#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
(umask 077 && mkdir -p "$ROOT/ax_local/.local/phoenix-ax")
bash "$ROOT/compose.sh" --env-file "$ROOT/.env" -f "$ROOT/evals/compose.yaml" up -d --force-recreate --wait --wait-timeout 120 phoenix
bash "$ROOT/compose.sh" --env-file "$ROOT/.env" -f "$ROOT/evals/compose.yaml" run --rm --no-deps phoenix-init
bash "$ROOT/compose.sh" --env-file "$ROOT/.env" -f "$ROOT/evals/compose.yaml" run --rm --no-deps -T phoenix-import -m evals.dataset --seed
(cd "$ROOT" && python3 -m evals.launcher)
