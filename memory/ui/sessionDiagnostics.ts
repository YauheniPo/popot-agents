type SessionTrace = { origin_function?: string; method_return_value?: unknown };

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
}

function readLabel(step: Record<string, unknown>) {
  if (step.status === "error") return "Recall failed";
  if (step.status !== "success") return "Not recorded";
  if (step.recall_outcome === "warming_up") return "Index warming up";
  if (step.recall_outcome === "empty") return "No matches";
  const n = step.chunks;
  if (typeof n === "number" && Number.isSafeInteger(n) && n > 0) {
    return n + (n === 1 ? " chunk retrieved" : " chunks retrieved");
  }
  return "Recall succeeded · count unknown";
}

function writeLabel(count: unknown, failed: boolean, phase: unknown) {
  if (failed) {
    if (phase === "summary") return "Summary failed · 0 saved";
    if (phase === "save") return "Save failed · result unconfirmed";
    return "Capture failed";
  }
  if (typeof count !== "number" || !Number.isSafeInteger(count) || count < 0) return "Not recorded";
  if (!count) return "0 saved";
  return count + (count === 1 ? " note" : " notes") + " accepted · indexing unverified";
}

function endingReport(traces: SessionTrace[]) {
  const match = traces.find(trace => /^popot\.[a-zA-Z0-9_-]+\.(completed|failed)$/.test(trace.origin_function ?? '')
    && record(trace.method_return_value));
  return match ? match.method_return_value : undefined;
}

function toolSteps(traces: SessionTrace[]) {
  const steps: Record<string, unknown>[] = [];
  for (const { origin_function, method_return_value: value } of traces) {
    if (origin_function !== 'popot.tools' || !record(value) || !Array.isArray(value.tool_batches)) continue;
    for (const step of value.tool_batches.flat()) {
      if (record(step) && typeof step.name === "string") steps.push(step);
    }
  }
  return steps;
}

function collectToolEvidence(traces: SessionTrace[], errors: string[]) {
  const details = new Map<string, string>();
  let memoryRead = errors.includes("cognee.recall") ? "Recall failed" : "Not recorded";
  let capturePhase: unknown;
  let extraReads = 0;
  for (const step of toolSteps(traces)) {
    const name = step.name as string;
    if (name === "cognee.recall") memoryRead = readLabel(step);
    if (name === "mcp__cognee__recall" && step.status === "success") extraReads++;
    if (step.status !== "error" || !errors.includes(name)) continue;
    if (name === "memory.capture") capturePhase = step.phase;
    const description = strings([step.phase, step.error_type]).join(', ');
    if (description) details.set(name, `${name} (${description})`);
  }
  return { details, memoryRead, capturePhase, extraReads };
}

export function sessionDiagnostics(traces: SessionTrace[]) {
  const end = endingReport(traces);
  if (!record(end)) return null;
  const errors = strings(end.memory_errors);
  const collected = collectToolEvidence(traces, errors);
  const memoryRead = collected.extraReads
    ? collected.memoryRead + " · MCP recall calls succeeded × " + collected.extraReads : collected.memoryRead;
  return {
    project: typeof end.project === "string" ? end.project : null,
    outcome: typeof end.outcome === 'string' ? end.outcome : null,
    reason: typeof end.reason === 'string' ? end.reason : null,
    memory: typeof end.memory_status === 'string' ? end.memory_status : null,
    memoryRead,
    memoryWrite: writeLabel(end.memories_saved, errors.includes("memory.capture"), collected.capturePhase),
    errors: errors.map(name => collected.details.get(name) ?? name),
    taskErrors: strings(end.errors),
  };
}

export function providerFailureLabel(kind: string) {
  const labels: Record<string, string> = {
    dns_error: "DNS lookup failed", connection_closed: "Connection closed", timeout: "Connection timed out",
    transport_error: "Transport error", unknown: "Cause unknown",
  };
  if (labels[kind]) return labels[kind];
  const code = /^(upstream|unknown)_http_(\d{3})$/.exec(kind);
  if (!code) return "Cause unknown";
  if (code[1] === "upstream" && code[2] === "502") return "Provider HTTP 502 · Cause unknown";
  return code[1] === "upstream" ? `Provider HTTP ${code[2]}` : `HTTP ${code[2]} · Cause unknown`;
}

