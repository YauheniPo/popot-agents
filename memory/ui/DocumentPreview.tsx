"use client";

import { useEffect, useState } from "react";
import { useCogniInstance } from "@/modules/tenant/TenantProvider";
import ModalShell from "@/ui/elements/ModalShell";
import readTextPrefix from "@/utils/readTextPrefix";

const previewBytes = 1024 * 1024;

function previewNotice(value: string, limited: boolean) {
  if (!value) return "This file is empty.";
  return limited ? "Preview limited to the first 1 MiB." : "";
}
type Props = { datasetId: string; documentId: string; name: string };

function Preview({ datasetId, documentId, name, onClose }: Props & { onClose: () => void }) {
  const { cogniInstance } = useCogniInstance();
  const [text, setText] = useState("");
  const [notice, setNotice] = useState("Loading file…");

  useEffect(() => {
    if (!cogniInstance) return;
    const controller = new AbortController();
    const { signal } = controller;
    async function read() {
      try {
        const path = "/v1/datasets/" + encodeURIComponent(datasetId)
          + "/data/" + encodeURIComponent(documentId) + "/raw";
        const response = await cogniInstance!.fetch(path, { signal, cache: "no-store" });
        if (signal.aborted) return;
        if (!response.ok) throw new Error("Preview unavailable");
        const type = response.headers.get("content-type")?.split(";")[0].trim().toLowerCase() ?? "";
        if (!type.startsWith("text/") && !["application/json", "application/xml", "application/yaml"].includes(type)) {
          setNotice("Text preview is not available for this file type.");
          controller.abort();
          return;
        }
        const value = await readTextPrefix(response, previewBytes);
        if (signal.aborted) return;
        const length = response.headers.get("content-length");
        const limited = length ? Number(length) > previewBytes : new TextEncoder().encode(value).length >= previewBytes;
        setText(value);
        setNotice(previewNotice(value, limited));
      } catch {
        if (!signal.aborted) setNotice("Could not load this file. Close the preview and try again.");
      }
    }
    void read();
    return () => controller.abort();
  }, [cogniInstance, datasetId, documentId]);

  return <ModalShell onClose={onClose} label="File preview" width={760}>
    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 16 }}>
      <strong style={{ color: "#d3baff", fontSize: 14 }}>File preview</strong>
      <button type="button" onClick={onClose} style={{ cursor: "pointer", borderRadius: 6,
        background: "#36323e", color: "#faf9ff", padding: "6px 14px", fontSize: 13 }}>Close</button>
    </div>
    <h2 style={{ color: "#faf9ff", overflowWrap: "anywhere", fontSize: 16, margin: 0 }}>{name}</h2>
    {notice && <output style={{ color: "#dedce6", fontSize: 14 }}>{notice}</output>}
    {text && <pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere", maxHeight: "55vh",
      overflow: "auto", padding: 18, margin: 0, background: "#24222d", color: "#f3f1fa", borderRadius: 8,
      fontFamily: "inherit", fontSize: 15, lineHeight: 1.65, userSelect: "text" }}>{text}</pre>}
  </ModalShell>;
}

export default function DocumentPreview(props: Props) {
  const [opened, setOpened] = useState(false);
  return <>
    <button type="button" aria-haspopup="dialog" title={"Preview " + props.name} onClick={() => setOpened(true)}
      className="hover:underline focus-visible:underline"
      style={{ flex: 1, minWidth: 0, textAlign: "left", cursor: "pointer", background: "none", border: 0,
        padding: "5px 0", color: "#d3baff", fontSize: 13, overflow: "hidden", textOverflow: "ellipsis",
        whiteSpace: "nowrap", textUnderlineOffset: 3 }}>{props.name}</button>
    {opened && <Preview {...props} onClose={() => setOpened(false)} />}
  </>;
}
