type TextEvent = { type: string; operationId: string; data: Record<string, unknown> };
export type PiLiveTextOptions = { clearOnUnboundAnswer?: boolean };

/**
 * Events are already ordered and deduplicated by the session event cursor.
 * `clearOnUnboundAnswer` (Codex sessions): when an `assistant_message` arrives
 * without a `messageId` that matches the current preview's messageId, the
 * preview is cleared anyway, instead of being left to display alongside the
 * final answer. Omitting the option keeps the original Pi behavior: an
 * unbound answer never clears a live, still-unmatched preview.
 */
export function piLiveText(events: TextEvent[], operationId?: string, options?: PiLiveTextOptions): string {
  if (!operationId) return "";
  let preview = "", runner = "", messageId: string | undefined;
  for (const event of events) {
    if (event.operationId !== operationId) continue;
    const data = event.data;
    if (event.type === "provider_text_delta" && typeof data.messageId === "string" && typeof data.text === "string") {
      if (messageId !== data.messageId) {
        messageId = data.messageId;
        preview = "";
      }
      if (preview.length === data.offset) preview += data.text;
    } else if (event.type === "text_delta" && typeof data.text === "string") {
      runner += data.text;
    } else if (event.type === "assistant_message") {
      runner = "";
      if (data.messageId === messageId) {
        messageId = undefined;
        preview = "";
      } else if (options?.clearOnUnboundAnswer && messageId !== undefined) {
        messageId = undefined;
        preview = "";
      }
    }
  }
  return messageId ? preview : runner;
}
