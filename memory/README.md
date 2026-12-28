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

In [Datasets](http://localhost:3001/datasets), select a dataset and click a
file name to read the original text. Press Escape or click **Close** to return
to the list. The preview shows up to 1 MiB as plain text, including Markdown
and HTML. Binary documents have no text preview. Opening a file does not run
a model or change the dataset.

The UI, `/api/v1/` gateway and agent tools use the same Cognee instance and
user. The dashboard checks the backend through the same origin at
`http://localhost:3001/health`. Open [Graph](http://localhost:3001/knowledge-graph)
and select a project dataset. A focused canvas uses only the selected content graph.
The operators panel still uses the workspace permissions graph. New AX documents
carry the native `ax_memory` source. Existing AX notes are labeled from their
metadata. Untagged graph nodes display their type when available. These fallback
labels do not modify stored provenance or affect retrieval. The canvas hides
archived documents and their exclusive fragments, summaries and entities.
It also hides sets that lose their last connection through archival.
Use Undo decision in Memory Health to restore them and refresh the graph.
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
Cognee's Fastembed engine splits long inputs into consecutive token windows
and pools their vectors. Existing vectors remain in the index. Re-embedding
a long document can produce a different vector with the same model.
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
Update all three together. A release tag must resolve to the pinned source commit.
For main snapshots the loader verifies the short commit prefix. The current images
use [Cognee 1.6.17](https://github.com/topoteretes/cognee/releases/tag/v1.6.17).
The project pins Fastembed with `BAAI/bge-small-en-v1.5` to preserve the existing
index. Changing the embedding model is a separate reindexing operation.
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

The embedded graph backend uses a 512 MiB buffer pool per database
(`KUZU_BUFFER_POOL_SIZE`) and two query threads (`KUZU_NUM_THREADS`).
Total Cognee memory also includes other open databases, models and caches.

The same file's `x-agent` section configures agent recall/capture, summary token
budgets, memory text limits, the Cognee tool journal and `memory_*` timeouts.
These values are validated and read by the Python runtime; Compose ignores the
extension. Worker/API/MCP images include the file. After changing `x-agent`, run
`bash "$(git rev-parse --show-toplevel)/ax_local/rebuild-worker.sh"` and start a new session. Direct Python runs can
select another file with `POPOT_MEMORY_CONFIG` before startup. Inside Cognee this
variable points at `/app/popot-sync/config.json`, the mounted source file.
The shared `tool_evidence_chars` and `tool_evidence_count` remain in
`config/runtime.json → limits`: both memory capture and final task reports use them.

In **Graph → Mindmap**, select an entity to open **Saved knowledge**. The panel follows
its graph links to source chunks and their documents in the selected brain,
showing the complete excerpt, source, recorded/ingested date and expandable
extracted summaries. **Evidence and record metadata** retains the original
record, including evidence quotes, dates, model and references. Document,
fragment and summary labels use the note's readable title; graph IDs remain
unchanged. The existing **Records** view exposes technical provenance nodes.
Semantic neighbors are not treated as supporting evidence. Summaries are
automatically extracted and should be checked against the source excerpt.
The compact graph stream omits source text. When linked fragments lack text,
opening the panel requests the detailed JSON graph for the selected dataset
and matches nodes by ID. The browser reuses this response for 30 seconds.
Use **Retry** if the request fails. An empty panel means the current graph
view has no linked fragments for that entity. The default 1,000-node sample
can contain only code. The local `popot-agents` view loads the full graph
before filtering so notes remain visible.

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

- `mcp__cognee__recall(query, dataset_name, top_k, mode)` retrieves evidence from
  one project without asking a second LLM to generate an answer.
- `mcp__cognee__memory_status(dataset_name)` checks ingestion/indexing progress.
- `mcp__cognee__code_dependencies(query, dataset_name)` looks up a file or
  symbol on demand. It returns up to 24 candidate paths for ambiguous queries.
  For a single file it returns up to 24 entries per section and full counts
  for definitions, imports, outgoing dependencies and callers. The local
  snapshot may differ from the branch or revision in the worker checkout.

The worker sends automatic recall as untrusted history on the first working
model request of a turn. Later requests use the live conversation and tool
results. A resumed turn searches again. A native PR assessment that needs
no planning request skips automatic recall.

The global record and character limits remain upper bounds. For PR tasks
the planner requests up to two records and 3,000 JSON characters. QA and PR
implementation use four and 6,000. Other implementation tasks use six and
12,000. Review and security use five and 10,000. With an assigned SHA, a
record made entirely of checks needs matching revision evidence for every
check. Mixed records remain historical hints. The inspector reports
`revision_mismatch` for excluded checks and keeps the original data intact.

When a PR checkout is available, AX stores Git object IDs for up to 40
literal source paths mentioned in new notes. It records committed files at
capture time. On automatic recall the worker compares the IDs against the
assigned revision, falling back to the checkout HEAD. It flags changed or
missing sources in the agent context and Memory Inspector. Earlier records
without a baseline require verification. The worker reads Git tree metadata
only. This check cannot establish that a statement is true or see uncommitted
edits. Agents without a checkout still receive historical evidence.

When capture is eligible, the
existing summary request asks the configured model to select up to five
decisions, constraints, facts, fixes, checks, reusable failures or project rules.
User statements may support decisions and constraints only. Other kinds require
a quote from a primary tool observation. For structured errors and nonzero
shell exits the extractor gets a short error identifier and can only retain
a failure. The prompt asks for an observed check for a fix and a source path
for a rule. The quote check alone cannot establish that the check was adequate.
The runtime saves that compact record with date, role, model and repository references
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
The [AX incident monitor](../ax_local/README.md#автоматическая-диагностика)
can save a recent `OOMKilled` termination directly from kube-state-metrics in
the operator's memory project. The note includes the namespace, pod, container,
termination time and PromQL query. It excludes logs, model conclusions and
unverified causes of HTTP 503 or worker unavailability. Check current status
before using this historical observation.
Operational notes must preserve missing metrics (`no_data`) and uncertainty;
missing samples do not establish zero usage or wasted resources. The quote gate
checks provenance and quotation, not the semantic truth of every statement.
Existing records are not reclassified or deleted automatically.

### Retrieval modes

`x-agent.recall_mode` in [config.json](config.json) sets the automatic and MCP
default. Rebuild the worker after changing it. MCP callers can override the
mode for one query. All modes keep the same project and review scope.

- **CHUNKS** ranks source passages by vector similarity.
- **GRAPH_COMPLETION** uses Cognee's graph retrieval with `only_context` and
  `include_references`. AX discards the generated prompt and follows references
  to documents in the requested dataset. Graph results require an AX record
  whose reconstructed text matches the stored content hash. Other documents
  can still appear in passage search.
- **HYBRID** (default) runs passage, graph and lexical BM25 searches concurrently.
  BM25 can find exact tool names, error codes and symbols. The lexical channel
  also checks full GitHub pull request URLs against attributable AX references
  in the selected dataset. An exact owner, repository and PR number match
  doubles the final score of the eligible passage. Memory Health checks
  every result before identical trimmed text is merged. Each channel contributes
  `1 / (1 + rank)` once per text with ranks starting at 1. Passage order breaks
  ties unless the multilingual pass runs. The inspector retains the original
  passage score separately from the combined rank.

Hybrid recall can combine two complete AX documents that share a project,
nonempty references, the same source versions and at least one identical
statement. It emits each statement once and maps the original document IDs
and dates to their statement indexes in `sources`. It only combines facts,
rules, fixes and failures. Check results, user decisions, constraints,
partial passages and large combinations stay separate. This affects the
returned context only. Both originals remain independently reviewable.

Cognee applies its limit to raw passages or graph edges. AX requests 12 extra
candidates plus one per held document, then filters and deduplicates before
ranking. If too few remain and the channel can have more results, AX doubles
the window up to 256 within the original deadline. A failed expansion keeps
the previous eligible results. The requested final result limit is unchanged.

Hybrid recall also consults the dataset's Global Context Index and Truth
Subspace for up to two seconds inside the deadline. A matching document gets
a 1.15 multiplier. Where Cognee has coordinates for the chunk and the current
centroid epoch, lesson similarity adjusts its score. Both indexes can only
reorder eligible hits. They cannot add text or declare a claim verified.
Missing indexes and timeouts leave the base search usable.

All modes give a 1.25 multiplier to full AX records from the requesting
role or containing a shared rule, constraint or decision. Automatic recall
passes the role. Other roles still have access within the project. Queries
with ISO dates, today, yesterday or the last N days (English or Russian)
prefer records saved in that UTC range (1.6 inside, 0.6 outside). Undated
records stay neutral. This uses the recording date, which can differ from
the event date. Manual calls without a role retain the shared rule boost.

For hybrid queries containing letters outside ASCII, FastEmbed also ranks the
eligible candidates locally with `AX_MULTILINGUAL_MODEL`. It adds one reciprocal
rank per candidate and breaks ties in multilingual order. The pass runs when
at least two candidates survive and gets at most two seconds within the search
deadline. A busy or unavailable model leaves the original ranking intact.
The model downloads on first startup into the FastEmbed cache. Remove the
setting and recreate Cognee to disable this pass. The primary vector index
is unchanged. This pass cannot recover a missing candidate.

All modes apply ratings before the final top-k cutoff. Open **Sessions →
Project memory → Memory Inspector** and expand a selected result after the
turn ends. **Helpful** and **Unhelpful** replace your rating for this turn.
**Undo rating** clears it. Only full passages included in a model request
can be rated while the inspection is available. The local review database
keeps ratings and observed outcomes keyed by owner, dataset, text hash and
turn. Text changes start a new history. Counts of completed or blocked turns
are observational. When there is no net preference, a subsequent matching
file read or successful check can add a bounded boost below 15 percent.
At each search the boost uses completed turns from the last 30 days and
equals `0.15 * matches / (exposures + 2)`. Older observations without a
timestamp remain in history. Explicit votes do not expire. A failed or
blocked turn does not penalize a passage. No vote is inferred.
An ID in a response preview indicates a mention and cannot establish causality.

With H positive and U negative ratings, the relevance multiplier is
`2 ** ((H - U) / (H + U + 0.5))`. With no net preference, a verified or
corrected full document gets a 1.6 multiplier. This replaces any smaller
implicit boost. Ratings cannot restore excluded evidence. Grafana
shows current votes under **Passage ratings in Sessions** and timing and
fallback errors under the **multilingual** channel.

Searches have a 12-second ceiling within the remaining request budget.
Hybrid uses the surviving results if one channel times out, fails or
returns no eligible evidence. When all requested searches fail, AX records
the failure and continues without project memory. The existing per-record
and total context limits still apply. In **Sessions → Project memory →
Memory Inspector**, check the requested mode, fallback and source
before inspecting the model requests. `both` means chunks and graph, `all`
means all three, and `lexical` identifies BM25 alone or in a pair.

The [memory dashboard](http://127.0.0.1:3002/d/popot-memory/agent-memory-quality)
shows the retrieval channels for manual and automatic searches. Comparisons by mode
use finished AX turns with automatic recall in the last hour. Tokens and
repeated error messages refer to the whole turn. A mode with no observations
has no average. The exclusion ratio counts each candidate review, including
repeated candidates during expansion. Request counts distinguish selected
context actually sent to the model from requests without it. Neither metric
establishes that a particular fact influenced the answer.
The dashboard also counts reused checks and accepted path corrections.
Resume latency ends at the first successful workspace action, excluding
cache hits. Turns without a successful action contribute to the completion
rate only. The cost average includes only turns with reported prices and
can undercount when a provider omits some requests.
For a controlled comparison see [synthetic evaluation](../evals/README.md#качество-поиска-в-памяти).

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
Follow-up turns inherit the most recently identified project. A role can
provide a default via `memory_project` when no user turn identifies a project.
If the current message has one explicit `[project: my-project]` tag, that tag
takes precedence over GitHub links in the message. Distinct project tags,
multiple repositories without a tag, or no identifiable project and no
default cause AX to skip memory.

Several datasets can describe one repository. A GitHub PR URL alone selects
the GitHub dataset as primary. Adding `[project: popot-agents]` selects the
local dataset instead. Automatic recall, session history, ingestion status
and new notes always use the primary dataset.

For extra context, the model can call `recall` or `code_dependencies` on one dataset in the
primary dataset's `x-agent.recall_groups` entry in [config.json](config.json).
The local and GitHub datasets for this repository form one group. For example,
a PR reviewer can look up project notes in the local dataset and still save
its findings in the GitHub dataset. No additional search runs by default.
Returned passages can become part of the model's context.

Each group must contain at least two exact dataset names. A dataset can appear
only once across all groups. Omitting the setting or using an empty list keeps
all datasets isolated. Similar names and `x-local-source-datasets` grant no
access. Direct model-driven `remember` remains disabled. `cron_demo` remains
excluded.
Brains created with the earlier unhashed GitHub names remain in Cognee but are
not recalled automatically under the new names; review and migrate any notes
you still need before retiring those brains.

Extraction accepts JSON objects, arrays and text content blocks. For a single
`memories` array, the worker tolerates one missing or extra outer object brace
when the array itself parses in full. An invalid or
empty model response gets one bounded correction attempt; task tools and memory
writes are never retried by that correction.

Recall and capture share the existing turn deadline and have short request
timeouts. During a persistent AX run, an unreachable Cognee API during session
setup, recall or a status read triggers the shared [network wait](../ax_local/README.md#ax-network-wait).
Connectivity probes carry no credentials or user text. AX does not replay
memory capture or telemetry writes. An invalid summary or exhausted budget
does not turn a completed task into a failure. Model-driven memory calls also
degrade to recoverable tool errors when memory is disabled or no project is
known; repeating these calls does not create a structural task blocker.
Requests for a different project remain rejected. Worker events report
`memory_recalled`, `memory_saved`, `memory_skipped`, `memory_recall_failed` and
`memory_capture_failed`. Recall events and Cognee session tool traces distinguish
`retrieved`, `empty`, and `warming_up` outcomes. Older events used `useful`
for retrieval alone. Sessions and Agent Memory Quality also show whether a
unique project path from an included passage matched a successful `read_file`
or a fresh `run_checks` argument. Previously visible paths, flagged records and
ambiguous matches get no credit. Missing matches mean unknown influence.
These observations do not change recall ranking, retention or permissions.
For paired synthetic trials, `evals.memory_quality.evaluate` reports how often
adding context helped, hurt or left correctness unchanged. Without answer
trials the paired effect is unavailable.
Warming-up notices are not injected as project knowledge. Capture skipped for lack
of remaining time emits `memory_skipped` with `insufficient_time`.
A successful task answer alone does not prove indexing
completed. For `partial` and `blocked` results, AX keeps only evidence-backed
fixes, failure diagnoses and explicit user decisions or constraints. The session
journal retains intermediate observations. AX drops repeated text within a write.
Evidence checks still apply;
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
[UI and persistence setup](https://github.com/topoteretes/cognee/blob/4a799a79a14c1d8ccc609993cd5174ca71bbf3e5/docker-compose.yml).

## Sessions

The **Tasks** view groups agent turns by the AX continuation identifier for
the selected period. Expand a task to inspect its individual turns. The task
status comes from the latest run in that chain. A failed turn can belong to
a completed task. The header counts each linked task once, including blocked
tasks and waits. **Recent turns** keeps Cognee's latest 100 entries. Turns
without a matching AX run stay outside the task counts. If AX is unavailable,
the session list remains accessible.

The workflow card groups the selected turn with its root and children by AX
run ID and start time. It shows reported results, up to three errors per agent,
models observed in Phoenix or the saved profile, and links to Grafana and
available traces. **Artifacts** downloads validated exports from that run.
Older runs can have limited metadata.

**Trace completeness** compares per-worker AX model request counts with Phoenix
LLM spans and checks for missing agent spans. AX records counts when an agent
activation ends. Missing counters or a truncated sample leave coverage unknown.
**Export backlog** counts pending files across AX. **Quarantined** counts
unreadable JSON or invalid local records moved out of the retry queue. These
files remain in the private `quarantine/` directory under the Phoenix outbox.
The card groups errors from the most recent export pass. The last successful
export time resets on API restart.

**Self-improvement** reports Cognee graph enrichment runs for this session.
**Project memory → Automatic feedback** tracks the background analysis of a
single AX turn. The counter shows agent-context lessons accepted by Cognee
and, when distillation completes, the number of documents it produced. A
lesson can remain in session context without creating a project document.
Neither count confirms that the next agent will retrieve a particular note.
The private status expires after seven days. Older turns show **Not recorded**.

The backend reads `OLLAMA_API_KEY` from the root `.env` as `LLM_API_KEY`.
It uses Ollama Cloud's OpenAI-compatible endpoint with `OLLAMA_CLOUD_MODEL`
(default `deepseek-v4.1-flash:1017`). The API key stays out of the web and UI
containers. Fastembed stays local and `TELEMETRY_DISABLED=true`. With no key
the adapter disables both automatic feedback and automatic improvement.

`IMPROVE_AUTO_ENABLED=true` permits Cognee to improve eligible `remember`
requests and enables AX turn analysis. Set it to `"false"` in
[config.json](config.json) and recreate the backend to disable both paths.
AX turn analysis also requires `AUTO_FEEDBACK=true`. AX sends
`self_improvement=false` on individual note uploads to avoid a second,
dataset-wide run. Instead, AX schedules one `improve` run after a terminal
event with task tools, scoped to this dataset and turn ID. Only completed
turns without an AX memory write qualify. It skips cancellations and
memory-only turns. No old AX turns are replayed.
Other clients that enable improvement on upload can incur additional calls.

A provider can receive trace metadata including tool names, status, counts,
project, outcome and scrubbed errors. AX does not include raw command output
in the tool journal. Raw trace persistence and preference inference are disabled.

With automatic improvement enabled, the Cognee health job refreshes document
indexes and rebuilds Truth Subspace from project lessons on startup and every
six hours. These stages use local embeddings. Per-turn feedback does not
trigger a global rebuild. Grafana shows completed, skipped and failed builds
in **Project memory index builds · last 24 hours**. A dataset without lesson
anchors skips the truth adjustment.

### Repository code search

Open [Graph](http://localhost:3001/knowledge-graph) and select **popot-agents**.
**Knowledge** shows notes and skills by default. **Code** groups symbols under
their files when the index provides a file node and hides dependency records.
Select a file to see its module docstring, definitions, imports and connections.
Without a docstring, the panel uses indexed definitions when available.
**All** shows the underlying graph, including individual dependencies. Archived
notes stay hidden in every view. The **Code** tab on
[Search](http://localhost:3001/search) uses the same repository index.

`bash memory/up.sh` starts one background publisher for this checkout.
Every 15 seconds it reads the working-tree versions of Git-tracked Python,
JavaScript and TypeScript files in `ax_local`, `popot_agents`, `memory`, `evals`
and `scripts`, plus the root `pyproject.toml`. Test directories, symlinks and
untracked files are excluded. Stage file deletions so Git drops their paths.
An unreadable tracked file prevents publication of a partial snapshot.

After two identical samples, a changed snapshot goes to the local Cognee
container over Docker stdin. The API checks for it every 15 seconds, validates
paths and Python syntax, then runs Enola in its own process space using the
same repository identity. The code import disables document and vector
indexing. Cognee sweeps stale repository nodes and edges during reindexing.
The API records success only after ingestion completes. Static analysis
can miss dynamic calls and unresolved imports. Check the indexed timestamp
and confirm findings against the current source.

The publisher exits after three missed container checks. If you start Cognee
outside the launcher, run `python3 memory/index_code.py --start` to resume it.
For immediate submission without waiting for two samples, run
`python3 memory/index_code.py`. An unchanged snapshot skips ingestion.
Check `ax_local/.local/code-index.log` for publication failures and the Cognee
container logs for ingestion errors.

### Code context

AX workers with repository guidance use a separate, local code graph when
a task or delegated assignment mentions matching identifiers. For one checkout
the worker reads committed Python symbols, imports and direct calls, plus
JavaScript and TypeScript symbols and imports. It examines up to 128 files,
2 MB of blobs and 160 KB per file. The model receives up to eight matching
file summaries, cached for the current turn at that commit. No source files
are uploaded for indexing. Verify pending edits and missing links locally.

For AX memory notes that mention both a source file and a code identifier,
the worker uses the Enola binary from the pinned Cognee image. At save time
it records a body hash for an unambiguous declaration. On recall, a file
warning can include the current line and whether that body changed. Older
notes without a body hash can only get a location. An unchanged body does
not verify its callers, dependencies or the note itself.

The worker checks up to eight committed files of at most 160 KB each and
24 identifiers per lookup. Enola runs as the workspace user on temporary
copies, without the checkout's configuration, credentials or uncommitted
edits. Ambiguous results, missing symbols, a short deadline or a failed lookup
leave the file check in place. Hints use only spare context after note selection.
They do not change review or deletion decisions. Cognee's server-side
`DISTILLATION_MODE=coding` stays off because the server does not have the
worker's checkout and AX notes are not native coding lessons.

### Feedback limits

The background run has a 90-second timeout and one distillation batch.
The local Cognee adapter makes one attempt per structured request and
limits each response to 2,048 tokens. Extraction and curation can make
separate requests and incur charges outside the AX turn cost. No monetary
cap is enforced. A failed stage or timeout is shown separately from the task
and note status. An interrupted background job can show **Unconfirmed**.

### Memory Health

Expand **Memory Health** at the top of [Sessions](http://localhost:3001/sessions).
The counts cover project documents, independent of the session date filter.
The header and each project show document counts, individual AX notes in
document metadata and indexed nodes from the most recent graph inventory.
One document may contain several notes. Code symbols, dependencies, entities
and summaries are separate nodes. A dash indicates missing inventory data.
The graph canvas can display a subset or a more recent snapshot.
**Recheck sources** runs the local checks without calling a model. Expand a project
record for the reason, original preview, proposed replacement and last 20 changes.

- AX hides documents with conflicting literal `KEY=value` assignments within
  one dataset, unresolved Cognee conflicts with document evidence, rejected
  alternatives and check-only records at least 30 days old. One disputed statement can
  quarantine a whole document. Native records without AX metadata have limited
  text checks. **Active** means no matching rule, not proof of correctness.
- For datasets listed in `x-local-source-datasets` in [config.json](config.json), a single fact explicitly
  citing `memory/config.json` or `.github/workflows/ci.yml` can be verified
  or corrected. The supported facts are ten allowlisted settings and a single
  CI Python version. The uploaded text must match the AX metadata. No file
  path comes from a model. Only list aliases of the project mounted in this
  service. An empty or missing list disables local source corrections.
  Restart Cognee after changing the list. Other projects require manual verification.
- **Approve original** returns the original to AX. **Hold for review** hides
  a corrected or approved document. **Archive** hides a document without deleting
  it. **Undo decision** restores the preceding decision for that version.
  Graph keeps the original. Only AX automatic and MCP recall use the filtered
  endpoint. Existing session context and direct Cognee searches are unchanged.

Checks run on startup, every six hours, when opening this view and before AX
recall. Only the scheduled job performs automatic archiving. With
`IMPROVE_AUTO_ENABLED=true`, it archives exact duplicate AX turn documents
with matching references and check-only turn documents after seven days.
Decisions, user constraints, manual reviews and mixed documents with useful
findings are protected from age-based archival. Undo restores an archived
version and prevents automated archival of that unchanged version.

With an API key and `IMPROVE_REVIEW_CONFLICTS=true`, the scheduler compares
AX notes within one dataset. Kept and restored records can serve as references
for new duplicates without becoming automatic archive targets. Undo preserves
existing copies. The local multilingual encoder compares new notes against
eligible records in groups of 128. A score of 0.88 or higher supplies a hint
to the reviewer. The reviewer receives at most 24 records of 2,500 characters
each for duplicate detection. Archiving requires matching references, a
surviving version at least as recent, and preservation of rules, fixes and
failure conditions. The store checks both revisions. New session lessons
must match a local Cognee file and its content hash. Other native uploads
are excluded.

#### Deletion review

The scheduler sends up to 14 candidates and their nearest current project
notes to the configured model. It can restore a useful note or return only
selected original statements to AX. Corrections never replace the indexed
source with model-generated text. The reviewer must preserve fixes, rules,
failure conditions, decisions and constraints when selecting statements.

Every proposed deletion enters **Memory Health** with a reason and a deadline.
**Keep in memory** restores the original. **Approve deletion** schedules the
specific revision for backup and removal at the next scan. The seven-day
window starts when the proposal is created, independent of the age of the
document. After 168 hours the scheduler prioritizes a fresh model assessment.
The choices are deletion, restoration or a corrected selection. Missing
credentials, an exhausted quota, a model failure or an invalid answer leave
the decision pending. No response alone authorizes deletion. Review runs
on startup and every six hours, so completion can follow the deadline.

`AX_MEMORY_REVIEW_CALLS` limits document review to four requests per rolling
24 hours across projects, including failures. Set it to zero to pause model
decisions. Native conflict review has a separate allowance of one request per
rolling day. Turn feedback and normal task calls have separate budgets.
The daily counters, versioned decisions and deadlines survive restarts in
`popot-health.sqlite` on the Cognee system volume. Manual archives created
after the initial review stay archived until explicitly reconsidered.

Before removing a document the scheduler rechecks ownership, revision and
content, writes a private JSON backup, verifies its contents and uses Cognee's
single-document deletion API. A verified receipt is required to count a
deletion. The backups stay in `/cognee-storage/system/memory-backups`.
They contain private project knowledge. Restore one backup from the repository
root with the following command, substituting the original project and filename.

```bash
docker exec -w /app/popot-sync popot-memory-cognee-1 python reindex.py \
  --dataset PROJECT --backup /cognee-storage/system/memory-backups/FILE.json --apply
```

Restoration reindexes the saved content and links the old document ID.
A native session lesson returns as a project note. The original raw lesson
and metadata are preserved in its backup. This does not restore session
history or original graph IDs. The internal metrics include pending,
waiting and approved counts in `popot_health_cleanup` and confirmed
removals in `popot_health_purged_total`.

[Agent Memory Quality](http://127.0.0.1:3002/d/popot-memory/agent-memory-quality)
shows current counts, transitions per hour including reversals, excluded hits,
graph review outcomes and age of the last successful scheduled scan.
Transitions and excluded hits can count the same record more than once.
The metrics contain no note text or project IDs.

The first six panels track all datasets owned by the local Cognee user.
An independent inventory runs about once a minute without a model call.
**Memory inventory** counts documents (including held and archived files)
and individual AX notes. **Knowledge graph** counts nodes from Cognee's
latest indexed graph summaries. A missing graph count leaves a gap.

**Document changes** shows rolling one-hour counts. A new ID is a creation,
a missing ID is a deletion, and a changed content hash under the same ID is
an edit. A replacement is also a creation. It clears one outstanding deletion
when the same ID returns or a newly observed document links to the old ID
via `popot_memory.replaces_document_id` in the same dataset. The reindex
command supplies this metadata outside the indexed text. Unlinked uploads
leave the deletion unmatched. Source corrections affect AX recall and appear
separately from file edits. Undoing a manual hold does not count as a new
source correction.

The first complete inventory establishes a baseline. The snapshot, counters
and unmatched IDs survive restarts in `popot-health.sqlite`. Failed document
reads preserve the last snapshot. Check **Time since last complete inventory**
and `popot_health_inventory_errors_total` for collection failures. Operations
entirely between observations can be missed. Earlier deletions cannot be
reconstructed from the current inventory.

### Project memory

Open an AX turn and look for **Project memory** below **AX outcome**.
The card shows the destination project and polls every two seconds during the
turn. After acceptance it checks indexing every five seconds for up to two
minutes. Refresh the turn to check again later.

- **Memory read** shows the request, returned chunk count, an empty result,
  an index warming up or a failure. Extra MCP searches have a separate status.
  Retrieval cannot prove that the model used a particular fact in its response.
- **Memory Inspector** expands the automatic search query, elapsed time and
  ranked matches. Score is the raw value reported by Cognee when available,
  without conversion to a percentage. Identified chunks show up to 4,000
  characters of redacted text, a source and a date when available.
  Selection preserves retrieval order. Duplicate text, oversized records and
  records that exceed the remaining context budget are skipped individually.
  The worker serializes complete JSON records and can still fit a shorter
  lower-ranked result. Resuming a checkpoint refreshes the memory block.
  Warnings flag competing literal `KEY=value` settings in this result set and
  checks recorded at least 30 days ago. These warnings alone never delete data.
- **Model requests** lists the first and most recent attempts (up to 20),
  duration, a redacted response preview of up to 500 characters, requested
  tool names and errors. The counters cover all observed main model attempts.
  A request includes memory only if the selected block is present unchanged.
  A transport failure can leave delivery unconfirmed. Follow the Phoenix link
  and match `popot.request_id`. The LLM span lists `popot.memory.chunk_ids`
  from the actual request. Additional MCP reads appear as TOOL spans.
  Use the full Phoenix inputs and outputs to check for truncation.
- **Memory write** distinguishes preparing notes, saving, acceptance by Cognee
  and confirmed indexing. Expand the notes to see the kind and text of each
  curated statement. A lost save response leaves the result unconfirmed.
  **0 saved** on an older turn does not identify a cause.
- **Stored notes** verifies the exact statements against a Cognee document for
  the same owner, tenant and dataset. The card checks that document's
  `cognify_pipeline` status. Identical notes can match a previously stored
  document because Cognee deduplicates content.
- **Memory errors** shows the failing phase and exception when available.
  **Not recorded** means the required data is absent or expired.
  Recording the session journal itself does not add a project memory.

The worker sends bounded progress snapshots to the authenticated session
extension. Only the local dashboard can fetch the owner's snapshot. It uses
the existing Cognee key-value cache with a seven-day expiry, separate from
shared traces. The inspector includes the bounded, redacted query and previews
described above. These can still contain private project information. The snapshot
excludes full prompt histories, raw tool outputs and separate evidence metadata.
Earlier turns can show counts from their traces but lack inspector detail.

[Agent Memory Quality](http://127.0.0.1:3002/d/popot-memory/agent-memory-quality)
shows aggregate rates and recall latency. Prometheus scrapes the internal
Cognee endpoint on the local kind network. No query, document, session,
model output or project name is a metric label. The single Cognee worker
counts terminal AX turns with available automatic recall snapshots. Feedback
finishes separately. Counters reset on worker restart. Rates need at least
two scrapes and ratios remain undefined without observations. Completion
measures turn status, not independent task verification. Context size is in
characters because provider token usage covers the complete request.

The AX workflow card is read-only. It refreshes every five seconds while
the task runs or waits for the network. **Publication journal** lists the
action, repository, target and SHA. Verify unknown effects on the remote.
Use the [AX terminal](../ax_local/README.md#подтверждение-в-терминале) for
questions, publication approvals and [manual recovery](../ax_local/README.md#продолжение-остановленного-запуска).

The dashboard requires the local service account and a matching Cognee turn.
Only the local web gateway can use the card routes. The shared socket accepts
timestamped card and artifact reads. AX keeps its terminal socket private
inside the API container. Both Compose projects treat the shared
`popot-workflow-cards` volume as external. The launchers create it if missing
and reuse it in either startup order. Cognee mounts the volume read-only.
For a first start that bypasses the launchers, run
`docker volume create popot-workflow-cards` before Compose.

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
A wait for user input or publication approval closes the SDK turn as
`completed` while retaining the original AX `blocked` outcome and reason.
Other blocked turns and execution failures close as `failed`.

The local Sessions page reads retained lifecycle traces, compact results and
the read-only AX dashboard socket. It shows the attempt separately from the latest task state
in the same continuation chain. A confirmed publication must match the
requesting worker and run. Other unsuccessful attempts become `Recovered`
when the same worker completes a later turn in that chain. Routine checkpoints
remain `Partial`. Without AX evidence, the page keeps the recorded outcome.
After a new AX turn ends, Cognee keeps its user-scoped result for 90 days.
The result contains the role, outcome, reason code and tool and memory error
flags. It excludes requests, answers, commands and error text. Detailed traces
still expire after seven days. The result does not extend AX's own retention
or restore expired data. When only a task is known, the attempt displays
**No turn data**. The recent list falls back to the SDK label.

Issue sources distinguish model and infrastructure reason codes from tool
and memory errors. They describe the recorded turn. They can coexist and a
recovered tool error does not determine the final task outcome.

Open a session to see
the AX outcome, stop reason, and memory status (`available`, `degraded`, or
`unused`). The detail view shows recorded memory errors with their exception
type and capture phase when available. It lists bounded, redacted AX errors
separately. Missing lifecycle details appear as `Not recorded`.
The agent activity panels in Grafana link to a worker and observation time in
Sessions. This view also covers scheduled GitHub checks that have no Cognee turn.
It shows the recorded launch source, parent session for delegated work, model
requests received by the AX proxy during the activation, and the MCP stage and
reason when available. Legacy traces can lack a launch source or a failure reason.
For a failed AX turn, the authenticated local service user can open provider diagnostics.
Cognee uses its server-side Phoenix viewer key to find the trace for that agent during
the recorded turn. Counts and roles cover model failures across that trace. DNS errors
and closed connections appear separately. A recorded HTTP 502 with no transport
details displays an unknown cause. Historical turns can use traces already in Phoenix.
An already recorded tool failure is not counted again by the terminal trace.
Repeated terminal events leave usage and traces unchanged. The page recalculates labels on read
without rewriting session records or trace history.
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
