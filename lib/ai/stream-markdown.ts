// Presentation only: leave the received/source message untouched.
export function visibleAiMarkdown(source: string, partial: boolean): string {
  if (!partial) return source;
  const lines = source.split("\n");
  const last = lines[lines.length - 1] ?? "";
  if (/^\s*\|/.test(last) || /^\s*(?:#{1,6}|\*{1,2}|~{1,3}|[-+]|\d+[.)]|>)\s*$/.test(last)) lines.pop();
  let tableStart = -1;
  lines.forEach((line, i) => { if (/^\s*\|/.test(line) && (i === 0 || !/^\s*\|/.test(lines[i - 1]!))) tableStart = i; });
  if (tableStart >= 0 && lines.slice(tableStart).every(line => /^\s*\|/.test(line) || !line.trim()) && !/^\s*\|?\s*:?-{3,}/.test(lines[tableStart + 1] ?? "")) lines.splice(tableStart);

  // Track fenced code blocks accurately so content inside closed fences
  // never flips inline bold/backtick parity, and multi-char fences close cleanly.
  let openFence: { char: string; length: number } | null = null;
  let lastOutsideStart = 0;
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i] ?? "";
    if (!openFence) {
      const m = /^\s*(`{3,}|~{3,})[^\n]*$/.exec(line);
      if (m) {
        const marker = m[1]!;
        if (marker[0] === "`" && line.slice(line.indexOf(marker) + marker.length).includes("`")) continue;
        openFence = { char: marker[0]!, length: marker.length };
      }
    } else {
      const trimmed = line.trim();
      if (trimmed.length >= openFence.length && trimmed === openFence.char.repeat(trimmed.length)) {
        openFence = null;
        lastOutsideStart = i + 1;
      }
    }
  }
  const visible = lines.join("\n");
  if (openFence) return visible + "\n" + openFence.char.repeat(openFence.length);
  const tail = lines.slice(lastOutsideStart).join("\n");
  let suffix = "";
  if ((tail.match(/`/g) ?? []).length % 2) {
    suffix += "`";
  } else if ((tail.replace(/`[^`]*`/g, "").match(/\*\*/g) ?? []).length % 2) {
    suffix += "**";
  }
  return suffix ? visible + suffix : visible;
}
