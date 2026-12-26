/** A confirmation summary. Each line hangs its wrapped part, so long text cannot pose as a line of its own. */
export function AiDraftSummary({ text }: { text: string }) {
  return (
    <div style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere", maxHeight: "40dvh", overflowY: "auto" }}>
      {text.split("\n").map((line, index) => (
        <div key={index} style={{ paddingLeft: "2em", textIndent: "-2em" }}>{line || "\u00a0"}</div>
      ))}
    </div>
  );
}
