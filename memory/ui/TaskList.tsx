"use client";

import { useState, type ReactNode } from "react";
import type { TaskSummary } from "./sessionDiagnostics";
import styles from "./sessions.module.css";

type Props = {
  summary: TaskSummary | null;
  selected: string | null;
  select: (id:string) => void;
  children: ReactNode;
};

function stamp(at:number) {
  return new Date(at * 1000).toLocaleString(undefined, {month:"short", day:"numeric", hour:"2-digit", minute:"2-digit"});
}

export default function TaskList({summary, selected, select, children}:Props) {
  const [recent, setRecent] = useState(false);
  if (!summary?.tasks?.length) return children;
  return <section className={styles.taskPanel} aria-label="Session history">
    <div className={styles.tabs}>
      <button aria-pressed={!recent} onClick={() => setRecent(false)}>Tasks ({summary.tasks.length})</button>
      <button aria-pressed={recent} onClick={() => setRecent(true)}>Recent turns</button>
    </div>
    {recent ? children : <div className={styles.groups}>
      {summary.unlinked > 0 && <p>{summary.unlinked} turns could not be linked to an AX task.</p>}
      {summary.tasks.map(task => {
        const latest = task.turns[0];
        const active = task.turns.some(t => t.id === selected);
        return <details key={task.id} open={active}>
          <summary>
            <strong>Task {task.id.slice(0,8)}</strong>
            <span className={styles.verdict} data-state={task.status}>{task.status}</span>
            <div>{stamp(latest.at)} · {task.turns.length} {task.turns.length === 1 ? "turn" : "turns"}</div>
          </summary>
          {task.turns.map(t => {
            const turn = summary.turns[t.id];
            return <button key={t.id} title={t.id} aria-current={selected === t.id} onClick={() => select(t.id)}>
              <span>{t.role || t.id.slice(6,14)}</span>
              <span>{turn?.status ?? "No turn data"}</span>
              <span className={styles.meta}>{stamp(t.at)}{turn?.issues?.length ? " · " + turn.issues.join(" · ") : ""}</span>
            </button>;
          })}
        </details>;
      })}
    </div>}
  </section>;
}
