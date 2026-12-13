"use client";

import { useEffect, useState } from "react";
import { useCogniInstance } from "@/modules/tenant/TenantProvider";
import { feedbackLabel, loopLabel, memoryActivity, type MemorySnapshot, type sessionDiagnostics } from "./sessionDiagnostics";

const decisions = { selected:"Selected", duplicate:"Duplicate", record_limit:"Record too large",
  context_limit:"Context budget exceeded" };

function Inspector({ info }: { info: NonNullable<MemorySnapshot["inspection"]> }) {
  return <details>
    <summary>Memory Inspector · automatic recall</summary>
    <div style={{padding:10, background:"#9285dc12", borderRadius:8}}>
      {info.mode && <div><strong>Search mode</strong> · {info.mode}
        {info.fallback && <span> · Fallback · {info.fallback.replaceAll("_", " ")}</span>}</div>}
      <strong>Search query</strong>{info.elapsed_ms != null && ` · ${info.elapsed_ms} ms`}
      <div style={{whiteSpace:"pre-wrap"}}>{info.query}</div>
      <div style={{marginBlock:8}}><strong>Cognee results</strong> · {info.context_chars} context characters</div>
      {info.results.map(r => <details key={r.rank} style={{paddingBlock:4}}>
        <summary>#{r.rank} · {decisions[r.decision]} · {r.chars} chars{r.retrieval && ` · ${r.retrieval}`}
          {r.score != null && ` · score ${r.score.toFixed(4)}`}{!!r.warnings?.length && " · Check source"}</summary>
        {r.warnings?.map(w => <div key={w} style={{color:"#ffce85"}}>{w}</div>)}
        <div style={{whiteSpace:"pre-wrap"}}>{r.text || "Text preview unavailable"}{r.text && r.chars > 4000 && "…"}</div>
        {r.source && <div>Source · {r.source}</div>}
        {r.recorded_at && <div>Recorded · {r.recorded_at}</div>}
        <code>{r.id}</code>
      </details>)}
      <div style={{marginBlock:8}}><strong>Model requests</strong> · {info.attempts}</div>
      {info.attempts > info.requests.length && <div>Showing the first and latest attempts.</div>}
      {info.requests.map(r => <details key={r.id} style={{paddingBlock:4}}>
        <summary>{r.included ? "With selected context" : "Without selected context"} · {r.elapsed_ms} ms · {
          r.error || r.tools.join(", ") || "Response"}</summary>
        <div>Phoenix · popot.request_id</div><code>{r.id}</code>
        {r.response && <div style={{whiteSpace:"pre-wrap"}}>Response preview · {r.response}{r.response.length >= 500 && "…"}</div>}
      </details>)}
      <p>Request inclusion does not prove use. Open the Phoenix trace below for full exchanges and additional MCP searches.</p>
    </div>
  </details>;
}

export default function MemoryActivity({ sessionId, history, refreshNonce }: {
  sessionId: string; history: ReturnType<typeof sessionDiagnostics>; refreshNonce: number;
}) {
  const { cogniInstance } = useCogniInstance();
  const [snapshot, setSnapshot] = useState<MemorySnapshot | null>(null);
  const [offline, setOffline] = useState(false);
  useEffect(() => {
    if (!cogniInstance) return;
    const controller = new AbortController();
    const signal = controller.signal;
    let timer: ReturnType<typeof setTimeout>;
    const started = Date.now();
    let finishedAt = 0;
    async function update() {
      try {
        const response = await cogniInstance!.fetch("/v1/popot/sessions/" + encodeURIComponent(sessionId) + "/memory", {signal});
        if (!response.ok) throw new Error();
        const data: MemorySnapshot = await response.json();
        if (signal.aborted) return;
        setSnapshot(data);
        setOffline(false);
        if (!data.active && !finishedAt) finishedAt = Date.now();
        const waiting = (!data.indexed && data.write === "accepted") || data.feedback?.state === "running";
        if (data.active || (waiting && Date.now() - finishedAt < 120000))
          timer = setTimeout(update, data.active ? 2000 : 5000);
      } catch {
        if (!signal.aborted) {
          setOffline(true);
          if (Date.now() - started < 60000) timer = setTimeout(update, 5000);
        }
      }
    }
    void update();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [cogniInstance, refreshNonce, sessionId]);

  const { read, write } = memoryActivity(snapshot, history);
  const loop = loopLabel(history?.reason, history?.taskErrors);
  const notes = snapshot?.notes ?? [];
  const destination = snapshot?.project ?? history?.project ?? snapshot?.datasetId;
  return <section aria-label="Project memory" style={{borderBlock: "1px solid #8885", paddingBlock: 12, overflowWrap:"anywhere"}}>
    {loop && <div><strong>{loop}</strong></div>}
    <strong>Project memory</strong>
    {destination && <div>Cognee · <code>{destination}</code></div>}
    <div aria-live="polite" style={{marginBlock:8}}>
      <div>Memory read · <strong>{read}</strong></div>
      <div>Memory write · <strong>{write}</strong></div>
      <div>Automatic feedback · <strong>{snapshot?.active ? "Waiting for turn end" : feedbackLabel(snapshot?.feedback)}</strong></div>
      {offline && <div>Live status unavailable · showing last recorded result</div>}
    </div>
    {snapshot?.inspection && <Inspector info={snapshot.inspection} />}
    {!notes.length && history?.memoryWrite.includes("accepted") && <div>Note details unavailable for this turn.</div>}
    {!!notes.length && <details>
      <summary style={{cursor:"pointer"}}>{snapshot?.document ? "Stored notes" : "Notes submitted for storage"} ({notes.length})</summary>
      {notes.map((note, i) => <div key={i} style={{marginTop:8, whiteSpace:"pre-wrap"}}>
        <strong>{i + 1}. {note.kind}</strong><br />{note.text}
      </div>)}
      {snapshot?.document && <div>Document · <code>{snapshot.document}</code></div>}
    </details>}
    {!!history?.errors.length && <div>Memory errors · {history.errors.join(", ")}</div>}
  </section>;
}
