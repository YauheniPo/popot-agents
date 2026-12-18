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

function diagnosticsPath(sessionId: string, at?: number) {
  const base = "/v1/popot/sessions/" + encodeURIComponent(sessionId) + "/provider-diagnostics";
  return at ? base + "?at=" + at : base;
}

function reportTraceUrl(report: Report | null) {
  if (!report?.trace || !report.project) return null;
  return "http://127.0.0.1:6006/projects/" + encodeURIComponent(report.project)
    + "/traces/" + encodeURIComponent(report.trace);
}

function renderWorker(report: Report | undefined) {
  if (!report?.worker) return null;
  return createElement(Fragment, null,
    createElement("div", null, "Worker ", createElement("code", null, report.worker), " · ", report.role),
    createElement("div", null, "Started by · ", origins[report.origin ?? ""] ?? "Origin not recorded",
      report.parent && createElement(Fragment, null, " · ", createElement("code", null, report.parent))),
    report.started && createElement("div", null, new Date(report.started).toLocaleString(), " – ",
      report.ended && new Date(report.ended).toLocaleString(), " · ", report.outcome),
    createElement("div", null, "Model requests by this worker · ", report.modelRequests ?? "Not recorded"),
  );
}

function renderMcp(mcp: Report["mcp"]) {
  if (!mcp) return null;
  const outcome = mcp.ok ? "Succeeded" : (mcp.reason ?? "Cause not recorded");
  return createElement("div", null, mcp.server ?? "MCP", " · ", mcp.stage ?? "Stage not recorded", " · ", outcome,
    mcp.attempt && createElement(Fragment, null, " · attempt ", mcp.attempt));
}

function renderFailure(failure: Failure) {
  return createElement("div", { key: JSON.stringify([failure.host, failure.kind]) },
    createElement("strong", null, providerFailureLabel(failure.kind)),
    failure.host && createElement(Fragment, null, " · ", createElement("code", null, failure.host)),
    " · ", failure.count, " ", failure.count === 1 ? "request" : "requests",
    failure.roles.length > 0 && createElement(Fragment, null, " · ", failure.roles.join(", ")),
  );
}

function renderFailures(failures: Failure[], at: number | undefined, unknown502: boolean | undefined) {
  if (failures.length) return createElement(Fragment, null,
    createElement("div", null, at ? "Model request failures by this worker" : "Model request failures in this run"),
    failures.map(renderFailure));
  return unknown502 ? createElement("div", null, "HTTP 502 · Cause unknown") : null;
}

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
        const response = await cogniInstance!.fetch(diagnosticsPath(sessionId, at),
          { signal: controller.signal });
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
  const trace = reportTraceUrl(report);
  return createElement("section", { "aria-label": "Provider diagnostics" },
    !at && createElement(WorkflowCard, { sessionId, refreshNonce, models: report?.models,
      trace: report?.trace, sample: report?.sample }),
    renderWorker(report ?? undefined),
    renderMcp(report?.mcp),
    at && report && !report.worker && createElement("div", null, "No worker trace recorded at this time."),
    renderFailures(report?.failures ?? [], at, unknown502),
    report?.truncated && createElement("div", null, "Counts cover 4,096 sampled failures."),
    unavailable && createElement("div", null, "Provider diagnostics unavailable"),
    trace && createElement("a", { href: trace, target: "_blank", rel: "noreferrer" }, "Open run trace in Phoenix"),
  );
}
