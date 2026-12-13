"use client";

import { useEffect, useState } from "react";
import { useCogniInstance } from "@/modules/tenant/TenantProvider";
import WorkflowCard from "./WorkflowCard";
import { providerFailureLabel, type TraceSample } from "./sessionDiagnostics";

type Failure = { host: string | null; kind: string; count: number; roles: string[] };
const origins: Record<string, string> = {
  direct: "Direct AX request", delegation: "Parent agent", schedule: "Scheduled task",
  github_mcp_probe: "Scheduled GitHub MCP check",
};
type Report = {
  worker?: string; role?: string; origin?: string; parent?: string; modelRequests?: number | null;
  started?: string; ended?: string; outcome?: string;
  mcp?: { server?: string; stage?: string; reason?: string; attempt?: number; ok: boolean };
  sample?: TraceSample; models?: Record<string, string[]>; trace: string | null; project?: string; failures: Failure[]; truncated?: boolean };

export default function ProviderDiagnostics({ sessionId, refreshNonce, unknown502, at }: {
  sessionId: string; refreshNonce: number; unknown502?: boolean; at?: number;
}) {
  const { cogniInstance } = useCogniInstance();
  const [report, setReport] = useState<Report | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  useEffect(() => {
    if (!cogniInstance) return;
    const controller = new AbortController();
    async function load() {
      try {
        const response = await cogniInstance!.fetch(
          `/v1/popot/sessions/${encodeURIComponent(sessionId)}/provider-diagnostics${at ? `?at=${at}` : ""}`,
          { signal: controller.signal },
        );
        if (!response.ok) throw new Error("Diagnostics unavailable");
        const data: Report = await response.json();
        if (!controller.signal.aborted) {
          setReport(data);
          setUnavailable(false);
        }
      } catch {
        if (!controller.signal.aborted) setUnavailable(true);
      }
    }
    void load();
    return () => controller.abort();
  }, [cogniInstance, sessionId, refreshNonce, at]);


  const trace = report?.trace && report.project
    ? `http://127.0.0.1:6006/projects/${encodeURIComponent(report.project)}/traces/${encodeURIComponent(report.trace)}`
    : null;
  return <section aria-label="Provider diagnostics">
    {!at && <WorkflowCard sessionId={sessionId} refreshNonce={refreshNonce} models={report?.models}
      trace={report?.trace} sample={report?.sample} />}
    {report?.worker && <>
      <div>Worker <code>{report.worker}</code> · {report.role}</div>
      <div>Started by · {origins[report.origin ?? ""] ?? "Origin not recorded"}{report.parent && <> · <code>{report.parent}</code></>}</div>
      {report.started && <div>{new Date(report.started).toLocaleString()} – {report.ended && new Date(report.ended).toLocaleString()} · {report.outcome}</div>}
      <div>Model requests by this worker · {report.modelRequests ?? "Not recorded"}</div>
    </>}
    {report?.mcp && <div>{report.mcp.server ?? "MCP"} · {report.mcp.stage ?? "Stage not recorded"} · {report.mcp.ok
      ? "Succeeded" : (report.mcp.reason ?? "Cause not recorded")}{report.mcp.attempt && <> · attempt {report.mcp.attempt}</>}</div>}
    {at && report && !report.worker && <div>No worker trace recorded at this time.</div>}
    {!!report?.failures.length && <div>{at ? "Model request failures by this worker" : "Model request failures in this run"}</div>}
    {report?.failures.map(f => <div key={JSON.stringify([f.host, f.kind])}>
      <strong>{providerFailureLabel(f.kind)}</strong>
      {f.host && <> · <code>{f.host}</code></>} · {f.count} {f.count === 1 ? "request" : "requests"}
      {f.roles.length > 0 && <> · {f.roles.join(", ")}</>}
    </div>)}
    {!report?.failures.length && unknown502 && <div>HTTP 502 · Cause unknown</div>}
    {report?.truncated && <div>Counts cover 4,096 sampled failures.</div>}
    {unavailable && <div>Provider diagnostics unavailable</div>}
    {trace && <a href={trace} target="_blank" rel="noreferrer">Open run trace in Phoenix</a>}
  </section>;
}
