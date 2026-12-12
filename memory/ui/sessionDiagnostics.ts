type SessionTrace = { origin_function?: string; method_return_value?: unknown };

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
}

export function sessionDiagnostics(traces: SessionTrace[]) {
  const end = traces.find(trace => /^popot\.[a-zA-Z0-9_-]+\.(completed|failed)$/.test(trace.origin_function ?? '')
    && record(trace.method_return_value))?.method_return_value;
  if (!record(end)) return null;

  const details = new Map<string, string>();
  const errors = strings(end.memory_errors);
  for (const { origin_function, method_return_value: value } of traces) {
    if (origin_function !== 'popot.tools' || !record(value) || !Array.isArray(value.tool_batches)) continue;
    for (const step of value.tool_batches.flat()) {
      if (!record(step) || step.status !== 'error' || typeof step.name !== 'string' || !errors.includes(step.name)) continue;
      const description = strings([step.phase, step.error_type]).join(', ');
      if (description) details.set(step.name, `${step.name} (${description})`);
    }
  }
  return {
    outcome: typeof end.outcome === 'string' ? end.outcome : null,
    reason: typeof end.reason === 'string' ? end.reason : null,
    memory: typeof end.memory_status === 'string' ? end.memory_status : null,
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
