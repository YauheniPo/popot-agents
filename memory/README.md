# Cognee project memory and graph UI

Start Cognee from any directory in this checkout:

```bash
bash "$(git rev-parse --show-toplevel)/memory/up.sh"
```

Open **http://localhost:3001**. Sign in as `default_user@example.com`, using
`COGNEE_PASSWORD` from the private root `.env`. The launcher generates that
password if missing and never prints it. Keep it stable: Cognee sets the
default user's password only on first initialization; editing `.env` does not
change an existing account's password.

Opening the UI through `http://127.0.0.1:3001` redirects to `localhost` so
the browser's login session and UI API calls use the same origin.

The UI, `/api/v1/` gateway and agent tools use the same Cognee instance and
user. The dashboard checks the backend through the same origin at
`http://localhost:3001/health`. Open **Brains**, select a project dataset and use its graph visualization.
The graph is initially empty; it appears after the first memory has finished
indexing. Dataset processing status distinguishes queued work from a finished
graph.

The launcher also imports repository `skills/**/SKILL.md` into the
`popot-agents` brain using Cognee's native Skills API. Open **Skills** and
select that brain to browse the instructions and bundled Markdown references.
Skill names include their directory group, e.g. `engineering--code-review`.
Each skill, including its bundled Markdown references and source headings, is
limited to 1 000 000 UTF-8 bytes. The importer validates every skill before
uploading any of them and rejects oversized text without truncation. This budget
is separate from the 100 000-byte limit for ordinary agent memory records.
The local `cognee_app.py` entry point also adapts the pinned Fastembed long-input
fallback: it uses non-overlapping halves and length-weighted vector pooling.
Every character is embedded once instead of repeatedly embedding overlapping
thirds. Stored skill text is unchanged; the pooled vectors of long inputs can
differ. Small inputs and native batch/error handling retain the upstream path.
The adapter does not edit installed Cognee files. Recreate the service with
`bash "$(git rev-parse --show-toplevel)/memory/up.sh"` after changing this entry point.
Repeating `bash "$(git rev-parse --show-toplevel)/memory/up.sh"` updates the same skill nodes without duplicating
them; removed local skills are retained in Cognee. The source folders are mounted
read-only and bundled scripts are not ingested or executed. Roles continue to
load their configured local skills; this import makes them visible in Cognee.
Each skill is indexed synchronously and can take several minutes on a local CPU.
The importer prints the current skill before uploading it. Its per-request timeout
is `x-agent.timeouts.memory_skill_import_seconds` in `memory/config.json` (600 seconds),
separate from agent memory request budgets. Healthy containers do not mean skill
indexing has finished. If an import fails, the services remain running; rerun
`bash "$(git rev-parse --show-toplevel)/memory/up.sh"` to update the same nodes.

Local Python sources and configuration are mounted as read-only directories so
atomic editor saves remain visible inside Cognee. After changing these Compose
mounts, rerun `bash "$(git rev-parse --show-toplevel)/memory/up.sh"` to recreate the container; a restart alone keeps
its old mounts. The named storage volumes retain existing memory.

The API and UI versions are pinned in `[tool.popot.build]` in the root
`pyproject.toml`: `COGNEE_VERSION`, `COGNEE_COMMIT` and `COGNEE_SOURCE_SHA256`.
Update all three together; the loader checks that the image tag matches the commit.
The UI image is built locally with the small React extension in `memory/ui`;
the launcher rebuilds it using Docker's cache. The source archive checksum is
verified, and the overlay fails if the upstream component contract changes.
nginx and the Node base image also use the shared pins. The launcher and the
[Compose wrapper](../compose.sh) load these values
automatically and require Python 3.11+.

Service settings live in [config.json](config.json): Cognee extraction, caches,
authentication, process settings and healthcheck, plus the gateway port and UI
backend address. [compose.yaml](compose.yaml) reads these with native Compose
`extends`; it retains image pins, secrets, mounts and service dependencies.
Apply service changes with `bash "$(git rev-parse --show-toplevel)/memory/up.sh"`. Passwords stay in the root `.env`.

The same file's `x-agent` section configures agent recall/capture, summary token
budgets, memory text limits, the Cognee tool journal and `memory_*` timeouts.
These values are validated and read by the Python runtime; Compose ignores the
extension. Worker/API/MCP images include the file. After changing `x-agent`, run
`bash "$(git rev-parse --show-toplevel)/ax_local/rebuild-worker.sh"` and start a new session. Direct Python runs can
select another file with `POPOT_MEMORY_CONFIG` before startup. Inside Cognee this
variable points at `/app/popot-sync/config.json`, the mounted source file.
The shared `tool_evidence_chars` and `tool_evidence_count` remain in
`config/runtime.json → limits`: both memory capture and final task reports use them.

