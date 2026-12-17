export type ChangeDirection = "up" | "down" | "flat";

export type ChangeSegment = {
  text: string;
  direction?: ChangeDirection;
  hasArrow?: boolean;
};

const CHANGE_LABEL_RE = /(?:同比|环比|涨跌|变动|增幅|降幅|变化|差异|增减|增长率|较上期|较前|较昨[日天]|较上[周月年]|较去年|yoy|mom|qoq|wow)/i;
const DATE_ONLY_RE = /^\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?$/;
const CODE_ONLY_RE = /^[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+$/;
const PLACEHOLDER_RE = /^(?:—|–|-|--|N\/A|null|暂无|无|不可算|缺测|\/)$/i;

const SIGNED_NUMBER_IN_CHANGE_COL_RE = /^(?:(?:同比|环比|较上期|较前\d*[天日周月年]|较昨[日天]|较上[周月年]|较去年(?:同期)?|YoY|MoM|QoQ)\s*)?(?:(增长|上升|上涨|提升|增加|下降|下滑|减少|下跌|持平)\s*)?(?:([↑↓])\s*)?([+＋−－-])?\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*(%|％|个百分点|百分点|pp|pct|万?元|件|台|单|人|次)?$/i;

const INLINE_CHANGE_TOKEN_RE = /(?:(?:同比|环比|较上期|较前\d*[天日周月年]|较昨[日天]|较上[周月年]|较去年(?:同期)?|YoY|MoM|QoQ)\s*(?:(?:增长|上升|上涨|提升|增加|下降|下滑|减少|下跌|持平)\s*)?(?:[↑↓]\s*)?(?:[+＋−－-]\s*)?\d+(?:,\d{3})*(?:\.\d+)?\s*(?:%|％|个百分点|百分点|pp|pct|万?元|件|台|单|人|次)?)|(?:(?:^|(?<=[\s（(【\[,，;；:：]))(?:[↑↓]\s*)(?:[+＋−－-]\s*)?\d+(?:,\d{3})*(?:\.\d+)?\s*(?:%|％|个百分点|百分点|pp|pct|万?元|件|台|单|人|次)?(?=$|[\s）)】\],，;；。]))|(?:(?:^|(?<=[\s（(【\[,，;；:：]))(?:[+＋−－-])\s*\d+(?:,\d{3})*(?:\.\d+)?\s*(?:%|％|个百分点|百分点|pp|pct)(?=$|[\s）)】\],，;；。]))/gi;

export function isChangeLabel(label: string): boolean {
  return CHANGE_LABEL_RE.test(label.trim());
}

function directionForToken(token: string, requireSignOrWord: boolean): ChangeDirection | undefined {
  if (/持平/.test(token)) return "flat";
  const numMatch = /\d+(?:,\d{3})*(?:\.\d+)?/.exec(token);
  if (!numMatch) return undefined;
  const numericValue = Number(numMatch[0].replaceAll(",", ""));
  if (!Number.isFinite(numericValue)) return undefined;
  const hasDown = /[−－-]|↓|下降|下滑|减少|下跌/.test(token);
  const hasUp = /[+＋]|↑|增长|上升|上涨|提升|增加/.test(token);
  if (numericValue === 0) {
    return hasDown || hasUp || !requireSignOrWord || /(?:同比|环比|较|yoy|mom|qoq)/i.test(token) ? "flat" : undefined;
  }
  if (hasDown) return "down";
  if (hasUp) return "up";
  return undefined;
}

/**
 * Split a Markdown table cell text into plain and YoY/MoM highlighted segments.
 * Returns null if no YoY/MoM change token is detected (leaving dates, SKUs,
 * ranges, and unsigned metrics like "47.60%" untouched).
 */
export function highlightTableChangeText(
  raw: string,
  options: { inChangeContext?: boolean } = {},
): ChangeSegment[] | null {
  const trimmed = raw.trim();
  if (!trimmed || PLACEHOLDER_RE.test(trimmed) || DATE_ONLY_RE.test(trimmed) || CODE_ONLY_RE.test(trimmed)) {
    return null;
  }

  if (options.inChangeContext) {
    if (/^(?:持平|0(?:\.0+)?\s*(?:%|％|个百分点|百分点|pp|pct)?)$/.test(trimmed)) {
      return [{ text: raw, direction: "flat", hasArrow: true }];
    }
    const whole = SIGNED_NUMBER_IN_CHANGE_COL_RE.exec(trimmed);
    if (whole) {
      const direction = directionForToken(trimmed, false);
      if (direction) {
        return [{ text: raw, direction, hasArrow: /[↑↓]/.test(trimmed) }];
      }
    }
  }

  const segments: ChangeSegment[] = [];
  let cursor = 0;
  let matchedAny = false;
  INLINE_CHANGE_TOKEN_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = INLINE_CHANGE_TOKEN_RE.exec(raw)) !== null) {
    const token = match[0];
    const start = match.index;
    const end = start + token.length;
    const direction = directionForToken(token, true);
    if (!direction) continue;
    if (start > cursor) {
      segments.push({ text: raw.slice(cursor, start) });
    }
    segments.push({ text: token, direction, hasArrow: /[↑↓]/.test(token) });
    cursor = end;
    matchedAny = true;
  }
  if (!matchedAny) return null;
  if (cursor < raw.length) {
    segments.push({ text: raw.slice(cursor) });
  }
  return segments;
}
