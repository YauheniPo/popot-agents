"use client";

import { useEffect, useState } from "react";
import { useCogniInstance } from "@/modules/tenant/TenantProvider";

import { loopLabel, traceCoverage, type TraceSample } from "./sessionDiagnostics";

type Publication = {
  id: string; repo: string; action: string; target: string; sha: string; digest?: string; state: string;
};
type FileRef = { name: string; sha256: string };
type Row = {
  id: string; role: string; profile: string; started: string; ended?: string;
  status: string; reason?: string; errors: string[]; artifacts: FileRef[];
  action?: "resume" | "replace" | "collect";
};
type Card = {
  traces: Record<string, Record<string, number>>; publications: Publication[];
  export?: { backlog: number; quarantined?: number; lastSuccess?: string; lastErrors?: Record<string, number> };
  run: string; root: string; rows: Row[]; current: boolean;
  continuedBy?: string;
};
const actions = {
  resume: "Sandbox retained · verify previous work before resuming",
  replace: "Sandbox unavailable · verify saved results before replacing this worker",
  collect: "Collect the child report before continuing",
};

function artifactContent(data: { encoding?: string; content: string }) {
  return data.encoding === "base64"
    ? Uint8Array.from(atob(data.content), c => c.codePointAt(0) ?? 0) : data.content;
}

function traceSummary(expected: Record<string, number> | undefined, traces: string[], coverage: string) {
  if (expected) return "Trace completeness · " + coverage;
  return traces.length ? "AX has records for this run. Matching Phoenix trace unavailable." : coverage;
}

export default function WorkflowCard({ sessionId, refreshNonce, models, trace, sample }: {
  sessionId: string; refreshNonce: number; models?: Record<string, string[]>; trace?: string | null; sample?: TraceSample;
}) {
  const { cogniInstance } = useCogniInstance();
  const [card, setCard] = useState<Card | null>(null);
  const [notice, setNotice] = useState("");
  const path = "/v1/popot/sessions/" + encodeURIComponent(sessionId) + "/workflow";

  useEffect(() => {
    if (!cogniInstance) return;
    const controller = new AbortController();
    const signal = controller.signal;
    let timer: ReturnType<typeof setTimeout>;
    async function read() {
      try {
        const response = await cogniInstance!.fetch(path, { signal });
        if (response.status === 404) {
          if (!signal.aborted) setCard(null);
          return;
        }
        if (!response.ok) throw new Error("Workflow unavailable");
        const data: Card = await response.json();
        if (signal.aborted) return;
        setCard(data);
        if (["running", "waiting_for_network"].includes(data.rows[0]?.status)) {
          timer = setTimeout(read, 5000);
        }
      } catch {
        if (!signal.aborted) {
          setCard(null);
          setNotice("AX workflow unavailable.");
        }
      }
    }
    void read();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [cogniInstance, path, refreshNonce]);

  async function download(id: string, file: FileRef) {
    if (!cogniInstance) return;
    try {
      const response = await cogniInstance.fetch(path + "/artifacts/" + id + "/" + file.sha256);
      if (!response.ok) throw new Error("Artifact unavailable");
      const data = await response.json();
      const bytes = artifactContent(data);
      const link = document.createElement("a");
      link.download = file.name;
      link.href = URL.createObjectURL(new Blob([bytes], { type: "application/octet-stream" }));
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    } catch {
      setNotice("Artifact unavailable.");
    }
  }

  if (!card) return notice ? <output>{notice}</output> : null;
  const root = card.rows[0];
  const traces = Object.keys(card.traces ?? {});
  const expected = trace ? card.traces?.[trace] : undefined;
  const coverage = traceCoverage(expected, sample, card.rows.map(row => row.id));
  const mismatch = coverage.includes("missing") || coverage.includes("extra");
  const pendingApproval = card.publications?.some(p => p.state === "pending_approval");
  const params = new URLSearchParams({ "var-root_session_id": card.root,
    from: String(Date.parse(root.started) - 60000), to: root.ended ? String(Date.parse(root.ended) + 60000) : "now" });
  const files = card.rows.flatMap(row => row.artifacts.map(file => ({ id: row.id, file })));
  return <section aria-label="AX workflow" style={{ overflowWrap: "anywhere", marginBlock: 12 }}>
    <strong>{card.current ? "Workflow" : "Previous workflow"} · {card.rows.length} agents</strong>
    <div><code>{card.root}</code></div>
    <div style={{ marginBlock: 8 }} aria-label="Trace health">
      <div>{traceSummary(expected, traces, coverage)}</div>
      {mismatch && <output style={{ fontWeight: "bold" }}>AX and Phoenix counts differ. Check the export queue.</output>}
      {card.export && <div>Export backlog · {card.export.backlog} queue records across AX<br />
        {!!card.export.quarantined && <div>Quarantined · {card.export.quarantined} invalid records · retries stopped</div>}
        Last successful export · {card.export.lastSuccess ? new Date(card.export.lastSuccess).toLocaleString()
          : "None since API start"}
        {Object.entries(card.export.lastErrors ?? {}).map(([cause, count]) =>
          <div key={cause}>Last export pass · {cause} × {count}</div>)}
      </div>}
    </div>
    {!!card.publications?.length && <details open={pendingApproval}>
      <summary>Publication journal ({card.publications.length})</summary>
      {card.publications.map(item => <div key={item.id} className="my-2">
        <strong>{item.action} · {item.state}</strong>
        <div>{item.repo} · {item.target}</div>
        <code>{item.sha}</code>
        {item.digest && <div>Change digest · <code>{item.digest}</code></div>}
        {item.state === "unknown" && <div>Verify remote state before retrying.</div>}
      </div>)}
    </details>}
    {card.rows.map(row => <div key={row.id} style={{ borderLeft: "2px solid currentColor", paddingLeft: 10, marginBlock: 12 }}>
      <div><strong>{row.role} · {row.status}</strong>{row.reason && <> · <strong>{loopLabel(row.reason, row.errors) ?? row.reason}</strong></>}</div>
      <div><code>{row.id}</code> · {models?.[row.id]?.join(", ") || row.profile + " (profile)"}</div>
      <div>{new Date(row.started).toLocaleString()}{row.ended && <> – {new Date(row.ended).toLocaleTimeString()}
        {" · "}{Math.max(0, Math.round((Date.parse(row.ended) - Date.parse(row.started)) / 1000))} s</>}</div>
      {row.action && <div>{actions[row.action]}</div>}
      {row.errors.length > 0 && <details><summary>Errors ({row.errors.length})</summary>
        {row.errors.map(error => <div key={error}>{error}</div>)}</details>}
    </div>)}
    <details><summary>Artifacts ({files.length})</summary>
      {files.map(({ id, file }) => <div key={id + file.name}>
        <button type="button" className="underline" onClick={() => download(id, file)}>{file.name} · {id}</button>
      </div>)}
    </details>
    <div className="flex flex-wrap gap-3 my-2">
      <a className="underline" target="_blank" rel="noreferrer"
        href={"http://127.0.0.1:3002/d/popot-resources/popot-e28094-cluster-and-sandbox-resources?" + params}>Grafana</a>
    </div>
    {card.continuedBy && <div>Continued in run {card.continuedBy}</div>}
    <output>{notice}</output>
  </section>;
}
