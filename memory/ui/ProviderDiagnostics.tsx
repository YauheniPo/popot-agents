"use client";

import { createElement, Fragment, useEffect, useState } from "react";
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

  if (!report && !unavailable) return null;
  const trace = report?.trace && report.project
    ? `http://127.0.0.1:6006/projects/${encodeURIComponent(report.project)}/traces/${encodeURIComponent(report.trace)}`
    : null;
  const failures = report?.failures ?? [];
  return createElement("section", { "aria-label": "Provider diagnostics" },
    !at && createElement(WorkflowCard, { sessionId, refreshNonce, models: report?.models,
      trace: report?.trace, sample: report?.sample }),
    report?.worker && createElement(Fragment, null,
      createElement("div", null, "Worker ", createElement("code", null, report.worker), " · ", report.role),
      createElement("div", null, "Started by · ", origins[report.origin ?? ""] ?? "Origin not recorded",
        report.parent && createElement(Fragment, null, " · ", createElement("code", null, report.parent))),
      report.started && createElement("div", null, new Date(report.started).toLocaleString(), " – ",
        report.ended && new Date(report.ended).toLocaleString(), " · ", report.outcome),
      createElement("div", null, "Model requests by this worker · ", report.modelRequests ?? "Not recorded"),
    ),
    report?.mcp && createElement("div", null, report.mcp.server ?? "MCP", " · ",
      report.mcp.stage ?? "Stage not recorded", " · ",
      report.mcp.ok ? "Succeeded" : (report.mcp.reason ?? "Cause not recorded"),
      report.mcp.attempt && createElement(Fragment, null, " · attempt ", report.mcp.attempt)),
    at && report && !report.worker && createElement("div", null, "No worker trace recorded at this time."),
    !!failures.length && createElement("div", null,
      at ? "Model request failures by this worker" : "Model request failures in this run"),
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
