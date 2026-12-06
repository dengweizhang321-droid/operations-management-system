export function n8nEvidenceTime(value: unknown) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$/.test(value)) throw new Error("n8n 时间证据不明确。");
  const utc = value.replace(" ", "T") + "Z", parsed = Date.parse(utc);
  if (!Number.isFinite(parsed) || new Date(parsed).toISOString() !== utc) throw new Error("n8n 时间证据不明确。");
  return utc;
}
