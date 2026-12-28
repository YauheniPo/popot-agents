# Popot Agents

[Run a task with curl](#run-a-task-with-curl)

Agents run through AX Tasks in a local kind cluster. The MCP gateway accepts a
role and task; the AX API selects the role's provider, starts or resumes a
sandbox, and returns the answer with a `sessionId`. Follow-up messages reuse that
session. AX owns worker admission, snapshots and sandbox lifecycle.

Docker hosts kind and the Compose services for the API, PostgreSQL, MCP and
Cognee. The standalone Docker agent runner has been removed. Existing data from
that deployment is not migrated or deleted automatically.

## Start

Requirements and bootstrap details: [AX setup](ax_local/README.md#подготовка).
Use Python 3.11+ for the AX scripts, a running Docker daemon, Git, Go and kubectl.
You can run the shell examples from any directory in this Git checkout.

```bash
cd "$(git rev-parse --show-toplevel)" && (test -f .env || cp .env.example .env)
```

Set `POPOT_DB_PASSWORD`, the OmniRoute dashboard password, gateway key and
upstream keys in the root `.env`. The default combo starts with NVIDIA Nemotron 3.5 Lightning. Then start AX:

```bash
bash "$(git rev-parse --show-toplevel)/ax_local/up.sh"
```

The launcher starts AX, memory, resource monitoring and Phoenix, including its
[provider setup](evals/README.md#phoenix). Configure the three Phoenix secrets
and the provider keys in `.env` before launching. The MCP endpoint is
**http://127.0.0.1:8003/mcp** (`AX_MCP_PUBLISH_PORT` overrides the published port).
For on-demand diagnosis of AX pods in kind, see
[HolmesGPT setup](ax_local/README.md#holmesgpt-диагностика-ax-в-kind).
For per-role instruction refinement and isolated trials, see
[Harness² for AX roles](ax_local/README.md#harness2-для-ролей-ax).
The API listens on port 8002 inside Compose; it is not published on the host.
See [operations and monitoring](ax_local/README.md) and the
[interactive architecture](ax_local/architecture.html).

## Project layout

```text
ax_local/         AX deployment, Compose, API/worker images, lifecycle and metrics
popot_agents/
  orchestrator/   HTTP API, profile/role validation and session storage
  worker/         Harness, conversation process, MCP and file helpers
  mcp_server.py    MCP gateway backed by the AX API
  runtime_config.py Shared runtime settings loader and validation
  tools.py        Role tool definitions and execution
config/           Runtime settings, provider profiles and role definitions
docker/           MCP gateway Dockerfile
memory/           Cognee persistent memory, graph UI and local gateway
skills/           Instructions selected by each role
tests/            API, harness, MCP, roles, sessions and configuration tests
```

`popot_agents` remains the Python package used by AX. It no longer launches
worker containers through Docker or provides a separate API entrypoint.

Run local tests with `cd "$(git rev-parse --show-toplevel)" && python -m pytest`.
Install test and runtime dependencies with `cd "$(git rev-parse --show-toplevel)" && python -m pip install --group ci`
(requires pip 25.1 or newer).
Pytest prints skip reasons by default. The shared root `conftest.py` gives both
Python suites a separate tool workspace for each test.

## CI and code quality

Для [запуска из Phoenix](evals/README.md#запуск-ax-из-phoenix) откройте
**Datasets → Popot AX → Run AX** под администратором. Выберите задачи, модель
агента, судью, оценщики и число повторов. Правила хранятся на вкладке
**Evaluators** датасета. Результаты появятся в **Experiments**.

Ручной запуск всех текущих evals на работающем локальном AX/Phoenix

```bash
bash "$(git rev-parse --show-toplevel)/evals/run-all.sh"
```

Команда собирает runtime-оценки накопленных трейсов, выполняет задачи
из последней версии датасета `Popot AX` с числом повторов и моделью из `evals/config.json`,
присоединяет usage шлюза и публикует результаты в Phoenix. Сценарии запускают
настоящих агентов и расходуют квоту провайдера. Отчёты сохраняются в
`reports/evals/full-<UTC>/`. Требования, границы измерений и запуск только
runtime-evals описаны в [руководстве evals](evals/README.md).

Сравнение моделей и параметров на одинаковых сценариях:

```bash
cd "$(git rev-parse --show-toplevel)" && python3 -m evals.matrix --output reports/evals/models-before-harness
```

После сбоя: та же команда с `--resume` продолжает публикацию сохранённых
результатов и ещё не запущенные варианты. Завершённые измерения не повторяются;
незавершённый capture требует отдельного решения. Причина сбоя — в `matrix.json`.

Матрица по умолчанию делает пять повторов (120 выполнений для четырёх моделей
и шести сценариев). Для одного повтора укажите `--quick`. Судья выбирается
независимо через `--judge`. Варианты, baseline и бюджеты задаёт `evals/config.json → x-evals`.
Сейчас параллельно выполняются до четырёх вариантов. Предел задаёт
`x-evals.parallel_models` или флаг `--parallel-models`. Результаты
публикуются в Phoenix Experiments. [В Phoenix](evals/README.md#как-проверить-агента-в-phoenix)
проверенный успех, качество ответа по мнению судьи и самооценка агента показаны
отдельно. Рейтинг и парное сравнение сохраняются в локальных отчётах.

[GitHub Actions CI](.github/workflows/ci.yml) runs on branch pushes, pull requests,
and manual dispatch. It runs the Python and AX suites on Python 3.12, including
session-store integration tests against an isolated PostgreSQL 17 service, plus
the graph UI tests on Node.js 24. Dependencies and coverage settings live in
[pyproject.toml](pyproject.toml).

The **Test results** job uses [dorny/test-reporter](https://github.com/dorny/test-reporter)
to show passed, failed and skipped tests in GitHub Checks and the Actions Summary.
The **Python, AX and graph tests** job adds a coverage table to its Summary.
Download the `test-results` artifact for JUnit XML, Python coverage XML, graph LCOV and
`coverage-html/index.html` with per-file line and branch coverage. Reports are
retained for 14 days and are produced even when tests fail.

Tests do not receive provider or GitHub PAT secrets. Live AX/ATE and Cognee tests
remain opt-in and are skipped in this pipeline. Fork and Dependabot runs still
produce report artifacts and a coverage summary; the job that publishes Checks
is skipped because their GitHub tokens are read-only.

[SonarQube Cloud](https://sonarcloud.io/dashboard?id=YauheniPo_popot-agents) uses
organization `yauhenipo` and project `YauheniPo_popot-agents`, configured in
[sonar-project.properties](sonar-project.properties). The repository Actions
secret `SONAR_TOKEN` authenticates the scan; `.env` is never uploaded or loaded
by CI. The scan runs after successful tests on `main` and on same-repository PRs
targeting `main`, excluding Dependabot. This supports the Cloud Free plan; other
branch pushes run tests only. The scanner imports Python and graph coverage and waits for
the server's Quality Gate; a failed gate fails the job.

In SonarCloud **Administration > New Code**, set **Number of days** to **30**
for this project. This server-side setting defines the period evaluated by the
`Sonar way` gate. Without a new-code definition, the API can return gate status
`NONE`, which also fails the scanner's gate check. Keep the gate check enabled
and configure the new-code period before rerunning the analysis.

The SonarCloud project must use CI-based analysis (disable Automatic Analysis if
enabled), with `main` analyzed before its first PR analysis. Link the project to
the GitHub repository in SonarCloud for PR decoration. To enforce checks before
merging, add **Python, AX and graph tests** and **SonarQube Cloud Quality Gate**
to the repository's branch rules; this workflow does not change branch protection.

### Verify merge readiness

For a GitHub PR, the `pr_readiness` role tool returns a separate verdict for each requested check and the observed head SHA. When checking coverage, choose `patch` or `project` explicitly. The project threshold uses the Codecov commit report. The patch threshold uses Codecov's PR comparison. If a check run or commit status identifies Codecov, a missing comparison leaves the verdict unconfirmed. Otherwise, when the comparison service is unavailable, the report labels SonarCloud new-code coverage as a fallback. An outstanding GitGuardian incident or an unavailable required result prevents a positive verdict.

Run the same read-only check locally using your GitHub CLI login or `GH_TOKEN`. Set `GITGUARDIAN_API_KEY` if an older GitGuardian check still links to incidents whose current dispositions need verification.

```bash
python -m popot_agents.pr_readiness YauheniPo/popot-agents 74 --coverage-scope patch --minimum-coverage 100 --sonar-project YauheniPo_popot-agents
```

For the basic GitHub assessment, use `--coverage-scope none`. Omit `--sonar-project` for Codecov coverage alone. A changed head invalidates the report. A closed or draft PR cannot receive a merge-ready verdict.

## Security checks

[Security](.github/workflows/security.yml) runs alongside CI:

- **CodeQL** analyzes Python, JavaScript/TypeScript and GitHub Actions workflows
  with the `security-extended` query suite on pushes, pull requests, manual runs
  and weekly on Monday at 06:23 UTC. Findings appear under
  [Security → Code scanning](https://github.com/YauheniPo/popot-agents/security/code-scanning).
  Go snippets and fixtures are not included in this analysis.
- **GitGuardian secret scan** scans pushed commits and same-repository pull
  requests using the Actions secret `GITGUARDIAN_API_KEY`. A detected secret fails
  the job; its SARIF report is uploaded to Code scanning even when the scan fails.
  Fork and Dependabot pull requests are skipped because the API key is unavailable.
  Secret values stay redacted; `.env` is not loaded by the workflow.
- [Dependabot](.github/dependabot.yml) checks Python dependencies in
  `pyproject.toml` and pinned GitHub Actions weekly and opens update pull requests.
  Dependabot alerts and security updates must also be enabled in repository
  settings; their status is independent of this file.

GitHub secret scanning and push protection run through repository settings.
They are separate from GitGuardian and help detect or block supported credentials.
CodeQL and SARIF uploads use the job-scoped `GITHUB_TOKEN`; no personal GitHub
PAT is required in Actions secrets. Keep CodeQL default setup disabled when using
this versioned workflow. SonarCloud continues to report its own Quality Gate.

## Project memory and graph UI

`bash "$(git rev-parse --show-toplevel)/ax_local/up.sh"` also starts Cognee. Open **http://localhost:3001** and sign
in as `default_user@example.com` using `COGNEE_PASSWORD` from `.env` (generated
privately by the launcher). Select a project dataset under **Brains** to inspect
its indexed graph. Memory persists independently of AX Tasks. See
[memory/README.md](memory/README.md) for datasets, indexing and maintenance.

## Runtime settings

| File | Scope |
| --- | --- |
| [config/runtime.json](config/runtime.json) | Harness, session, model/tool/MCP budgets, message and evidence limits, logging |
| [config/agents.json](config/agents.json) | HTTP provider endpoints, model variable names and model parameters |
| [config/roles/](config/roles) | Role instructions, tools, permissions, skills, delegation and schedules |
| [config/omniroute/settings.json](config/omniroute/settings.json) | OmniRoute settings, resilience, provider secret references and AX key policy |
| [config/omniroute/combos.json](config/omniroute/combos.json) | Model order, fallback chains and their timeouts |
| [ax_local/config.json](ax_local/config.json) | kind context, WorkerPool, Task resources, queue, snapshots, AX timeouts, delegation and proxy |
| [pyproject.toml](pyproject.toml) | Python dependencies and pinned service, runtime and build versions |
| [evals/config.json](evals/config.json) | Unified `x-evals` variants, baseline, repetitions, workflow budgets/timeouts and Phoenix service settings |
| [memory/config.json](memory/config.json) | Cognee services and agent recall/capture, summary, journal and memory timeouts |
| [compose.sh](compose.sh) | Docker Compose with versions loaded from pyproject.toml |
| `.env` | Credentials, selected model names and published MCP port |

Workers and MCP read the shared runtime and memory files; only the AX deployment needs
`ax_local/config.json`. For direct Python runs, `POPOT_RUNTIME_CONFIG`,
`POPOT_MEMORY_CONFIG` and `POPOT_AX_CONFIG` select alternate files before startup. Cluster scripts read the
repository's `ax_local/config.json`. Missing or unknown settings fail validation.

After changing deployment settings, roles or profiles, run `bash "$(git rev-parse --show-toplevel)/ax_local/up.sh"`.
Start a new session for changed role instructions or a new worker image. Existing
sessions keep their saved role configuration and checkpoint.

Task CPU/RAM resources and worker capacity are configured in `ax_local/config.json`.
Profiles may set `model_parameters`, such as `temperature` or `max_tokens`.
Role-specific `timeout_seconds` and `max_tool_rounds` override shared turn defaults.
The default round limit is 40 and the maximum is 80; zero is not unlimited.

HTTP profiles can also pass OpenRouter's optional `reasoning` object through
`model_parameters`, for example in the `openrouter` block of `config/agents.json`:

```json
{
  "model_parameters": {
    "reasoning": {"effort": "medium", "exclude": false}
  }
}
```

Supported fields are `effort` (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`,
`max`), a positive integer `max_tokens`, and boolean `enabled`/`exclude`.
Choose either `effort` or `reasoning.max_tokens`, not both. Use
`{"enabled": true}` for provider defaults. Omitting `reasoning` leaves provider
behavior unchanged. Profiles may alternatively use native `reasoning_effort`
with the same effort values; combining it with `reasoning` is rejected.
The `omniroute_cloud` and `ollama_cloud` profiles use `reasoning_effort=max` and
65536 output tokens, the verified maximum for the primary DeepSeek V4 Pro 0813.
Other OmniRoute profiles and the direct `openrouter` profile disable reasoning
and cap output at 8192 tokens. The direct OpenRouter
model is pinned to `particle-ai/particle-1:free`; roles using OmniRoute use explicit
fallback combos instead of the random `openrouter/free` pool.
The optional `nous` profile retains its provider-default reasoning setting,
but Solar Mini 4 is excluded from AX combos after malformed tool arguments in
the 2026-10-20 experiment.
Ollama's configured `qwen2.5-coder:14b` does not advertise a separate thinking
mode. When `AX_PRIMARY_PROFILE` is empty, planner, tech lead, backend, frontend, code review and QA use `omniroute_cloud` with
`OMNIROUTE_CLOUD_MODEL=ax-ollama`. The AX provider proxy forwards requests to
OmniRoute, which selects the configured Ollama Cloud targets. Direct profiles
remain available for explicit assignments.
Recheck support when changing a profile's model.
Model/provider support still determines which options work, including whether
reasoning can be disabled or returned. `openrouter/free` chooses models dynamically.
See [OpenRouter reasoning parameters](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens).

The `nvidia_nim` profile uses `NVIDIA_MODEL=nvidia/nemotron-3.5-lightning-30b-a3b`
in `.env.example` and the local `.env`, with NVIDIA's native thinking option:

```json
{
  "model_parameters": {"max_tokens": 8192, "chat_template_kwargs": {"enable_thinking": false}}
}
```

Only boolean `enable_thinking` is accepted inside `chat_template_kwargs`.
This is a provider-specific option, distinct from OpenRouter's `reasoning` object.
On 2026-10-20, Lightning passed a declared tool-call/result/answer cycle with
thinking disabled, both directly and through OmniRoute. The old Nemotron 3 Super
returned HTTP 404 with the configured account despite remaining in the catalog,
so it was removed from active routes. These are availability/compatibility
checks, not a quality benchmark. Enable thinking only after checking output
budgets and multi-turn behavior for that exact model.
Changing `NVIDIA_MODEL` configures the `nvidia_nim` profile. To use it in AX,
set the relevant role's `agent` to `nvidia_nim` in `config/roles/` and rebuild.

AX loads the effective profile from `config/agents.json`. A profile can pin
`HARNESS_MODEL` or read a model name from `model_env`. Its `model_parameters`
reach the worker via `HARNESS_MODEL_PARAMETERS_JSON`. These are deployment settings, not additional
`run_task` arguments. Rebuild after editing the profile (`bash "$(git rev-parse --show-toplevel)/ax_local/up.sh"`
for AX); new workers receive the settings.

Provider credentials and deployment
ports remain in `.env`; existing `AGENT_CHAT_IDLE_SECONDS` and
`MCP_UPSTREAM_TIMEOUT_SECONDS` process environment variables override their
runtime settings when provided. Provider credentials stay in the AX API proxy.

Shared turn settings are defined only in `config/runtime.json`:

| Section | Settings |
| --- | --- |
| `model` | Model retries, default/max tool rounds and final-answer reserve (`final_answer_reserve_seconds`, capped by turn budget / `final_answer_reserve_divisor`) |
| `timeouts` | Default/max turn time, minimum harness budget, response margin, model/tool/transport calls and memory request budgets |
| `memory` | Recall count, summary attempts/tokens, evidence/context/text limits and maximum notes/traced tools |

AX uses these shared values. Deployment-specific CLI, route, startup,
probe, restore, response and deletion timeouts, plus `delegation` and `proxy`
policies, are in `ax_local/config.json`.
AX user sessions suspend after each saved answer and automatically resume on
the next message with the same `sessionId`. `suspend_retention_seconds`
defaults to 86400 seconds and overrides the role's worker idle lifetime in AX.
After 24 hours without continuation, AX deletes the task; a later message
restores the saved conversation in a new worker. New AX session histories stay
available until explicit chat deletion. The default `snapshot_mode: data` restores
workspace files, cold boots the harness and reloads the conversation; `full` is
an explicit option for compatible runtimes. A failed resume retains the Task and
checkpoint for retry and returns HTTP 503. After Task deletion, only the saved
transcript is restored in a new worker. See
[AX session lifecycle](ax_local/README.md#suspend-и-продолжение-сессии).
AX limits each API process to 10 created workers, including suspended sessions.
New worker starts wait in FIFO order for up to 5400 seconds. Continuation of an
existing worker does not acquire another slot. The shared MCP upstream budget
is 115200 seconds to cover queueing, startup, the workflow and up to 24 hours of provider downtime. See
[AX worker queue](ax_local/README.md#лимит-worker-и-очередь-запуска).
Model requests have a socket timeout of up to 1800 seconds, bounded by the
remaining turn time. OmniRoute applies the fallback budgets from
`config/omniroute/combos.json`. Harness retries transient errors within
`model.request_retry_window_seconds`.
Successful MCP output longer than 48,000 characters is saved in full under
`.tool-results/` in the sandbox. The model receives a preview and path, and can use
`read_tool_output` (available whenever MCP tools are present) to read later pages.
`read_file` also accepts zero-based character `offset` and `limit` (up to 48,000).
These artifacts survive DATA snapshots with the workspace. Shell output still uses
its preview limit; redirect large command logs to a workspace file and page it.
History/checkpoints allow 8,000,000 UTF-8 bytes, with a 32 MiB socket envelope and a
16 MiB AX model-proxy request limit. These are finite limits, not automatic history
summarization; the selected model's context window remains an independent limit.
Longer snapshot retention also keeps worker slots occupied longer. API restarts
still do not recover in-flight delegated calls automatically.

Role-specific timeouts are overrides in `config/roles/`, not shared defaults.
With the current settings, every bundled role gets 900 seconds, the harness gets 865,
and it reserves up to 120 seconds for its final answer. Changing the shared
maximum also changes role validation and the AX delegation timeout cap.
AX route timeout must exceed the shared maximum task timeout plus its response margin.
AX Task CPU/RAM limits are defined by `task_resources` in `ax_local/config.json`.
Model requests and MCP tool calls default to 120 seconds; shell commands and clones
to 180 seconds. Transport budgets cover the maximum turn and worker queue.
The memory limits for note count and trace count must stay within the pinned
Cognee API contract; invalid values are rejected at startup.

## Connect through MCP

Python dependency versions are defined only in [pyproject.toml](pyproject.toml).
The `mcp` group selects the SDK, `worker` adds the compatible Fetch/Git servers,
`orchestrator` supplies database access, and `ax` supplies A2A/HTTP dependencies.
Dockerfiles install these groups directly; `ci` includes all runtime groups and
test tools. The `build` group pins pip after bootstrapping group support in older
base images. Rebuild the MCP and worker images together after SDK upgrades.

Configure a Streamable HTTP client with `http://127.0.0.1:8003/mcp`.
The gateway exposes `run_task`, `send_message`, `answer_questions`, `list_chats` and `get_chat`.

### Run a task with curl

The script prints the complete `curl` command, streams progress, then reports the
task outcome. For multiline requests in Bash or Zsh, the quoted heredoc below
fills `TASK` with the pasted text. Quotes, Markdown and `$()` in the request are
passed literally.

The first example starts a new session with only `backend_engineer`.
`PROGRESS_TOKEN=''` turns off progress notifications. The terminal still
shows the final response, task status and any approval prompts.

```bash
TASK="$(cat <<'TASK_TEXT'
https://github.com/YauheniPo/popot-agents/pull/117 подготовь к merge чтобы не было проблем и test coverage 100 и без issues
TASK_TEXT
)" ROLE='' SESSION_ID='' DISABLE_DELEGATION=false \
  bash "$(git rev-parse --show-toplevel)/ax_local/run-mcp-task.sh"
```

```bash
TASK="$(cat <<'TASK_TEXT'
https://github.com/YauheniPo/popot-bot-2.0/pull/101 sonarqube test coverage 100% должен быть для нового кода в PR и порезолвь комменты
TASK_TEXT
)" ROLE='' SESSION_ID='' bash "$(git rev-parse --show-toplevel)/ax_local/run-mcp-task.sh"
```
The closing `TASK_TEXT` marker must stand alone, without indentation, and must not
occur as a separate line inside the request. Command substitution (`$(...)`)
removes trailing newlines; the remaining text is preserved.

For interactive pasting through stdin, run the following command, paste the
request, then press **Ctrl+D on an empty line** to send it. Here `TASK` stays empty
and the script reads stdin, preserving trailing newlines too:

```bash
TASK='' ROLE='' SESSION_ID='' bash "$(git rev-parse --show-toplevel)/ax_local/run-mcp-task.sh"
```

An empty or unset `TASK` reads the request from stdin. A nonempty `TASK` takes
precedence, so existing one-line commands also work:

```bash
TASK='проверь систему и найди что можно улучшить и исправить' ROLE='project_operator' SESSION_ID='' bash "$(git rev-parse --show-toplevel)/ax_local/run-mcp-task.sh"
```

`TASK` is always one plain-text user message: JSON, XML, Markdown, code, quotes,
Unicode, backslashes and line endings are preserved. Its contents are not parsed
as MCP parameters or evaluated as shell commands. The script JSON-encodes the
message and streams the request body into `curl` rather than putting it in
command-line arguments. The printed retry command uses a quoted heredoc too.

The shell still parses an inline `TASK=...` assignment before starting the script.
For arbitrary pasted text, use the quoted heredoc or interactive input above;
Python-style `TASK='''...'''` does not quote arbitrary shell text safely. Input
must be nonempty UTF-8 text without NUL characters; invalid input is rejected
before sending, without dropping or replacing characters. The API's configured
message length limit still applies (`limits.message_chars`, currently 30000).

`TASK` is the request. Empty `ROLE` uses `config/runtime.json → mcp.default_role`;
set a role such as `backend_engineer` to select it explicitly.
Omit `SESSION_ID` or leave it empty to start a new session, even for a PR
you have worked on before. Set `SESSION_ID=<id>` to continue a specific session.
Reuse a `CALL_ID` only to replay the same request.

When an agent needs a decision, the terminal shows the task, root and requesting
session IDs, and the question. Choose a number or enter your own answer. Enter
or `0` defers the group. Use `bash ax_local/run-mcp-task.sh --pending` to list
waiting sessions and `bash ax_local/run-mcp-task.sh --respond <root-session-id>`
to return. Publication approval uses the same menu and requires an explicit
selection of the exact operation and revision. AX compares a proposed push
with the current remote branch. A verified rejection requires fresh approval.
An uncertain result blocks replay. See [terminal decisions](ax_local/README.md#подтверждение-в-терминале).

For `user_input_required`, MCP clients show `outcome.questions` and pass the
user's replies to `answer_questions(session_id, run_id, answers)`. Use the root
`sessionId`, the current `inputRunId` and a map of question IDs to answer text.
After a disconnect, read `get_chat(session_id).workflow.result`. Submitting
answers resumes the same task and cannot authorize publication. Keep secrets
out of questions and replies.

MCP clients can use `list_chats(task=...)` for read-only discovery.
Set `DISABLE_DELEGATION=true` to make the selected agent work alone with its own
tools. This is fixed for the session; omit it when continuing that session.
For example:

```bash
TASK='Проверь PR #92 самостоятельно' ROLE='backend_engineer' SESSION_ID='' DISABLE_DELEGATION=true bash "$(git rev-parse --show-toplevel)/ax_local/run-mcp-task.sh"
```

The script generates `CALL_ID` and uses it as the default `PROGRESS_TOKEN`. After
an uncertain response, reuse the printed `curl` command with the same IDs and
payload; generating a new `CALL_ID` would start another request. You may also
set `CALL_ID` and `PROGRESS_TOKEN` in the command's environment. A `blocked` or
`partial` task, an MCP error, or a failed `curl` returns a nonzero status.

To add a comment while an agent is working, use its `sessionId` (use the child
agent's ID to address that executor directly):

```bash
TASK='Учти новый API contract перед правками' ROLE='' SESSION_ID='<active sessionId>' bash "$(git rev-parse --show-toplevel)/ax_local/run-mcp-task.sh"
```

The call returns `202 queued` with an `interventionId` without waiting for the
running task. The worker reads the comment before its next model request; an
already running model or tool call is not interrupted. `get_chat(session_id=...)`
shows `interventions` with `queued` or `delivered` status. `delivered` means the
worker included the comment in a model request and the resulting turn was saved;
it does not mean the requested change was completed. If the task finishes before
its next model request, the comment remains queued for a later turn.
Active cron sessions reject messages with HTTP 409; continue their conversation
after the scheduled task finishes.

MCP accepts any configured `role` (or explicit agent profile). When omitted,
`config/runtime.json → mcp.default_role` selects the role (`planner` by default).
By default, every role coordinates its task automatically, including delegated child roles.
Unless `disable_delegation=true`, each agent may select other roles from
`allowed_roles`, collect their results,
continue recoverable partial work, and return its accepted result to its parent.
Each configured role has a team-specific delegation list; cycles are rejected and
the A2A depth limit still applies. Tools and external-system permissions remain
specific to each specialist.

Optional per-role overrides in `config/roles/<role>.json` contain limits only:

```json
{
  "coordination": {"turn_seconds": 900, "max_turns": 4}
}
```

There is no enable/disable switch. Missing overrides use shared defaults.
Nested coordinators inherit their parent's deadline; their loops use the same
worker pool and do not acquire another root workflow slot. A child returns its
result to the parent that called it, so only the root responds to the MCP client.
Child tasks belong to the server-side workflow rather than one model turn.
Delegation returns a pending receipt; the parent checkpoints, the server waits,
then delivers the child's result into that same parent's next turn. Waiting uses
the workflow deadline, not its 900-second model-turn budget. Siblings are queued
before acquiring workers, while nested coordination can continue.
Cancellation of the workflow cancels its outstanding children. Delegation calls
are bounded per root turn and by `max_calls_per_turn * workflow.max_turns` across
the operation; the latter counter survives checkpoint recovery.

Cognee is optional: discovery or memory-service outages produce warnings while
available GitHub and shell tools continue. Live workers cache discovered MCP
schemas across turns, invalidating them on configuration/credential changes or
tool transport failure. Connections are still opened per call; writes are never
automatically replayed. New-stage admission uses recent measured MCP discovery
times with a safety margin, falling back to cold-start discovery timeouts when
there are no observations. Cognee is excluded from this required-tool estimate.

`get_chat.work.tasks[].milestones` records bounded observations of tool results
during a turn, with `lastObservedAt`, source call IDs, observed revisions,
check results, remote-ref updates and failures. Observations survive subsequent
checkpoints and API restarts; task acceptance still uses the final outcome.
Check receipts include the command identity and the revision printed by the
same tool call. `delegate_task(revision=<full SHA>, ...)` shares matching passing
receipts with verification specialists. Review focuses on source and findings;
QA runs missing regression checks and verifies existing results against the
exact revision, scope and working-tree state.

Pi starts with 160000 characters of history and compacts older tool results using
`model.context_tool_budget_chars` (96000) and `model.context_recent_tool_results`
(6). For direct DeepSeek V4.1 Flash on Ollama Cloud, managed runs with
`read_tool_output` adjust history between 160000 and 512000 characters based on
the previous round's `usage.prompt_tokens`, targeting about 96000 input tokens.
The aggregate tool budget scales with history. Missing usage restores the
starting budgets. Standalone chats and roles without archive access on that
model keep a fixed 512000-character window. AX adds the current memory block
separately. When the history fills, AX archives whole
exchanges under `.tool-results/` and aims to keep 75% of the budget. User and
system messages and the newest exchange can exceed it. Use `read_tool_output`
to recover archived details.

For managed roles with Bash, each tool round supplies
`utc_now` and `tool_seconds_remaining` in the task scope instead of advertising
a clock call. Repeated unchanged PR and CI reads trigger guidance to back off.
Each status request still reads the service.

Waiting for durable children (`child_pending`) does not trigger memory extraction.
Bash commands are limited to 4000 characters. For longer scripts, use
`write_file` where available or build the script over several Bash calls.

[config/runtime.json](config/runtime.json) → `workflow` supplies shared defaults of sixteen turns,
3300 seconds per turn, 14400 seconds including startup, two unchanged partial
outcomes without new tool receipts before stopping, and four concurrent workflows.
Roles may override `max_turns`, `total_seconds`, `turn_seconds`, `max_no_progress`,
`verification_reserve_seconds` and `max_child_recoveries`. The default verification
reserve of 3600 seconds guides scheduling within the overall deadline.
New runs let the model choose when to start verification. Saved explicit
implementation deadlines still apply. A child can recover up to four times from its turn
limit. Each recovery after the first requires new check receipts.
`max_concurrent` is always server-wide. `partial` resumes internally from the
checkpoint; blockers and failures return immediately. Completion requires evidence. The agent chooses how to verify delegated changes
within the user's requirements and repository policy. Every assigned assessment
must cover the current revision. Without a separate assessment the owner must
affirm `verification_status=passed` backed by successful `run_checks` receipts
on the same revision and a clean working tree in the current run.

Check `get_chat(session_id).workflow` for the durable state and terminal
`result`, including after client disconnect. Session metadata stores checkpoints.
After API restart, completed-turn checkpoints resume automatically; an interrupted
in-flight operation becomes blocked for reconciliation rather than being replayed.
MCP `callId` metadata deduplicates the latest workflow request (HTTP `requestId`);
reuse with different input is rejected. This is not an unlimited request history.
Set the client's tool timeout above the workflow budget (4500 seconds in Codex)
and reconnect after changing MCP settings or tool descriptions.

For a direct MCP request, set `params._meta.progressToken` to `""` or omit
the field to disable progress notifications and keep the final response.
In `run-mcp-task.sh`, set `PROGRESS_TOKEN=''` to disable notifications.
Leave it unset or supply a nonempty token to receive progress updates.
SSE keepalive `ping` comments may still appear. The final result includes the
answer, `sessionId` and activity. Continue with `send_message` and that `sessionId`.
Upstream HTTP failures return `isError=true` with the HTTP status and redacted
diagnostic message, including child session IDs when supplied by the API.

For clients that hide MCP notifications, monitor a pending task with `list_chats`
and `get_chat(session_id)`. Both return a compact `progress` snapshot: current turn
state, elapsed seconds, counts of `model_request`/`tool_call` events, the last action
and last error. `get_chat` does not wait for a running turn's session lock or probe
its busy worker. Poll every 15–30 seconds and display changed snapshots through
the client's normal tool output; do not rerun the task to check its status.
Identify the session by its ID, role and creation time; do not attribute another
concurrent session's progress to the task. Arguments, output and reasoning are
excluded from this snapshot. It resets each turn and exists only while the API
retains the live session; after restart or eviction it is `null`. A completed
progress state means the turn ended, not that its task passed verification.

`get_chat` also returns `work`, a durable snapshot of the root and its children.
Each task has a source session/role, execution state, `coordinatorTurns`, last
reported outcome (`evidence`, `remaining_work`, `errors`), `reportedAt` and typed
commit/PR/CI references. Partial receipts are saved before the next child turn,
so a published commit can be visible while QA is still running. Failed parents
and siblings do not erase these receipts. Reports survive API restart.

These are worker reports, not independently refreshed GitHub/CI observations.
A reference URL alone does not prove publication or CI success. `timeSource`
distinguishes an outcome timestamp from a legacy session-update timestamp.
The snapshot is capped at 8 tasks and 16 KiB, with explicit truncation markers;
raw commands, stdout, diffs, prompts and reasoning are excluded.

Progress actions/errors include `observedAt`, sequence and originating
`agent_session_id`. Every streamed progress event also carries `root_session_id`
for the root session and `parent_session_id` for the source's immediate parent.
For root events, `agent_session_id` equals `root_session_id` and the parent is
`null`. IDs remain attached when a nested child's event is forwarded or truncated,
and are retained in compact progress snapshots. An ID that is not known yet,
such as on a rejection before session allocation, is `null`.
`eventsAfterLastError` counts subsequent activity and does
not establish that the error was resolved. Recoverable delegation-input and
MCP errors include a short redacted message. The top-level `turns` still counts
saved conversation answers; `workflow.turns` and each task's `coordinatorTurns`
represent coordinator turns.

Each explicit user run has a stable `workflow.runId`; `get_chat.runs` retains
up to 20 prior runs. Automatic continuation keeps its ID and receives original
authorization from server scope, without nesting prior handoff wrappers. The
last coordinator turn can still delegate within the remaining budget.
For integrated work the verification owner selects one backend or frontend
subtask with `integration_owner=true` in `delegate_task` or `delegate_plan`.
Read-only engineering research can finish without mandatory implementation
checks. A newer PR-head read-back invalidates verification of an older revision.
Repeated errors for the same arguments count once per model response. At the
limit the model can change the arguments or choose another action if time and
rounds remain. Repeating only exhausted calls stops the loop. A rejected MCP
request at its limit is suppressed before another external attempt.
Explicitly non-retryable errors still block immediately. Failed tool receipts
do not reset the no-progress guard. `delegate_task` returns immediately for
durable children; the parent continues its own work until `await_tasks` joins
selected children (`all` or `any`). Child waits resume the same coordinator turn.
`depends_on` orders stages using successful direct-child results without creating
a waiting worker. Independent roles run concurrently, with a path to a leaf
reserved in the shared pool. One server-designated implementation owner integrates
and publishes branch changes; other workers return local commits/patches and checks.
Any assigned review and QA checks must cover the final integrated SHA.

Requests can select a role, but cannot override its command, credentials or
permissions. Keep this local endpoint restricted to trusted callers; it has no
client authentication.

## Roles and tools

Roles live in [config/roles/](config/roles), one `<role>.json` file per role.
The filename supplies the role name; the JSON contains only its settings,
without an outer role key or a `name` field. Each role selects an
`agent` profile from `config/agents.json` and defines instructions, built-in `tools`,
`permissions`, and optional `mcpServers`, `allowed_roles`, `description`, and `skills`.
Rebuild the AX API after editing role files. Invalid agents or tool names fail at
startup. Requests can select a configured role by name; they cannot define
instructions or tools themselves.

Each role's `skills` list selects directories relative to the repository's
[`skills/`](skills/README.md) folder, for example:

```json
{
  "skills": ["engineering/codebase-design", "engineering/tdd"]
}
```

An omitted field or `[]` disables skills for that role. HTTP workers show the
model the names and descriptions of the role's selected skills. With or without
Bash or delegation, the model can use `read_skill` to fetch an entry or a
bundled Markdown reference on demand. CLI workers include the selected documents
in the initial instructions. Skills grant no additional permissions.
The `skills_loaded` event records names and prompt size. Check `read_skill`
results to see which documents the model actually received.
Unknown paths, duplicates and symlinks fail validation. `limits.skill_prompt_bytes`
in [config/runtime.json](config/runtime.json) limits the initial skill prompt
and each document. See [Skills](skills/README.md) for examples.

The selected files are baked into the images. After changing skills, rebuild:

```bash
bash "$(git rev-parse --show-toplevel)/ax_local/up.sh"
```

For a worker-only rebuild use `bash "$(git rev-parse --show-toplevel)/ax_local/rebuild-worker.sh"`. Running chat workers keep
their startup snapshot. A resumed session keeps its saved skill selection and,
if its worker has stopped, loads those skills from the new worker image. Start a
new session to use a changed role selection. The imported upstream version and
file checksums are recorded in `skills/upstream.json`.

HTTP workers with `read_file` or `bash` also receive repository guidance from
their own workspace before each model request. The workspace itself must be a
Git checkout, or contain exactly one immediate child checkout. With multiple
checkouts, the worker receives their names and must select the task's target
before reading its guidance; documents from different checkouts are not merged.
The context includes bounded previews of root `AGENTS.md`, `CLAUDE.md`,
`GLOSSARY.md`, `GLOSSARY-MAP.md`, and `docs/agents/domain.md`, plus paths of root
ADRs. Truncated previews include offsets for reading the remainder with existing
tools. Relevant linked documents, ADR contents, and nested instructions are read
on demand. Files pointing outside the selected checkout are excluded.
This context is refreshed after cloning and on continuation, and is not saved
into harness checkpoints. Repository guidance stays subordinate to the user's
task and role permissions; the service repository's documents are not imported
into unrelated workspaces.

The feature team roles are:

| Role | Responsibility | Built-in tools |
| --- | --- | --- |
| `planner` | Discuss requests, draft versioned specs, delegate execution and decide acceptance or rework from specialist evidence | `bash`, `read_file`, `write_file` and Cognee memory |
| `tech_lead` | Architecture, contracts, task split and acceptance; delegates repository work to specialists | Temporary Bash and Python 3 |
| `backend_engineer` | Clone repositories, edit backend code, run commands and inspect Git | `bash`, `read_file`, `write_file`, `git_clone`, `download_file`, `run_checks`, `pr_readiness` and Fetch, Git and GitHub MCP |
| `frontend_engineer` | UI components, state, API integration and accessibility | Workspace, bash/file tools, Fetch/Git and read-only GitHub MCP; Node.js/npm and Python Playwright/Chromium |
| `code_reviewer` | Independent review of correctness, regressions, security and requirements | Workspace, Bash, file tools, GitHub MCP reads and inline PR review comments |
| `security_engineer` | Threat modeling, evidence-backed vulnerability assessment and verification of security fixes | Workspace, bash/file tools, Fetch/Git, read-only GitHub MCP, Cognee memory and existing Sonar/GitGuardian credentials |
| `qa_engineer` | Test scenarios, executable checks and regression risks | Workspace, bash/file tools, Fetch/Git and read-only GitHub MCP; Node.js/npm and Python Playwright/Chromium |
| `project_operator` | Analyze local services, model routing, metrics, memory and pods; prepare and apply reviewed local changes | Temporary Bash and Python 3, Holmes jobs, project inspection/change tools, PromQL and Cognee memory |

The `chat` and `analyst` roles also have temporary Bash and Python 3. All roles use the primary
profile selected in `.env`. Clear `AX_PRIMARY_PROFILE` to use each role’s
configured `agent` profile.

Select any configured role explicitly; its coordination settings determine whether it owns an autonomous workflow.

Use `run_task(role="security_engineer", task=...)` for a security assessment or
verification of a fix. The role owns the assessment and can delegate authorized
remediation to backend, regression checks to QA, runtime evidence to the project
operator and independent review or authorized PR comments to the code reviewer.
Planner, tech lead, backend, frontend, reviewer, QA and the project operator can
call it. It does not create commits/PRs or publish findings itself. Scanner
executables are discovered at runtime; having a token does not imply an installed
scanner or permission to upload source code. Security review is selected by task
scope, not imposed as an extra mandatory stage on every task.

All AX roles enable Harness² for new work. The model chooses direct execution,
a short plan or a full comparison. Only full comparisons run trials.
Analysts, implementation engineers,
reviewers, QA and security engineers compare isolated trials with read-only
GitHub access where permitted. Coordinators, chat, the project operator and
the scheduled demo compare plans without executing the task. Direct sessions
with delegation disabled also compare plans. See the [role settings and
limits](ax_local/README.md#harness2-для-ролей-ax).

The task and chat responses include `sessionId`, `role`, and `agent`; send only
`sessionId` on later messages. The role and
its instructions/tools are saved with the chat and restored even if `config/roles/`
has changed. To switch roles, start a new chat. A mismatched `agent` or `role`
on a request returns HTTP 409.

`allowed_roles` lists the other roles an AX agent may call through `delegate_task`;
for example, `"allowed_roles": ["backend_engineer", "qa_engineer"]` inside
`tech_lead`. Omit the field or use `[]` to disable delegation for that role.
Unknown roles, duplicates, and the role itself are rejected at startup.
Start an AX session with `role: "planner"` for discussion, specifications and
execution coordination. The planner passes spec text, task IDs and acceptance
criteria to specialist workers, receives their answers, requests review/QA and
records acceptance, rework or blocker decisions. Continue using the returned
`sessionId` to preserve the specification and decisions. See
[AX planner](ax_local/README.md#планировщик-и-спецификации).
See [AX delegation](ax_local/README.md#делегирование-задач-между-ax-агентами)
for runtime settings and a test request. The backend worker starts with an empty workspace;
provide a public repository URL to clone, or relevant code in the request.
No company data source is mounted.

To forward an operator-provided credential to one role, first allow its **name**
in `config/runtime.json`, currently
`"role_env_names": ["GITHUB_PERSONAL_ACCESS_TOKEN"]`.
Then select it in that role's `config/roles/<role>.json` file with
`"env_names": ["GITHUB_PERSONAL_ACCESS_TOKEN"]`, and set
`GITHUB_PERSONAL_ACCESS_TOKEN` in the AX API environment. Other roles do not receive it. Existing runtime variables
remain available as before; shell and MCP tools receive their existing small
baseline plus only names selected by the role and allowed by runtime config.
Missing or empty selected values fail that role's startup. Keep values out of
role files; role session records store names, not credential values. Reserved
runtime variable names such as `HARNESS_*` and `AX_*` cannot be selected. Removing
a name from the runtime allowlist also blocks it in previously saved sessions.
AX v0.4.0 delivers role credentials to the worker through SSH stdin.
The Task manifest contains only the socket path and turn timeout in its environment.

AX roles can also define a `cron` list of `{ "schedule": "0 9 * * 1-5", "task": "..." }`
entries. The AX API runs them in UTC as separate persisted sessions. See
[AX scheduled tasks](ax_local/README.md#задачи-по-расписанию) for syntax and lifecycle.

All ten working roles can run scripts through `bash` in the worker. They can
use Python 3 for calculations and `date -u` for UTC. Temporary shells run as
a separate user without the private workspace or service credentials. Files
are shared across calls in one worker process and are outside session snapshots.
The scheduled `cron_demo` has only `utc_time`. Existing and custom role
configurations can still explicitly request `calculate` or `utc_time`.

The AX runner requires HTTP provider profiles with structured tool calls.
HTTP model profiles use a bounded tool-call loop.

All working roles except the scheduled demo can use `web_search` and `web_fetch`
when the AX API has `OLLAMA_API_KEY`. Ollama receives public queries and HTTPS
URLs regardless of the model profile. Treat retrieved text as untrusted data.
See [role configuration](config/README.md) for permissions and network limits.

### Backend workspace, permissions, and MCP

`backend_engineer` uses its configured model and `/workspace` inside its AX sandbox. Its `permissions` set a persistent workspace, shell access,
and internet access. The role's `tools` list allows Bash, file reads/writes,
public HTTPS Git clone, and HTTP(S) file downloads. `git_clone` puts a shallow
clone in the workspace; `download_file` is limited to 5 MB. Bash runs as an
unprivileged user inside the container. Model credentials are not forwarded to
Bash or MCP subprocesses. The host project directory is not mounted into the sandbox. There is no Docker
socket in the worker. Workspace files are restored from the retained AX snapshot;
after Task deletion, only saved conversation history remains.
The worker image includes `rsync`, `ripgrep`, `jq`, `unzip`, C/C++ build tools, `make`
and `pkg-config`, alongside Python/venv/pip, Node/npm, Git and curl.
Both `$HOME` and the tool user's passwd home point to the durable `/workspace`;
tools that expand `~agent` (including Ansible local connections) use the same
writable directory. User-installed Python commands in `/workspace/.local/bin`
are on the tool PATH; npm's global prefix also uses `/workspace/.local` so CLI
packages can be installed without root. Project dependencies can be installed
in virtual environments or locally through npm. Startup restores `/dev/shm` to mode `1777`
inside the sandbox so the unprivileged tool user can create multiprocessing
semaphores (including those needed by Ansible). Tools still run as UID 10001.

Bash saves stdout/stderr in `.tool-results/` before returning a bounded preview,
exit code and artifact path. Read the saved output with `read_tool_output` instead
of rerunning a check to retrieve its failures. Timed-out commands return a
recoverable error with the partial output. Logs stay in the workspace snapshot;
commands that redirect or pipe away their output must preserve those logs themselves.
Progress events include a SHA-256 command fingerprint to identify identical command
text without printing the command or its output; this does not prove identical
working directory, revision or environment.

The [verification guide](skills/engineering/ax-workflow/verification.md) covers
check selection, when to rerun tests and how to compare failure IDs and causes
on the head and base revisions. The agent can read it through `read_skill`.

The same role's `mcpServers` section starts the public reference
[Fetch MCP server](https://github.com/modelcontextprotocol/servers/blob/main/src/fetch/README.md)
and [Git MCP server](https://github.com/modelcontextprotocol/servers/blob/main/src/git/README.md)
through stdio. Only the listed server tools are exposed to the model: `fetch`,
`git_status`, and `git_diff_unstaged`. In the model they are named
`mcp__fetch__fetch`, `mcp__git__git_status`, and
`mcp__git__git_diff_unstaged`. To change MCP connections for a role, edit its
`mcpServers` commands and tool allowlists in `config/roles/`, then rebuild the
worker image if the new server package is not installed. MCP commands are
operator configuration; API requests cannot supply them.

Remote MCP connection settings live in `config/runtime.json`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `timeouts.mcp_http_seconds` | 30 | Connect/write/connection-pool timeout |
| `timeouts.mcp_sse_read_seconds` | 300 | Stream-read idle timeout |
| `timeouts.mcp_discovery_seconds` | 60 | Whole discovery budget per server, including retries |
| `mcp.discovery_attempts` | 3 | Total discovery attempts; 1 disables retries |
| `mcp.discovery_backoff_seconds` | 1 | Base delay multiplied by the failed attempt number (1s, then 2s by default) |

Durations must be positive finite numbers; attempts must be a positive integer.
Rebuild with `bash "$(git rev-parse --show-toplevel)/ax_local/rebuild-worker.sh"` to apply changes to new AX workers.
Discovery is also bounded by the remaining turn budget. Progress includes
`mcp_discovery_started`, `mcp_discovery_retry`,
`mcp_discovery_completed`, and `mcp_discovery_failed`, identifying the server.
HTTP defaults match the SDK; the outer discovery/tool deadlines still limit the
whole operation, regardless of the configured HTTP idle timeouts.
Authentication/configuration errors and tool calls are not automatically
replayed. After an uncertain write, inspect the external result before retrying.

MCP package versions are defined once in the root `pyproject.toml`:
the `mcp` dependency group supplies the SDK for the gateway, worker client and
Cognee adapter. The gateway and AX worker images install this group. The worker client
uses the SDK's automatic protocol negotiation: modern servers use `2026-07-28`,
and older servers use the supported initialize handshake. The gateway accepts
both `2026-07-28` and the existing `2025-11-25` curl requests.
The same file's `[tool.popot.build]` section pins AX, the local installer, Substrate, kubectl,
OmniRoute, Holmes, Cognee, Phoenix, PostgreSQL, nginx and the Python/Go/Node base images.
Cognee also pins the UI source commit and archive SHA256; update its version,
commit and checksum together. Launchers load these values automatically.
For example, list AX containers with `cd "$(git rev-parse --show-toplevel)" && bash compose.sh --env-file .env -f ax_local/compose.yaml ps`.
The wrapper requires Python 3.11+ and passes the pins to Docker Compose, which
supplies Dockerfile build contexts and arguments. Versions in `pyproject.toml` take precedence
over the shell and `.env`.

The `worker` dependency group includes the SDK and compatible Fetch/Git servers.
After changing versions, rebuild the worker and MCP images
(`bash "$(git rev-parse --show-toplevel)/ax_local/up.sh"` for AX).

For local SDK development, use Python 3.10+:

```bash
python -m pip install --upgrade 'pip==26.3'
cd "$(git rev-parse --show-toplevel)" && python -m pip install --group mcp
```

`backend_engineer` also connects to the [official remote GitHub MCP server](https://github.com/github/github-mcp-server#remote-github-mcp-server)
using Streamable HTTP. Its config contains only the token variable name:

```json
{
  "github": {
    "url": "https://api.githubcopilot.com/mcp/",
    "bearer_token_env": "GITHUB_PERSONAL_ACCESS_TOKEN",
    "tools": ["get_me", "get_file_contents", "search_repositories", "list_branches", "create_branch", "create_or_update_file", "create_pull_request"]
  }
}
```

The worker reads the token from the role-selected environment; set it in `.env`.
All bundled roles require repository changes to be published through a separate
working branch and a pull request, including README-only changes and unprotected
branches. Direct publication requires the user's explicit permission to work
without a PR for that task. An edit URL or named branch selects the PR base; it
does not waive this rule. Agents pass the policy and any explicit exception to
delegates, report missing branch/PR permissions instead of writing directly,
and return the verified PR URL. PRs remain open unless merging is explicitly
authorized. This is an agent instruction, not a server-enforced write restriction;
role permissions and repository protections still apply.

The token must have access to the target repositories and the requested operations
(e.g. Contents write for file updates and Pull requests write for creating PRs).
HTTPS is required and the token name must be in the role's `env_names` and runtime
allowlist. Token values do not belong in JSON config or instructions. GitHub files
should be read with GitHub MCP instead of fetching `github.com/.../edit/...` pages. Resolve repository refs independently: a profile repository and
an application repository can use different default branches. The agents can use
`search_repositories` with `minimal_output=false`, verify the exact `full_name`,
and read `default_branch` from repository metadata. That value supplies the base
for a new branch/PR unless the user explicitly selects another existing branch.
`list_branches` verifies branch existence; its order does not identify the default.
For an existing PR, the reviewer uses its actual `base.ref`, `head.ref` and
`head.sha`, which need not match the repository default. For a repository
link without a ref, omit `ref` when reading. On a missing-ref error, inspect
`list_branches` rather than guessing `main` or `master`; confirm a different write
target with the user if the explicitly requested branch does not exist.

MCP `isError` results are returned to the model as failed tool results so it can
correct arguments or choose another permitted tool within the existing turn and
round limits. MCP transport errors and timeouts return `outcome_unknown: true`
to the same agent, which must read current external state before repeating a
write. A transport cleanup error after a received response preserves that response
and logs `mcp_cleanup_failed`; the runtime never automatically retries the write.

### Offline authentication checks

`tests/test_mcp_remote.py` checks token forwarding, refusal when a token is
missing or not selected by the role, and redaction in authentication errors.
The tests isolate the process environment, use a fake token and mocked MCP
responses, and fail on DNS or socket connection attempts. No GitHub secret or
repository write permission is needed in CI.

```bash
cd "$(git rev-parse --show-toplevel)" && python -m unittest discover -s tests -p 'test_mcp_remote.py'
```

These checks validate client behavior, not a real token's validity or permissions.

### Harness execution loops

All HTTP roles use [Pi’s agent loop](popot_agents/worker/pi/bridge.mjs) and require Node.js.
The [AX session](popot_agents/worker/pi_session.py) connects Pi to the provider,
tool permissions and checkpoints. Pi restores the
conversation from the AX checkpoint and handles user steering and follow-ups
between turns. Batches of independent local `read_file` calls can run concurrently
(up to four reads at a time). Mixed batches, writes and remote calls run in
order. Results always retain their call order. After three repeated results, AX sends a reminder to
reuse evidence. Bash comparisons use the visible output, ignoring the archive
path, and distinguish silent commands by their arguments. The reminder never
skips a tool or ends the turn.
The worker refreshes history after compaction. Python handles provider transport,
permissions, deadlines, evidence and durable storage. It checks each call ID
and name against the original response and uses the original arguments.
A failed tool does not discard successful results from the same round.
If the private connection breaks, the checkpoint retains completed results
and marks undispatched calls as unexecuted.

Invalid JSON/object arguments, local input validation errors, completed file or
clone failures and MCP `isError` results are fed back to the model. The model can
correct arguments or choose another permitted step. Shell exit codes already
return as tool output. Before repeating an operation with possible partial
effects, the model is instructed to inspect its result. Unknown/disallowed tool
names return the permitted tool names without executing anything. MCP transport
failures return an explicit unknown outcome; runtime configuration and unhandled
local errors still stop the turn. The harness does not blindly replay uncertain writes.

For completion requests only, `model.request_retries` permits bounded retries on
socket timeouts and HTTP 502/503/504. Each attempt resends the same conversation
for the current round, including previous tool results. Completed tool calls are
not replayed by the retry loop. Attempts share the original turn deadline, with
each socket timeout capped by the remaining budget. They do not consume another
tool round. HTTP 400/401/403, malformed responses and other network errors fail
immediately. Logs include `attempt` and `model_retry`. Retrying generation can
incur another provider charge; it does not guarantee a successful response.

For PR repairs, authorized engineers can call `git_clone` with only `assigned_pr=true` to prepare the assigned revision.
For other `git_clone` calls, `directory` is a new folder name inside the
workspace (for example `popot-agents`), not `/workspace/popot-agents` or a nested
path. Its schema exposes the naming constraints. Missing clone arguments,
invalid directory names and existing destinations are returned as failed tool
results so the model can correct them within the round/turn budget.
For a pinned revision or PR head, pass `commit_sha` (the full commit SHA from
metadata, not a file blob SHA). The tool clones without checking out the default
branch, fetches the commit, checks it out detached and verifies `HEAD` before
returning `verified_commit=<sha>`. All steps share the clone timeout. Failed
fetches leave no default-branch source to mistake for the requested revision;
any failure leaves the destination unverified and requires inspection before reuse.
Clone timeouts return a failed tool result so the agent can inspect partial effects;
the runtime never retries the clone automatically.

Pi uses the role's `timeout_seconds` or the shared turn timeout. A role can
also set `max_tool_rounds` to cap tool rounds within each turn. The CLI
placeholder `{max_turns}` still defaults to `model.default_max_tool_rounds`.
Recovery consumes the same budget as ordinary steps.

When a role reaches its explicit round limit, Pi makes one final
model request with no tool schemas and `tool_choice=none`, within the remaining
turn deadline. It receives the conversation as quoted evidence without provider
reasoning blocks. A structured `completed` result is accepted only with nonempty
evidence, no remaining work/errors and no unresolved delegated failures or model
failure; otherwise the result remains partial. It cannot execute tools, repeat
writes or mark project-memory capture successful. The time reserve may trigger
this final request earlier, reserving a useful request window (up to 30 seconds,
capped at half a short turn) before reporting. New or resumed child executions
require 10 seconds of submission work budget in a durable AX workflow (two bounded
RPC attempts), excluding the parent's final reserve. Legacy blocking delegation
still requires 60 seconds. Child execution uses the separately checked workflow
and branch deadlines; refusal preserves the unfinished work.

An explicit structured partial result ends the turn without forcing another child
execution. Invalid final JSON or a premature completion claim gets one correction;
repeated invalid output returns a partial checkpoint instead of consuming all rounds.
The correction is tool-free even when the first invalid answer was already a final
request; both attempts share the original deadline.
The format-only restriction applies to that correction request, not later work
turns. It is not saved as an active instruction; continuations also remove the
runtime repair directive from older checkpoints, while keeping user text and
verification requirements. Unfinished review/QA can use tools in the next turn.
Empty content and truncated responses are invalid. Before requesting a correction,
the parser normalizes a leading BOM, a single JSON Markdown fence (including CRLF), literal newlines/tabs
inside strings and trailing commas outside strings. Text, fields and status are
preserved; missing values, broken quotes, truncated objects and schema errors
still require correction. Formatting normalization does not execute tools or
spend another model request.
Ollama Cloud final requests disable thinking, as memory extraction already does,
without changing the work requests. `final_result_invalid` reports the validation
reason, finish reason and content length; `final_result_recovered` confirms recovery.
If correction fails, the response retains attributed child results and bounded,
redacted tool receipts in `answer` and `evidence`, without promoting the task to
completed. Raw invalid responses stay in the checkpoint; reasoning is not used as
a substitute for an answer. Memory recall failures include a redacted diagnostic
message and remain nonfatal.
Blank result-list entries are removed, but an explicit partial status is never
promoted to completed. Parent answers include concise child status, evidence and
remaining work; full child answers stay in checkpoint/tool history instead of being
recursively appended to the user-facing result.
Requests to resume an already completed child return its previous verified result
with `continuation_skipped=true` and an explicit notice that no new work ran.
Fresh verification requires a new task, not continuation of a completed session.
The AX worker exposes `delegate_task.scope`: `subtask` (default) keeps parent
tools available; `whole_task` means the child owns every requested deliverable.
The parent inspects the child's evidence and can finish, verify further, or
request corrections within the original authorization. Partial children remain
resumable by explicit `session_id`. Use `depends_on` for prerequisites and
`work_key` to identify independent assignments. A recheck can replace the
verdict for the same role, key and revision. The parent retains these keys.

`code_reviewer` has code-review, diagnosing-bugs, codebase-design, TDD and handoff
skills, with GitHub tools for reading files, commits and PRs and publishing inline
review comments. It can use bash, clone sources, read/write local verification
artifacts and delegate to QA or analyst. Instructions keep reviewed source unchanged;
merging PRs remains outside its tools. The agent chooses when
to request specialist help. AX lists available roles and their descriptions
in the delegation tool schema. Reviewers cannot access the parent's workspace.
Supply the diff, source context, requirements and test results or a readable
repository/ref/PR. The reviewer's role stays read-only for implementation.
Only publish comments within the user's authorization.

The reviewer treats parent candidates as hypotheses: only defects
introduced or worsened by the diff with a current failure scenario become inline
findings. Pre-existing issues and hypothetical hardening do not fill a finding
quota. Accepted and rejected decisions belong in handoffs; continuation preserves
rejections unless new evidence changes them. Required checks precede publication;
after verifying publication the reviewer returns the result without optional extra work.
Once the diff and required checks are covered, no new findings is a completed review.
A generic request to leave review comments does not require a summary publication
when there are no new findings. Parent agents must not restart the search just to
produce comments. Role instructions require explicit original-user authorization
to resolve or reopen threads; a missing reply tool is not such authorization.
These are model instructions, not a deterministic authorization filter.
Reviewers choose when to save notes with `review_checkpoint`. Covered paths
and decisions accumulate. A changed decision must cite new evidence and identify
what it supersedes. Only `remaining_work` is replaced. An empty list leaves
tools available. A rejected checkpoint preserves the previous notes.
If history compaction removes the latest tool result, AX includes the saved
notes in the next request as unverified progress.
CI job status must not be presented as proof of individual tests running without
skips, or of a particular failing step, without a test report or step log.
Tool-free final reporting receives ordered, attributed tool receipts and task
context, excluding the assistant's earlier prose and reasoning. Checkpoints,
delegated reports and historical memory have separate source labels. This prevents
earlier model assertions from masquerading as direct receipts; it is not a semantic
validator of every factual claim in the generated answer.

When given a PR, the reviewer checks its diff and existing comments, creates a
pending review pinned to the head SHA, adds findings at the relevant file/line,
and submits with `method=submit_pending` and `event=COMMENT`. Inline findings use
the separate `add_comment_to_pending_review` tool. Existing pending reviews can be
inspected, completed or deleted and replaced, including drafts from previous runs.
The runtime preserves the discovered GitHub review-write schema instead of narrowing
its operations or events. Errors remain recoverable so the model can inspect the
current state and choose a supported operation. Inline comments still require a
positive diff line and explicit side. Approval or requesting changes must match the
verified findings and user request. Publication must be verified and linked.
Without a PR the reviewer returns findings to the author. A changed head SHA stops
publication until the changed source is reviewed. The token needs **Pull requests:
write** in addition to code read access; comments use the token owner's account.
The last tool round is reserved for a partial status answer when the work is incomplete.
Unknown or disallowed tool names return a recoverable error listing the available
tools. They are never executed; other results in the same batch are preserved.
Recoverable tool-error progress events include the redacted diagnostic message.
The parent model chooses specialists from the delegation tool's role descriptions
using the task and conversation context. There is no keyword or language-based
routing before the model request. Explicit no-delegation and analysis-only
requests are part of its instructions and the original context passed to children;
role allowlists and child-result validation remain enforced by the runtime.

After these changes run `bash "$(git rev-parse --show-toplevel)/ax_local/up.sh"` and start a new session
(`"sessionId": ""`) to load the new tools and instructions.

## Chats and worker lifecycle

Create a session with `run_task` or an initial `send_message`, selecting a role.
Continue with the returned `sessionId`. The session stores its original role and
instructions; changing the role on a follow-up returns HTTP 409. Unknown IDs return
404. Inspect saved conversations with `list_chats` and `get_chat`.

AX suspends a user session after saving its answer. DATA snapshots retain workspace
files, while PostgreSQL retains conversation history. Resume cold-boots the harness
and reloads the saved conversation. Process memory and background processes are
not restored in DATA mode. A failed resume keeps the checkpoint for retry.

After `suspend_retention_seconds` without continuation, AX deletes the Task and its
workspace; a later message creates a new Task and restores the transcript only.
New AX session histories stay available until explicit deletion. `container` in
responses is the AX Task name; `workspace` is `null` because no host workspace path
is exposed. See [session lifecycle](ax_local/README.md#suspend-и-продолжение-сессии).

## Select a model and provider

The supplied `.env.example` sets `AX_PRIMARY_PROFILE=omniroute_free` and
`OMNIROUTE_FREE_MODEL=ax-free` for new sessions, delegations and scheduled tasks.
OmniRoute tries Muse Ember 1.1 and Nemotron 3 Ultra on OpenRouter, then
Nemotron 3.5 Lightning directly on NVIDIA. Existing sessions use
their saved profiles while those profiles are configured.

| Profile | Provider | Variables |
| --- | --- | --- |
| `sophea` | Optional Sophea chat API | `SOPHEA_API_KEY`, `SOPHEA_MODEL` |
| `openrouter` | OpenRouter chat API | `OPENROUTER_API_KEY`, `OPENROUTER_MODEL` |
| `omniroute_free` | Local OmniRoute gateway | `OMNIROUTE_API_KEY`, `OMNIROUTE_FREE_MODEL` |
| `omniroute_cloud` | OmniRoute combo for code | `OMNIROUTE_API_KEY`, `OMNIROUTE_CLOUD_MODEL` |
| `omniroute_ops` | Project operator, service analysis and evals | `OMNIROUTE_API_KEY`, `OMNIROUTE_CLOUD_MODEL` |
| `ollama_local` | Local Ollama chat API | `OLLAMA_LOCAL_MODEL` |
| `ollama_cloud` | Ollama Cloud chat API | `OLLAMA_API_KEY`, `OLLAMA_CLOUD_MODEL` |
| `nous` | Nous inference chat API | `NOUS_API_KEY`, `NOUS_MODEL` |
| `nvidia_nim` | NVIDIA NIM chat API | `NVIDIA_API_KEY`, `NVIDIA_MODEL` |

Service settings and reload commands: [config/README.md](config/README.md).

The proxy reaches local Ollama through `host.docker.internal:11434`; change the
profile's `HARNESS_BASE_URL` if your host uses another endpoint. AX uses the HTTP
harness and does not deploy custom Claude/Hermes CLI images. The old standalone
Docker profiles `ollama_claude` and `ollama_claude_local` have been removed.

For routing across free provider models, follow the
[OmniRoute setup for AX](ax_local/README.md#omniroute-для-ax). It uses named
combos of explicitly selected models, recorded in `config/omniroute/combos.json`.
With per-role routing, engineers use `ax-ollama` and chat uses `ax-free`.
The launcher provisions the gateway from the repository configuration and
`.env` secrets before starting AX.

## Local checks

Use a Python 3.11+ virtual environment. Install the project dependencies and the
MCP SDK group from `pyproject.toml`; keep the legacy Fetch/Git servers in a separate
virtual environment as described above.

```bash
python -m pip install --upgrade 'pip==26.3'
cd "$(git rev-parse --show-toplevel)"
python -m pip install --group dev
npm ci --prefix popot_agents/worker/pi --omit=optional --ignore-scripts --no-audit --no-fund
npm ci --prefix scripts --ignore-scripts --no-audit --no-fund
bash scripts/check.sh --fast
```

Run [the check script](scripts/check.sh) from the repository root with the virtual environment active.

- Before committing, use `bash scripts/check.sh --fast`. It runs Ruff, mypy on the modules
  listed in `pyproject.toml`, ShellCheck, ESLint, role and JSON Schema validation, and focused
  agent regression tests. CI runs this step before the full suite.
- For automatic selection, run `bash scripts/check.sh --adaptive`. It chooses `--fast`
  until a successful full Python run with the optional `selective` group has populated
  a compatible `.testmondata.ax` index. Then it runs static checks and affected Python tests.
- For incremental Python tests, install `python -m pip install --group selective` once
  and run `bash scripts/check.sh --affected`. The first run collects dependencies across
  the Python suite. Later runs use pytest-testmon's local database to select tests.
  Static checks still run every time. Keep the full pre-push check.
- Before publishing, use `bash scripts/check.sh --full` on a clean revision. It runs the
  static checks, all pytest tests with coverage, AX incident evaluations and Node tests.
  Reports go to `reports/`. Supply an isolated PostgreSQL test database via `PGHOST`,
  `PGDATABASE`, `PGUSER`, `PGPORT` and `PGPASSWORD`, and export `AGENT_TEST_POSTGRES=1`.
  Inside an AX worker, manual checks can use `run_checks` with `postgres=true` to provision
  this database. The worker image supplies the Python and ShellCheck dependencies.
- To diagnose an existing local stack, use `bash scripts/check.sh --runtime`.
  See [AX operations](ax_local/README.md) for the scope of the probes.

In Pi, the backend and frontend roles run these checks automatically through the
[Git check profiles](config/README.md#git-checks-в-pi). The default `popot_adaptive` profile
installs missing npm dependencies from both lockfiles, runs `--adaptive` before commit
and `--full` before push. Older checkouts without the adaptive helper use `popot`.
When AX announces these checks, let the worker run them and retry the Git operation after
fixing any failures.

Pi tests require Node.js 22.19 or newer. Live cluster, provider and database checks require their documented opt-in
settings and services. See [AX verification](ax_local/README.md) for these checks.
