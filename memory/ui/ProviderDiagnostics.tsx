"use client";

import { createElement, Fragment, useEffect, useState } from "react";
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
  const failures = report?.failures ?? [];
  return createElement("section", { "aria-label": "Provider diagnostics" },
    !!failures.length && createElement("div", null, "Model request failures in this run"),
    failures.map((failure) => createElement("div", { key: JSON.stringify([failure.host, failure.kind]) },
      createElement("strong", null, providerFailureLabel(failure.kind)),
      failure.host && createElement(Fragment, null, " · ", createElement("code", null, failure.host)),
      " · ", failure.count, " ", failure.count === 1 ? "request" : "requests",
      failure.roles.length > 0 && createElement(Fragment, null, " · ", failure.roles.join(", ")),
    )),
    !failures.length && unknown502 && createElement("div", null, "HTTP 502 · Cause unknown"),
    report?.truncated && createElement("div", null, "Counts cover 4,096 sampled failures."),
    unavailable && createElement("div", null, "Provider diagnostics unavailable"),
    trace && createElement("a", { href: trace, target: "_blank", rel: "noreferrer" }, "Open run trace in Phoenix"),
  );
}