/** Preserve a Grafana observation across local sign-in without forwarding arbitrary URLs. */
export function workerObservation(search: string) {
  const params = new URLSearchParams(search);
  const id = params.get("worker") ?? "";
  const time = params.get("at") ?? "";
  const at = Number(time);
  return /^[a-f0-9]{16}$/.test(id) && /^\d{1,13}$/.test(time) && at > 0 && at <= 4102444800000
    ? { id, at } : null;
}

export function localWorkerRedirect(target: "/" | "/local-login", location: Pick<Location, "pathname" | "search">) {
  const view = (location.pathname === "/sessions" || location.pathname === "/local-login")
    ? workerObservation(location.search) : null;
  if (!view) return target;
  return `${target === "/" ? "/sessions" : target}?worker=${view.id}&at=${view.at}`;
}

export type TraceSample = { counts: Record<string, number>; agents: string[]; truncated?: boolean };

export function traceCoverage(expected?: Record<string, number>, observed?: TraceSample, workers: string[] = []) {
  if (!observed || !expected || !Object.keys(expected).length) return "Trace completeness unknown";
  if (observed.truncated) return "Trace completeness unknown · sample limit reached";
  if ([...workers, ...observed.agents].some(id => expected[id] === undefined))
    return "Trace completeness unknown · AX counters unavailable for some agents";
  let total = 0, matched = 0, extra = 0, missingAgents = 0;
  for (const [worker, expectedCalls] of Object.entries(expected)) {
    total += expectedCalls;
    matched += Math.min(expectedCalls, observed.counts[worker] ?? 0);
    if (!observed.agents.includes(worker)) missingAgents++;
  }
  for (const [worker, count] of Object.entries(observed.counts)) {
    extra += Math.max(0, count - (expected[worker] ?? 0));
  }
  const issues = [
    total > matched && (total - matched) + " missing LLM spans",
    extra && extra + " extra LLM spans",
    missingAgents && missingAgents + " missing agent spans",
  ].filter(Boolean);
  return matched + " of " + total + " model requests · " + (issues.join(" · ") || "matched");
}

export function loopLabel(reason: unknown, errors: unknown) {
  if (reason === "inspection_loop") {
    const detail = strings(errors).find(e => /^Loop detected after \d+ rounds with /.test(e));
    return detail ? "LOOP DETECTED · " + detail.slice("Loop detected after ".length) : "LOOP DETECTED";
  }
  if (reason === "repeated_read_loop") return "LOOP DETECTED · Unchanged reads";
  if (reason === "output_read_loop") return "LOOP DETECTED · Output read errors";
  if (reason === "tool_loop_detected") return "LOOP DETECTED · Repeated tool calls";
  return null;
}

type Feedback = {state: string; lessons?: number; documents?: number; stage?: string};

function documentsSuffix(documents?: number) {
  if (documents == null) return "";
  return " · " + documents + (documents === 1 ? " document" : " documents");
}

export function feedbackLabel(feedback?: Feedback) {
  if (!feedback) return "Not recorded";
  const {state, lessons, documents, stage} = feedback;
  if (state === "completed" && lessons != null) {
    return "Completed · " + lessons + (lessons === 1 ? " lesson" : " lessons") + documentsSuffix(documents);
  }
  const labels: Record<string, string> = {
    running: "Analyzing turn", failed: "Failed", skipped: "Skipped", disabled: "Disabled",
  };
  return (labels[state] ?? "Unconfirmed") + (stage ? " · " + stage : "");
}

export type PassageRating = {helpful: number; unhelpful: number; vote: "helpful"|"unhelpful"|null;
  outcomes: Record<string, number>};

export type MemorySnapshot = {
  inspection?: {
    mode?: string; fallback?: string | null;
    query: string; elapsed_ms?: number; context_chars: number; attempts: number; with_memory: number;
    results: {rank: number; id: string; retrieval?: string; decision: "selected"|"duplicate"|"record_limit"|"context_limit"|"revision_mismatch";
      text: string; chars: number; score?: number; recorded_at?: string; source?: string; warnings?: string[];
      action_match?: "read_file" | "run_checks" | null;
      mentioned?: boolean; rating?: PassageRating}[];
    requests: {id: string; included: boolean; elapsed_ms: number; response: string; tools: string[]; error: string}[];
  };
  feedback?: Feedback;
  active: boolean; read?: string; chunks?: number; write?: string;
  datasetId: string; project?: string; document?: string; indexed?: boolean;
  tool_read?: "requesting" | "failed" | "returned";
  notes?: {kind: string; text: string}[];
};