In **Mindmap**, select an entity to open **Saved knowledge**. The panel follows
its graph links to source chunks and their documents in the selected brain,
showing the complete excerpt, source, recorded/ingested date and expandable
extracted summaries. **Evidence and record metadata** retains the original
record, including evidence quotes, dates, model and references. Document,
fragment and summary labels use the note's readable title; graph IDs remain
unchanged. The existing **Records** view exposes technical provenance nodes.
Semantic neighbors are not treated as supporting evidence. Summaries are
automatically extracted and should be checked against the source excerpt.
The panel uses the already loaded, bounded graph: an empty panel means no
linked fragments in that view, not that the entire brain has no knowledge.

Run its provenance tests with Node 22.18+:

```bash
cd "$(git rev-parse --show-toplevel)" && node --test tests/test_graph_knowledge.mjs
cd "$(git rev-parse --show-toplevel)" && node --test tests/test_knowledge_labels.mjs
```

The default runs GLiNER graph extraction and local embeddings without a paid
model key. Models download on first ingestion, so that first graph takes longer.
`project-ontology.ttl` supplies its closed engineering vocabulary: projects,
software, files, pull requests, named configuration and engineering concepts.
Dates and anonymous quantities are not entity types. Actual numbers remain in
the statements (for example, “PR #70 retries after 60 seconds”).
This is Cognee's demo extractor; it may miss domain-specific entities or
relationships. Its model cache, source documents, relational data, vectors and
graph survive container recreation in named volumes. Compose preserves these
volumes on shutdown unless you pass `-v` to remove them.

## Agents

All conversational roles have these tools (the scheduled `cron_demo` does not):

- `mcp__cognee__recall(query, dataset_name, top_k)` retrieves source chunks from
  one project without asking a second LLM to generate an answer.
- `mcp__cognee__memory_status(dataset_name)` checks ingestion/indexing progress.

The HTTP runtime automatically recalls relevant chunks before each task and
injects them as untrusted historical context. After a successful answer it makes
one extra model request to select up to five durable decisions, constraints,
facts, fixes or check results. Facts/fixes/checks require an exact quote from an
observed tool output; user statements may support decisions/constraints only.
The runtime saves that compact record with date, model and repository references
through `remember`, starting indexing in the background. Raw conversations and
tool logs are not persisted. Known credentials are redacted before extraction;
items containing redactions are rejected. This does not make notes infallible:
agents must still verify historical claims against current sources.

Capture tracks each tool source's name, inspection kind and observation time in
`evidence_sources` and retains that provenance with accepted memories. This time
records when the runtime received the output; source timestamps and query ranges
still determine its freshness. `project_inspect(kind=holmes)` is secondary model
analysis: extraction sees that label, and the runtime rejects all memories citing
it even if the quote matches. A successful Holmes Job does not verify its prose.
Operational notes must preserve missing metrics (`no_data`) and uncertainty;
missing samples do not establish zero usage or wasted resources. The quote gate
checks provenance and quotation, not the semantic truth of every statement.
Existing records are not reclassified or deleted automatically.

The adapter sends statement text as the document and stores the original record
in Cognee's native `external_metadata.popot_memory` (format version 2). The
native `labels` field supplies a readable title. Provenance is excluded from
entity extraction, and is included again when the worker recalls the text.
AX workers use this adapter; rebuild the worker image after changes.

To migrate old `memory_*` documents, keep agents idle, copy the migration into
the running Cognee container, and first run it without `--apply`:

```bash
cd "$(git rev-parse --show-toplevel)" && bash compose.sh --env-file .env -f memory/compose.yaml cp memory/reindex.py cognee:/app/popot-sync/reindex.py
cd "$(git rev-parse --show-toplevel)" && bash compose.sh --env-file .env -f memory/compose.yaml exec -T cognee python /app/popot-sync/reindex.py --dataset popot-agents --dataset github-yauhenipo-popot-bot-2-0 --backup /cognee-storage/system/popot-backups/knowledge-v2.json
```

Append `--apply` to the second command to reindex. The private backup contains
original documents, graph snapshots and migration progress. Reusing its path
resumes a failed run; use a new path for a later migration. Only legacy Popot
memory documents are replaced; datasets and native Skill nodes are retained.
To recover an original note, read its `text` field from the backup and submit
it through `CogneeMemory.remember`; it will use the current ingestion format.

GitHub tasks use a separate brain named `github-<owner>-<repo>-<hash>`, where
the hash comes from the canonical owner/repository pair and prevents names with
punctuation or different owner/repository boundaries from sharing a brain.
Follow-up turns inherit the most recently identified repository. For other
projects, include
`[project: my-project]` in the task. Ambiguous multi-repository tasks and tasks
without a project skip memory rather than sharing a global brain. Additional
model-driven recall is restricted to that same project, and direct model-driven
`remember` is replaced by runtime capture. `cron_demo` remains excluded.
Brains created with the earlier unhashed GitHub names remain in Cognee but are
not recalled automatically under the new names; review and migrate any notes
you still need before retiring those brains.

Extraction accepts JSON objects, arrays and text content blocks. For a single
`memories` array, the worker tolerates one missing or extra outer object brace
when the array itself parses in full. An invalid or
empty model response gets one bounded correction attempt; task tools and memory
writes are never retried by that correction.

Recall and capture share the existing turn deadline and have short request
timeouts. An unavailable memory service, invalid summary or exhausted budget
does not turn a completed task into a failure. Model-driven memory calls also
degrade to recoverable tool errors when memory is disabled or no project is
known; repeating these calls does not create a structural task blocker.
Requests for a different project remain rejected. Worker events report
`memory_recalled`, `memory_saved`, `memory_skipped`, `memory_recall_failed` and
`memory_capture_failed`. Recall events and Cognee session tool traces distinguish
`useful`, `empty`, and `warming_up` outcomes and include the useful chunk count.
Warming-up notices are not injected as project knowledge. Capture skipped for lack
of remaining time emits `memory_skipped` with `insufficient_time`.
A successful task answer alone does not prove indexing
completed. Capture also runs for `partial` and `blocked` results, preserving verified intermediate
findings with the task status in their provenance. Evidence checks still apply;
unfinished work must not be described as completed. Explicit `failed` results and
unhandled exceptions do not trigger capture. There is no automatic backfill of
past tasks. Start new sessions after rebuilding workers.

Extraction requests use JSON-object response mode where supported and still
validate the summary shape and evidence. Ollama Cloud does not guarantee
[structured outputs](https://docs.ollama.com/capabilities/structured-outputs),
so its extraction requests omit `response_format` and request
`reasoning_effort=none` with temperature zero. This applies only to memory
extraction; the main task retains its configured reasoning settings. Ollama's
[thinking controls](https://docs.ollama.com/api/openai-compatibility) are
model-dependent: `/api/show` reports supported levels and the default. The
deployed `deepseek-v4.1-flash:1017` supports disabled thinking and defaults to
`high`, which can consume the extraction token budget before JSON is emitted.
AX supplies the upstream hostname separately from its credential-hiding proxy
address, so the same extraction settings apply inside workers.

Responses marked `finish_reason=length` or another abnormal finish are rejected
even if their text parses as JSON. Invalid or incomplete extraction gets one
correction within the existing deadline; external task actions and memory writes
are not replayed. `memory_summary_response` reports attempt, finish reason and
content/reasoning character counts, never the summary or reasoning text.
`memory_summary_retry` distinguishes `truncated_summary` from
`invalid_summary_shape`. Use these events to diagnose `memory_capture_failed`;
a successful `memory_session_recorded` only confirms the separate session journal.

Use a stable project slug, e.g. `[project: popot-agents]`, and pass it to delegates. Store
concise verified decisions, fixes and check results with their source/ref, role
and date. Treat recalled text as historical evidence; check current sources.
Do not store credentials or raw conversations. Chatter and unsupported claims
are excluded by the extraction prompt and evidence checks. Deletion tools are
deliberately not exposed.

The stdio adapter lives in `popot_agents/worker/cognee_memory.py` and uses the
existing worker MCP SDK. Cognee's heavy dependencies stay in the memory service.
Generic remote MCP servers still require authenticated HTTPS. The memory API
requires login, and the gateway is published only on host loopback.

### AX / kind stack

```bash
bash "$(git rev-parse --show-toplevel)/ax_local/up.sh"
```

The AX launcher also starts memory. When `kind` exists, `memory/up.sh` selects
`compose.ax.yaml`, connecting the same Cognee service to that network. The AX
API resolves `cognee` to its kind-network IP before creating a task; the worker
does not rely on Docker DNS. The `popot-memory` project keeps its data independently
of AX Task lifecycle. Start a new session after rebuilding the AX worker.

## Operations

```bash
cd "$(git rev-parse --show-toplevel)" && bash compose.sh --env-file .env -f memory/compose.yaml ps
cd "$(git rev-parse --show-toplevel)" && bash compose.sh --env-file .env -f memory/compose.yaml logs --tail=100 cognee
cd "$(git rev-parse --show-toplevel)" && bash compose.sh --env-file .env -f memory/compose.yaml stop
```

Use `bash "$(git rev-parse --show-toplevel)/memory/up.sh"` to start or update services so the kind overlay is
selected consistently. Port `3001` is reserved for this service.

Upstream: [Cognee](https://github.com/topoteretes/cognee),
[UI and persistence setup](https://github.com/topoteretes/cognee/blob/b32d8afc59e1064d9291b9828a8a147be9cc8bab/docker-compose.yml).

## Sessions

`/sessions` shows new project-scoped HTTP agent turns from AX workers. Each turn has its own `popot-<chat-id>-<turn-id>` so follow-ups can
finish independently; the chat ID matches the MCP `sessionId`. The journal
records role, project, tool names, success/error metadata, memory count and
provider-reported token usage/cost, without raw questions, answers, commands or
tool output. The project brain is created when the first session starts, even
if that turn saves no memory. Missing provider cost is marked in the completion
trace; the upstream dashboard may estimate cost from token counts even when the stored
cost is zero; that estimate is not a provider invoice. Old runs are
not backfilled. Turns without a project or memory-enabled role are excluded.
For a local check, include `[project: popot-agents]` in the task. A successful
turn should emit `memory_recalled` and `memory_session_recorded`; it can save
zero memories when nothing durable was established. Harness² trial workers
intentionally omit Cognee and do not create memory sessions.

The backend mounts `session_api.py` as an app extension for the pinned Cognee
SDK: its authenticated lifecycle route fills the SDK-only completion and usage
operations; standard session listing/detail routes remain upstream. It uses
Cognee's SQLite cache in the persistent system volume, with the upstream
seven-day default trace TTL. Session aggregate rows survive trace expiry.
Journal failures are logged and do not discard a successful task result.
Session status describes the execution of one turn. Saving a checkpoint at the
work limit (`work_budget_exhausted`) or while waiting for a child (`child_pending`)
closes a partial turn as `completed`. Open findings remain in its AX errors.
Blocked tasks and execution failures close as `failed`. Open a session to see
the AX outcome, stop reason, and memory status (`available`, `degraded`, or
`unused`). The detail view shows recorded memory errors with their exception
type and capture phase when available. It lists bounded, redacted AX errors
separately. Missing lifecycle details appear as `Not recorded`.
For a failed AX turn, the authenticated local service user can open provider diagnostics.
Cognee uses its server-side Phoenix viewer key to find the trace for that agent during
the recorded turn. Counts and roles cover model failures across that trace. DNS errors
and closed connections appear separately. A recorded HTTP 502 with no transport
details displays an unknown cause. Historical turns can use traces already in Phoenix.
An already recorded tool failure is not counted again by the terminal trace.
Repeated terminal events leave usage and traces unchanged. Existing history is
not reclassified: older records may still label checkpoints as failures.
Tool metadata is written in one ordered `popot.tools` trace containing
`tool_batches` (up to ten lists of twenty records), followed by the lifecycle
trace. This fits the pinned SDK's twenty-item container limit and avoids one
SDK cache/metrics update per tool while preserving status and recall metadata.
The SDK dashboard counts failed traces, including a failed tool batch, rather
than individual failed tools; individual outcomes remain in `tool_batches`.
Lifecycle failures include a redacted error message and the start/finish phase.

Each optional summary request is capped by `x-agent.timeouts.memory_summary_seconds`
in `memory/config.json` (default 240 seconds). A reset, timeout, incomplete read,
or HTTP 429, 502, 503 or 504 allows one transport retry per generation attempt.
All requests share the remaining turn time after reserving the capture margin.
The worker honors a provider's `Retry-After` on 429 and 503 and skips the retry
if it would exceed the deadline. The retry repeats only summary generation.
A failed capture records `summary` or `save` and its exception type in the
session journal, even when the tool history is full. For HTTP failures the AX
`memory_capture_failed` event also records the status code.
