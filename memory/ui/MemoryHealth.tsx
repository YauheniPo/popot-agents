"use client";

import { useEffect, useState } from "react";
import { useCogniInstance } from "@/modules/tenant/TenantProvider";
import { healthTotals } from "./sessionDiagnostics";
import styles from "./sessions.module.css";

type Change = { revision:number; status:string; reason:string; action:string; at:number; replacement:string };
type Item = Change & { id:string; text:string; history:Change[];
  cleanup?:{state:string; reason:string; deadline:number|null} };
type Report = { checked:number; scheduled:number; projects:{
  project:string; dataset:string; notes:number; nodes:number|null; counts:Record<string,number>; items:Item[];
  review:{at:number; status:string} | null;
}[] };
const date = (seconds:number) => new Date(seconds * 1000).toLocaleString();
const endpoint = "/v1/popot/memory-health";

function inventory(projects: Report["projects"]) {
  const count = (field: "notes" | "nodes") => {
    let total = 0;
    for (const project of projects) {
      const value = project[field];
      if (typeof value !== "number") return "—";
      total += value;
    }
    return total.toLocaleString();
  };
  return `${count("notes")} AX notes · ${count("nodes")} indexed nodes`;
}

export default function MemoryHealth() {
  const { cogniInstance } = useCogniInstance();
  const [data, setData] = useState<Report | null>(null);
  const [nonce, refresh] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!cogniInstance) return;
    const controller = new AbortController();
    const {signal} = controller;
    async function read() {
      try {
        const response = await cogniInstance!.fetch(endpoint, {signal});
        if (!response.ok) throw new Error("Memory health unavailable");
        const report:Report = await response.json();
        if (!signal.aborted) {
          setData(report);
          setError("");
        }
      } catch {
        if (!signal.aborted) setError("Could not check memory. Refresh to retry.");
      } finally {
        if (!signal.aborted) setBusy(false);
      }
    }
    void read();
    const timer = setInterval(() => {
      if (document.visibilityState === "visible") void read();
    }, 300000);
    return () => { controller.abort(); clearInterval(timer); };
  }, [cogniInstance, nonce]);

  async function decide(dataset:string, item:Item, action:string) {
    if (!cogniInstance || busy) return;
    setBusy(true);
    try {
      const response = await cogniInstance.fetch(endpoint, {method:"POST",
        headers:{"Content-Type":"application/json"},
        body:JSON.stringify({dataset, document:item.id, revision:item.revision, action})});
      if (!response.ok) throw new Error("Decision unavailable");
      refresh(n => n+1);
    } catch {
      setError("Decision unconfirmed. Refresh before trying again.");
      setBusy(false);
    }
  }

  const totals = healthTotals(data?.projects ?? []);
  const approvals = data?.projects.flatMap(p => p.items).filter(i =>
    i.cleanup?.state === "waiting" && (i.cleanup.deadline ?? 0) > data.checked).length ?? 0;
  const cleanupPanel = (p:Report["projects"][number], item:Item, checked:number) => {
    const cleanup = item.cleanup;
    if (cleanup?.state === "waiting" && cleanup.deadline) {
      if (cleanup.deadline > checked) {
        return <div>
          <div>Decide by {date(cleanup.deadline)}. Deletion removes the document from Cognee after backup.</div>
          <button disabled={busy} onClick={() => decide(p.dataset,item,"keep")}>Keep in memory</button>
          <button disabled={busy} onClick={() => decide(p.dataset,item,"approve_delete")}>Approve deletion</button>
        </div>;
      }
      return <div>Deadline passed. Awaiting a final model decision.</div>;
    }
    if (cleanup?.state === "approved") {
      return <div>Deletion approved. Waiting for backup and cleanup.</div>;
    }
    return <div style={{display:"flex", gap:14, flexWrap:"wrap"}}>
      {["disputed","stale"].includes(item.status) &&
        <button disabled={busy} onClick={() => decide(p.dataset,item,"verify")}>Approve original</button>}
      {["verified","corrected"].includes(item.status) &&
        <button disabled={busy} onClick={() => decide(p.dataset,item,"hold")}>Hold for review</button>}
      {item.status !== "archived" &&
        <button disabled={busy} onClick={() => decide(p.dataset,item,"archive")}>Archive</button>}
      {item.action !== "scan" &&
        <button disabled={busy} onClick={() => decide(p.dataset,item,"undo")}>Undo decision</button>}
    </div>;
  };


  return <section className={styles.diagnostics} style={{padding:"10px 32px", flexShrink:0,
    maxHeight:"42vh", overflowY:"auto", background:"#201d2b", borderBottom:"1px solid #494356"}}>
    {error && <div role="alert">{error} <button disabled={busy} onClick={() => refresh(n => n+1)}>Refresh</button></div>}
    {!data && !error && "Checking memory…"}
    {data && <details>
      <summary><strong>Memory Health</strong> · {totals.total} documents · {inventory(data.projects)} · <strong style={{
        color:approvals ? "#ffd491" : "#91e5c1"}}>{approvals} awaiting your decision</strong> · {totals.pending} held
        {" · "}{totals.corrected} corrected
        {" · "}{totals.archived} archived · {date(data.checked)}</summary>
      <div style={{marginBlock:8}}>
        <div>One document can hold several AX notes. Indexed nodes include code, entities and summaries.</div>
        <div>Counts use the latest graph snapshot. The graph view can show a subset.</div>
        AX skips disputed, stale and archived records. Corrections apply to search results.
        <div>After seven days without a reply, the model decides whether to delete, restore or update the record.</div>
        <div>Scheduled check · {data.scheduled ? date(data.scheduled) : "Pending"} ·{" "}
          <button disabled={busy} onClick={() => {setBusy(true); refresh(n => n+1);}}>Recheck sources</button>
          {" · "}<a href="http://127.0.0.1:3002/d/popot-memory/agent-memory-quality" target="_blank" rel="noreferrer">Grafana ↗</a>
        </div>
      </div>
      {data.projects.map(p => <div key={p.dataset} style={{paddingBlock:8, borderTop:"1px solid #494356"}}>
        <strong>{p.project}</strong> · {healthTotals([p]).total} documents · {inventory([p])}
        <div>{Object.entries(p.counts).map(([k,n]) => (typeof n === "number" ? String(n) : "")+" "+k).join(" · ")}</div>
        {p.review && <div>Graph review · {p.review.status} · {date(p.review.at)}</div>}
        {p.items.map(item => <details key={item.id} style={{paddingBlock:4}}>
          <summary>{item.cleanup && <strong>{item.cleanup.state} · </strong>}{item.status} · {item.reason} · {item.text.slice(0,80)}</summary>
          <div style={{whiteSpace:"pre-wrap"}}>{item.text}</div>
          {item.replacement && <strong>Sent to AX · {item.replacement}</strong>}
          {item.cleanup?.reason && <div>Review · {item.cleanup.reason}</div>}
          {cleanupPanel(p, item, data.checked)}
          <details><summary>History · {item.id}</summary>
            {item.history.map(h => <div key={h.revision}>{date(h.at)} · {h.action} · {h.status} · {h.reason} {h.replacement}</div>)}
          </details>
        </details>)}
      </div>)}
    </details>}
  </section>;
}
