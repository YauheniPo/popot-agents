#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
FILES=(-f "$ROOT/ax_local/compose.yaml")
USES_OMNIROUTE="$(python3 -c '
import json, sys
from pathlib import Path
roles = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(Path(sys.argv[1]).glob("*.json"))]
print(int(any(role.get("agent") in ("omniroute_free", "omniroute_cloud") for role in roles)))
' "$ROOT/config/roles")"
if [[ "$USES_OMNIROUTE" == 1 ]]; then
  FILES+=(-f "$ROOT/ax_local/compose.omniroute.yaml" --profile omniroute)
  POPOT_OMNIROUTE_CONFIG_SHA256="$(python3 -c '
import hashlib, sys
from pathlib import Path
root = Path(sys.argv[1])
paths = ("config/omniroute/settings.json", "config/omniroute/combos.json",
         "evals/config.json", "ax_local/omniroute.py")
print(hashlib.sha256(b"\0".join((root / path).read_bytes() for path in paths)).hexdigest())
' "$ROOT")"
  export POPOT_OMNIROUTE_CONFIG_SHA256
fi
exec bash "$ROOT/compose.sh" --env-file "$ROOT/.env" "${FILES[@]}" "$@"
