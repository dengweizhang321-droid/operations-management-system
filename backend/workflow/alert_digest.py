"""Bounded, grouped DingTalk/inbox alert digest formatting.

Ported from colleague ops/alert_digest.py with hard character and UTF-8 byte
ceilings (<= 3500 chars, <= 10240 bytes, default 20 items per group).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

DEFAULT_PER_GROUP_LIMIT = 20
DEFAULT_MAX_CHARS = 3500
DEFAULT_MAX_BYTES = 10 * 1024
DEFAULT_MAX_LINE_CHARS = 140


def truncate_text(text: object, max_chars: int) -> str:
    """Normalize whitespace and truncate to max_chars with ellipsis."""
    normalized = " ".join(str(text or "").split())
    if not max_chars or len(normalized) <= max_chars:
        return normalized
    return normalized[: max_chars - 1].rstrip() + "…" if max_chars > 1 else "…"


def _fits(text: str, max_chars: int, max_bytes: int) -> bool:
    return len(text) <= max_chars and len(text.encode("utf-8")) <= max_bytes


def _assemble(
    header: str,
    sections: Sequence[tuple[str, Sequence[tuple[str, int, list[str]]]]],
    counts: list[int],
    overflow_hint: str,
) -> str:
    lines = [header]
    group_idx = 0
    total_omitted = 0
    for sec_title, groups in sections:
        if sec_title:
            lines.extend(["", sec_title])
        for grp_title, total, capped_lines in groups:
            shown = counts[group_idx]
            group_idx += 1
            lines.extend(["", f"**{grp_title}**（{total} 条）"])
            lines.extend(capped_lines[:shown])
            omitted = total - shown
            if omitted > 0:
                total_omitted += omitted
                if shown > 0:
                    lines.append("")
                lines.append(f"…另有 {omitted} 条")
    if total_omitted > 0 and overflow_hint:
        lines.extend(["", overflow_hint.format(omitted=total_omitted)])
    return "\n".join(lines)


def _hard_trim(text: str, max_chars: int, max_bytes: int, tail: str = "") -> str:
    if max_chars <= 0 or max_bytes <= 0:
        return ""
    suffix = f"\n\n{tail}" if tail else "…"
    if not _fits(suffix, max_chars, max_bytes):
        suffix = "…"
        if not _fits(suffix, max_chars, max_bytes):
            return ""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _fits(text[:mid] + suffix, max_chars, max_bytes):
            lo = mid
        else:
            hi = mid - 1
    cut = text[:lo]
    nl = cut.rfind("\n")
    if nl > lo // 2:
        cut = cut[:nl]
    trimmed = cut.rstrip() + suffix
    if _fits(trimmed, max_chars, max_bytes):
        return trimmed
    return suffix


def render_grouped_digest(
    header: str,
    sections: Sequence[tuple[str, Sequence[tuple[str, Iterable[object]]]]],
    *,
    per_group_limit: int = DEFAULT_PER_GROUP_LIMIT,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_line_chars: int = DEFAULT_MAX_LINE_CHARS,
    overflow_hint: str = "",
) -> str:
    """Render grouped alert sections strictly within char/byte/group limits."""
    prepared: list[tuple[str, list[tuple[str, int, list[str]]]]] = []
    flat_caps: list[int] = []
    total_items = 0
    limit = max(0, int(per_group_limit))
    for sec_title, groups in sections:
        p_groups: list[tuple[str, int, list[str]]] = []
        for grp_title, items in groups:
            item_list = list(items)
            total = len(item_list)
            total_items += total
            capped = [truncate_text(item, max_line_chars) for item in item_list[:limit]]
            p_groups.append((grp_title, total, capped))
            flat_caps.append(len(capped))
        prepared.append((sec_title, p_groups))

    counts = [0] * len(flat_caps)
    best = _assemble(header, prepared, counts, overflow_hint)
    if not _fits(best, max_chars, max_bytes):
        tail = overflow_hint.format(omitted=total_items) if overflow_hint else ""
        return _hard_trim(best, max_chars, max_bytes, tail=tail)

    progressed = True
    while progressed:
        progressed = False
        for idx, cap in enumerate(flat_caps):
            if counts[idx] >= cap:
                continue
            counts[idx] += 1
            cand = _assemble(header, prepared, counts, overflow_hint)
            if _fits(cand, max_chars, max_bytes):
                best = cand
                progressed = True
            else:
                counts[idx] -= 1
    return best
