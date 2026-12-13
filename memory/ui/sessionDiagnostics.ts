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

export function sessionDiagnostics(traces: SessionTrace[]) {
  const end = traces.find(trace => /^popot\.[a-zA-Z0-9_-]+\.(completed|failed)$/.test(trace.origin_function ?? '')
    && record(trace.method_return_value))?.method_return_value;
  if (!record(end)) return null;

  const details = new Map<string, string>();
  const errors = strings(end.memory_errors);
  let memoryRead = errors.includes("cognee.recall") ? "Recall failed" : "Not recorded";
  let capturePhase: unknown;
  let extraReads = 0;
  for (const { origin_function, method_return_value: value } of traces) {
    if (origin_function !== 'popot.tools' || !record(value) || !Array.isArray(value.tool_batches)) continue;
    for (const step of value.tool_batches.flat()) {
      if (!record(step) || typeof step.name !== "string") continue;
      if (step.name === "cognee.recall") memoryRead = readLabel(step);
      if (step.name === "mcp__cognee__recall" && step.status === "success") extraReads++;
      if (step.status !== "error" || !errors.includes(step.name)) continue;
      if (step.name === "memory.capture") capturePhase = step.phase;
      const description = strings([step.phase, step.error_type]).join(', ');
      if (description) details.set(step.name, `${step.name} (${description})`);
    }
  }
  return {
    project: typeof end.project === "string" ? end.project : null,
    outcome: typeof end.outcome === 'string' ? end.outcome : null,
    reason: typeof end.reason === 'string' ? end.reason : null,
    memory: typeof end.memory_status === 'string' ? end.memory_status : null,
    memoryRead: extraReads ? memoryRead + " · MCP recall calls succeeded × " + extraReads : memoryRead,
    memoryWrite: writeLabel(end.memories_saved, errors.includes("memory.capture"), capturePhase),
    errors: errors.map(name => details.get(name) ?? name),
    taskErrors: strings(end.errors),
  };
}

export function providerFailureLabel(kind: string) {
  const labels: Record<string, string> = {
    dns_error: "DNS lookup failed", connection_closed: "Connection closed", timeout: "Connection timed out",
    transport_error: "Transport error", unknown: "Cause unknown",
  };
  if (labels[kind]) return labels[kind];
  const code = /^(upstream|unknown)_http_([0-9]{3})$/.exec(kind);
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

export function feedbackLabel(feedback?: Feedback) {
  if (!feedback) return "Not recorded";
  const {state, lessons, documents, stage} = feedback;
  if (state === "completed" && lessons != null) {
    const saved = documents == null ? "" : " · " + documents + (documents === 1 ? " document" : " documents");
    return "Completed · " + lessons + (lessons === 1 ? " lesson" : " lessons") + saved;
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
    results: {rank: number; id: string; retrieval?: string; decision: "selected"|"duplicate"|"record_limit"|"context_limit";
      text: string; chars: number; score?: number; recorded_at?: string; source?: string; warnings?: string[];
      mentioned?: boolean; rating?: PassageRating}[];
    requests: {id: string; included: boolean; elapsed_ms: number; response: string; tools: string[]; error: string}[];
  };
  feedback?: Feedback;
  active: boolean; read?: string; chunks?: number; write?: string;
  datasetId: string; project?: string; document?: string; indexed?: boolean;
  tool_read?: "requesting" | "failed" | "returned";
  notes?: {kind: string; text: string}[];
};

export function memoryActivity(data: MemorySnapshot | null, history: ReturnType<typeof sessionDiagnostics>) {
  let read = history?.memoryRead ?? "Not recorded";
  let write = history?.memoryWrite ?? "Not recorded";
  if (!data) return {read, write};
  const count = data.notes?.length ?? 0;
  const notes = count + (count === 1 ? " note" : " notes");
  if (data.active && data.read === "requesting") read = "Requesting memory";
  else if (data.read === "failed") read = "Recall failed";
  else if (data.read === "pending" && !history) read = data.active ? "Waiting for recall" : "Not requested";
  else if (data.read && ["useful", "warming_up", "empty"].includes(data.read))
    read = readLabel({status:"success", recall_outcome:data.read, chunks:data.chunks});
  const info = data.inspection;
  if (info?.results.length) {
    const selected = info.results.filter(r => r.decision === 'selected').length;
    read = info.results.length + ' found · ' + selected + ' selected · ' +
      (info.attempts ? `context in ${info.with_memory}/${info.attempts} model requests` : 'no model requests recorded');
  }
  if (data.tool_read === "requesting" && data.active) read += " · MCP search in progress";
  if (data.tool_read === "failed") read += " · Last MCP search failed";
  if (data.tool_read === "returned") read += " · Last MCP search returned";
  if (data.write === "accepted") write = writeLabel(count, false, null);
  if (data.write === "skipped") write = "Skipped after recall failure";
  if (data.write === "insufficient_time") write = "Skipped · time limit";
  if (data.write === "nothing_durable") write = "0 saved · no eligible notes";
  if (data.write === "summary_failed") write = "Summary failed · 0 saved";
  if (data.write === "save_unconfirmed") write = "Save failed · result unconfirmed";
  if (data.active && data.write === "pending") write = "Not started";
  if (data.write === "summarizing" && data.active) write = "Preparing notes";
  if (data.write === "saving") {
    if (data.active) write = "Saving " + notes;
    else if (!history) write = "Save result unconfirmed";
  }
  if (data.write === "accepted" && data.document && count) write = notes + (data.indexed ? " saved and indexed" : " saved · indexing unconfirmed");
  return {read, write};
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
