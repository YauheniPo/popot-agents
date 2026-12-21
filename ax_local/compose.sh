#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
FILES=(-f "$ROOT/ax_local/compose.yaml")
API_OPTIONS="$(bash "$ROOT/compose.sh" --env-file "$ROOT/.env" "${FILES[@]}" config --format json api | python3 -c '
import json, sys
from pathlib import Path
env = json.load(sys.stdin)["services"]["api"]["environment"]
roles = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(Path(sys.argv[1]).glob("*.json"))]
profiles = {role["agent"] for role in roles}
profiles.add((env.get("AX_PRIMARY_PROFILE") or "").strip())
if any(role.get("harness2", {}).get("enabled") for role in roles):
    profiles.add((env.get("HARNESS2_IMPROVER_PROFILE") or "").strip() or "omniroute_free")
print(int(any(profile.startswith("omniroute_") for profile in profiles)),
      int(bool(env.get("AX_GITHUB_WEBHOOK_SECRET"))))
' "$ROOT/config/roles")"
read -r USES_OMNIROUTE USES_GITHUB_WEBHOOK <<< "$API_OPTIONS"
if [[ "$USES_GITHUB_WEBHOOK" == 1 ]]; then
  FILES+=(-f "$ROOT/ax_local/compose.github.yaml")
fi
if [[ "$USES_OMNIROUTE" == 1 ]]; then
  FILES+=(-f "$ROOT/ax_local/compose.omniroute.yaml" --profile omniroute)
  POPOT_OMNIROUTE_CONFIG_SHA256="$(python3 -c '
import hashlib, sys
from pathlib import Path
root = Path(sys.argv[1])
paths = ("config/agents.json", "config/omniroute/settings.json", "config/omniroute/combos.json",
         "evals/config.json", "ax_local/omniroute.py")
print(hashlib.sha256(b"\0".join((root / path).read_bytes() for path in paths)).hexdigest())
' "$ROOT")"
  POPOT_OMNIROUTE_ROUTE_SHA256="$(python3 -c 'import hashlib, pathlib, sys
print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$ROOT/ax_local/omniroute_run_cooldown.mjs")"
  export POPOT_OMNIROUTE_CONFIG_SHA256 POPOT_OMNIROUTE_ROUTE_SHA256
fi
case "${1:-}" in
  up|create|run) docker volume create popot-workflow-cards >/dev/null ;;
  *) ;;
esac
exec bash "$ROOT/compose.sh" --env-file "$ROOT/.env" "${FILES[@]}" "$@"