function baseReadState(data: MemorySnapshot, history: ReturnType<typeof sessionDiagnostics>) {
  if (data.active && data.read === "requesting") return "Requesting memory";
  if (data.read === "failed") return "Recall failed";
  if (data.read === "pending" && !history) return data.active ? "Waiting for recall" : "Not requested";
  if (data.read && ["retrieved", "useful", "warming_up", "empty"].includes(data.read))
    return readLabel({status:"success", recall_outcome:data.read, chunks:data.chunks});
  return history?.memoryRead ?? "Not recorded";
}

function inspectionRead(data: MemorySnapshot) {
  const info = data.inspection;
  if (!info?.results.length) return null;
  const selected = info.results.filter(result => result.decision === 'selected').length;
  const context = info.attempts ? `context in ${info.with_memory}/${info.attempts} model requests`
    : 'no model requests recorded';
  return `${info.results.length} found · ${selected} selected · ${context}`;
}

function toolReadSuffix(data: MemorySnapshot) {
  if (data.tool_read === "requesting" && data.active) return " · MCP search in progress";
  if (data.tool_read === "failed") return " · Last MCP search failed";
  if (data.tool_read === "returned") return " · Last MCP search returned";
  return "";
}

const fixedWrites: Record<string, string> = {
  skipped: "Skipped after recall failure", insufficient_time: "Skipped · time limit",
  nothing_durable: "0 saved · no eligible notes", summary_failed: "Summary failed · 0 saved",
  save_unconfirmed: "Save failed · result unconfirmed",
};

function acceptedWrite(data: MemorySnapshot, count: number, notes: string) {
  if (!data.document || !count) return writeLabel(count, false, null);
  return notes + (data.indexed ? " saved and indexed" : " saved · indexing unconfirmed");
}

function savingWrite(data: MemorySnapshot, history: ReturnType<typeof sessionDiagnostics>, notes: string) {
  if (data.active) return "Saving " + notes;
  if (!history) return "Save result unconfirmed";
  return history.memoryWrite;
}

function activeWrite(data: MemorySnapshot) {
  if (!data.active) return null;
  if (data.write === "pending") return "Not started";
  if (data.write === "summarizing") return "Preparing notes";
  return null;
}

function writeState(data: MemorySnapshot, history: ReturnType<typeof sessionDiagnostics>, count: number, notes: string) {
  if (data.write === "accepted") return acceptedWrite(data, count, notes);
  if (data.write === "saving") return savingWrite(data, history, notes);
  const active = activeWrite(data);
  if (active !== null) return active;
  if (data.write && data.write in fixedWrites) return fixedWrites[data.write];
  return history?.memoryWrite ?? "Not recorded";
}

export function memoryActivity(data: MemorySnapshot | null, history: ReturnType<typeof sessionDiagnostics>) {
  if (!data) return {read: history?.memoryRead ?? "Not recorded", write: history?.memoryWrite ?? "Not recorded"};
  const count = data.notes?.length ?? 0;
  const notes = count + (count === 1 ? " note" : " notes");
  const read = (inspectionRead(data) ?? baseReadState(data, history)) + toolReadSuffix(data);
  return {read, write: writeState(data, history, count, notes)};
}

export function healthTotals(projects: {counts: Record<string, number>}[]) {
  const sums = {total:0, pending:0, corrected:0, archived:0};
  for (const {counts} of projects) {
    sums.total += Object.values(counts).reduce((a,b) => a+b, 0);
    sums.pending += (counts.disputed ?? 0) + (counts.stale ?? 0);
    sums.corrected += counts.corrected ?? 0;
    sums.archived += counts.archived ?? 0;
  }
  return sums;
}

export type Turn = {status: string; task?: string; issues?: string[]};
export type TaskSummary = {
  turns: Record<string, Turn>;
  tasks: {id:string; status:string; turns:{id:string; at:number; role?:string|null}[]}[];
  unlinked:number;
};

export function taskCounts(summary: TaskSummary | null) {
  if (!summary?.tasks?.length) return "No linked AX tasks";
  const counts = new Map<string, number>();
  for (const {status} of summary.tasks) counts.set(status, (counts.get(status) ?? 0) + 1);
  const total = summary.tasks.length;
  return [`${total} AX ${total === 1 ? "task" : "tasks"}`, ...Array.from(counts, ([status,count]) =>
    `${count} ${status}`)].join(" · ");
}
