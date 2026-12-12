"use client";

import { useEffect, useState } from "react";
import { useCogniInstance } from "@/modules/tenant/TenantProvider";
import { providerFailureLabel } from "./sessionDiagnostics";

type Failure = { host: string | null; kind: string; count: number; roles: string[] };
type Report = { trace: string | null; project?: string; failures: Failure[]; truncated?: boolean };

export default function ProviderDiagnostics({ sessionId, refreshNonce, unknown502 }: {
  sessionId: string; refreshNonce: number; unknown502: boolean;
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
          `/v1/popot/sessions/${encodeURIComponent(sessionId)}/provider-diagnostics`,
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
  }, [cogniInstance, sessionId, refreshNonce]);

  if (!report && !unavailable) return null;
  const trace = report?.trace && report.project
    ? `http://127.0.0.1:6006/projects/${encodeURIComponent(report.project)}/traces/${encodeURIComponent(report.trace)}`
    : null;
  return <section aria-label="Provider diagnostics">
    {!!report?.failures.length && <div>Model request failures in this run</div>}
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
