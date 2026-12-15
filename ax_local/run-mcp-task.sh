#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
if [[ "${1:-}" == --pending ]]; then
  exec python3 "$SCRIPT_DIR/terminal_input.py" --pending
fi
if [[ "${1:-}" == --respond ]]; then
  [[ $# == 2 ]] || { echo 'Usage: --respond ROOT_SESSION_ID' >&2; exit 2; }
  exec python3 "$SCRIPT_DIR/terminal_input.py" "$2"
fi
ROLE="${ROLE:-}"
if [[ "${1:-}" == --* ]]; then
  echo 'Usage: run-mcp-task.sh [--pending | --respond ROOT_SESSION_ID]' >&2
  exit 2
fi
SESSION_ID="${SESSION_ID:-}"
DISABLE_DELEGATION="${DISABLE_DELEGATION:-}"
CALL_ID="${CALL_ID:-$(python3 -c 'import uuid; print(uuid.uuid4().hex)')}"
PROGRESS_TOKEN="${PROGRESS_TOKEN:-$CALL_ID}"

PAYLOAD="$(python3 - "$ROLE" "$SESSION_ID" "$CALL_ID" "$PROGRESS_TOKEN" "$DISABLE_DELEGATION" 3<&0 <<'PY'
import json
import os
import sys

role, session_id, call_id, progress_token, disable_delegation = sys.argv[1:]
try:
    task = os.environb.get(b'TASK', b'').decode('utf-8')
    if not task:
        with os.fdopen(3, encoding='utf-8', newline='') as source:
            if source.isatty():
                print('Paste the task text, then press Ctrl+D on an empty line:', file=sys.stderr)
            task = source.read()
    task.encode('utf-8')
except UnicodeError:
    sys.exit('TASK must be valid UTF-8 text; no request was sent')
if not task.strip():
    sys.exit('Set TASK or provide the request text on stdin; it must contain non-whitespace text')
if '\x00' in task:
    sys.exit('TASK cannot contain NUL characters; no request was sent')
arguments = {'sessionId': session_id, 'task': task}
if not session_id and role:
    arguments['role'] = role
if disable_delegation:
    if disable_delegation not in {'true', 'false'}:
        sys.exit('DISABLE_DELEGATION must be true or false')
    arguments['disable_delegation'] = disable_delegation == 'true'
print(json.dumps({
    'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
    'params': {
        '_meta': {'progressToken': progress_token, 'callId': call_id},
        'name': 'run_task',
        'arguments': arguments,
    },
}))
PY
)"

CURL_ARGS=(
  -N --fail-with-body -sS 'http://127.0.0.1:8003/mcp'
  -H 'Content-Type: application/json'
  -H 'Accept: application/json, text/event-stream'
  -H 'MCP-Protocol-Version: 2025-11-25'
  --data-binary @-
)
python3 - curl "${CURL_ARGS[@]}" 3<<<"$PAYLOAD" <<'PY'
import json
import os
import shlex
import sys

sys.stdout.reconfigure(encoding='utf-8')
print('Command to execute:')
print(' '.join(shlex.quote(arg) for arg in sys.argv[1:]) + " <<'POPOT_MCP_REQUEST'")
with os.fdopen(3, encoding='ascii') as source:
    print(json.dumps(json.load(source), ensure_ascii=False))
print('POPOT_MCP_REQUEST')
PY

RESPONSE_FILE="$(mktemp)"
trap 'rm -f "$RESPONSE_FILE"' EXIT
if printf '%s' "$PAYLOAD" | curl "${CURL_ARGS[@]}" | tee "$RESPONSE_FILE"; then
  :
else
  status=$?
  printf 'curl/tee failed (exit %s)\n' "$status" >&2
  exit "$status"
fi

# Keep task text (including piped input) separate from the human decision.
exec 3<&0
if [[ ! -t 0 && -t 2 ]] && { exec 3</dev/tty; } 2>/dev/null; then :; fi
python3 - "$RESPONSE_FILE" "$SCRIPT_DIR" <<'PY'
import json
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[2])
from mcp_response import tool_result

# SSE lines use LF; Unicode separators inside JSON belong to the message.
result = tool_result(Path(sys.argv[1]).read_text(encoding='utf-8').split('\n'))
task_result = None
queued = None
for item in result.get('content', []):
    if item.get('type') != 'text':
        continue
    try:
        parsed = json.loads(item['text'])
    except (KeyError, ValueError):
        continue
    if isinstance(parsed, dict) and isinstance(parsed.get('outcome'), dict):
        task_result = parsed
        break
    if isinstance(parsed, dict) and parsed.get('status') in {'queued', 'delivered'}:
        queued = parsed
if queued is not None:
    print(f"Comment {queued.get('sessionId', '?')}: {queued['status']} "
          f"(interventionId={queued.get('interventionId', '?')})", file=sys.stderr)
    sys.exit(0)
if task_result is None:
    sys.exit('MCP returned no task outcome')
status = task_result['outcome'].get('status')
reason = task_result['outcome'].get('reason')
print(f"Task {task_result.get('sessionId', '?')}: {status or 'unknown'}"
      + (f" ({reason})" if reason else ''), file=sys.stderr)
if status in ('blocked', 'failed') and task_result.get('inputRunId'):
    import os
    from terminal_input import main
    with os.fdopen(3, encoding='utf-8') as terminal:
        sys.exit(main(task_result['sessionId'], task_result['inputRunId'], terminal))
if status != 'completed':
    sys.exit(1)
PY
