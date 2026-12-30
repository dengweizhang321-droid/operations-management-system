"""Versioned, bounded deterministic retrieval from the AI knowledge authority."""

import json
import re
from . import models as m
from .policy import AiError, canonical, choice, integer, record, text

# Safety valve on how many active rows a single rank() call will stream and
# score, not an everyday operating limit. The table has no bulk-seeding path
# in this codebase (knowledge entries are curated, not imported), so realistic
# tables are expected to sit far below this -- 4000 is ~40x the reported
# real-world symptom shape (2009 unrelated rows + 1 older match) with margin.
# Raising CANDIDATE_ROW_CEILING high enough to cover the real table, instead
# of slicing by -updated_at before scoring, is the actual fix: scoring now
# runs over every active, ACL-visible row up to the ceiling, so a correct
# match is never pushed out by rows that merely happen to be newer.
#
# The size is deliberately NOT pushed arbitrarily high: reading row.content
# (up to 16000 chars/row) is I/O-bound, not scoring-bound -- measured, 8000
# rows at 16000 chars each took ~5.2s just to iterate and touch .content,
# before any scoring logic ran (see docs/knowledge-rank-truncate-20261105/
# REPORT.md). 4000 rows at the same worst-case content size measured ~3.2s;
# a higher ceiling trades a lower chance of ever hitting it for a worse
# worst-case latency on this synchronous prompt-assembly path. If this
# ceiling is ever reached in production, `search()` surfaces it explicitly
# via `admissionTruncated` (see there) rather than silently dropping
# candidates the way the old -updated_at[:100] slice did.
CANDIDATE_ROW_CEILING = 4000


def _terms(query):
    normalized = re.sub(r"\s+", " ", query.lower()).strip()
    segments = [
        v for v in re.split(r"[\s,，。；;：:、/|()\[\]{}]+", normalized) if len(v) >= 2
    ]
    return list(
        dict.fromkeys(
            [
                *segments,
                *(
                    v[i : i + 2]
                    for v in segments
                    if len(v) > 4
                    for i in range(len(v) - 1)
                ),
            ]
        )
    )[:20]


def rank(query, principal):
    normalized = re.sub(r"\s+", " ", query.lower()).strip()
    terms = _terms(query)
    results = []
    # Fetch one row past the ceiling so admission truncation can be
    # detected exactly: if the table has precisely CANDIDATE_ROW_CEILING
    # active rows, slicing to [:CANDIDATE_ROW_CEILING] and checking
    # `scanned >= CANDIDATE_ROW_CEILING` after the loop would report a
    # false truncation (every row was in fact scanned, none were dropped).
    # The extra row is never scored -- the loop below stops after exactly
    # CANDIDATE_ROW_CEILING rows -- it only proves whether a next row
    # exists.
    rows = (
        m.AiKnowledgeEntries.objects.filter(status="active")
        .order_by("-updated_at", "id")[: CANDIDATE_ROW_CEILING + 1]
        .iterator(chunk_size=200)
    )
    truncated = False
    for scanned, row in enumerate(rows, start=1):
        if scanned > CANDIDATE_ROW_CEILING:
            truncated = True
            break
        try:
            allowed_roles = json.loads(row.allowed_roles_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(allowed_roles, list) or principal.role not in allowed_roles:
            continue
        if len(row.content) > 16000 or len(row.title) > 240:
            # Skip, don't raise. This guard used to run over at most 100
            # ACL-visible rows, so one oversized row only mattered if it
            # happened to be among the 100 most recently updated. Raising
            # the admission ceiling to CANDIDATE_ROW_CEILING widened that
            # trigger surface by the same factor: there is no write-path
            # enforcement of the 16000/240 bound (tags_json's model field is
            # a bare TextField, no DB CHECK constraint), so an oversized row
            # existing is exactly the scenario this guard exists to handle,
            # not an edge case it can assume away. With a 100-row window a
            # single such row could only ever affect the handful of queries
            # that happened to scan it; at this ceiling, every query -- even
            # one that matches nothing -- would scan it and 503, and this
            # path has no exception handling between here and a user's
            # chat request (chat.py calls context() inline with no
            # try/except). A 503 here is not actionable by any caller
            # (search()/context() callers cannot fix another row's data),
            # so skipping the single bad row and letting every other row
            # still get scored is strictly better than failing every
            # request until an operator manually fixes that one row.
            continue
        try:
            parsed_tags = json.loads(row.tags_json)
        except json.JSONDecodeError:
            parsed_tags = None
        tags = parsed_tags[:12] if isinstance(parsed_tags, list) else []
        title, content = row.title.lower(), row.content.lower()
        tags = [tag.lower() for tag in tags if isinstance(tag, str)]
        score = (
            (120 if title == normalized else 80 if normalized in title else 0)
            + (70 if normalized in tags else 0)
            + (50 if normalized in content else 0)
        )
        for term in terms:
            score += (
                (18 if term in title else 0)
                + (14 if any(term in tag or tag in term for tag in tags) else 0)
                + (5 if term in content else 0)
            )
        if score >= 12:
            results.append((row, score))
    # Tie-break: most-recently-updated first, then id for full determinism.
    # Before this fix, rank() had no explicit tie-break at all -- Python's
    # sort is stable, so same-score rows kept whatever order the database
    # handed back, which was `-updated_at, id` (the admission query's own
    # ordering). That meant ties were, in effect, broken by recency. Scores
    # are low-cardinality by construction (120/80/70/50 plus 18/14/5 per
    # term), so ties are common, not an edge case: a real query ("京东仓储
    # 费率怎么计算") against 8 reasonable entries produced 8 rows with only
    # 1 distinct score. Breaking ties by id instead of recency would be a
    # silent behavior change in which curated entries actually reach a
    # user's prompt, for a curator-maintained table where "most recently
    # maintained" is the more defensible tie-break, not an arbitrary
    # id-ordering artifact.
    ranked = sorted(
        results, key=lambda entry: (-entry[1], -entry[0].updated_at.timestamp(), entry[0].id)
    )
    # Returns (ranked, admission_truncated) as an explicit tuple, not a
    # list subclass carrying admission_truncated as an instance attribute.
    # An earlier version used a `list` subclass for this; a reviewer caught
    # that Python's list slicing (`ranked[:4]`, `ranked[:limit]` -- exactly
    # what both callers below do) always returns a plain `list`, silently
    # dropping both the subclass and the attribute back to the class-level
    # default (False) with no error, no type complaint, and no guaranteed
    # test coverage. Both current callers happened to read the attribute
    # off the full pre-slice object, so they were not actually affected,
    # but the trap was real for any future caller that slices first. An
    # explicit tuple makes the two pieces of information impossible to
    # silently decouple: there is no attribute to forget to re-attach,
    # because there is no object identity for it to silently ride along
    # with (or fail to).
    return ranked, truncated


def search(query, principal, limit=4, *, category="", brand="", product_code="", sku_id="", doc_kind=""):
    # No single-shop restriction here, on one stated premise: entries hold
    # general metric definitions and explanations, not per-shop operating data,
    # so there is nothing another shop's environment must not see. That premise
    # comes from the owner, not from anything this code can check — entries have
    # no shop column. An entry carrying a shop's operating figures invalidates
    # it, and this path would then need a per-entry classification.
    query = text(query, "query", 80)
    if len(query) < 2:
        raise AiError("知识 query 至少 2 个字符")
    limit = integer(limit, "limit", 1, 8)
    from .knowledge_rag_models import AiKnowledgeDocument, DOC_KINDS

    category = text(category, "category", 100, empty=True) if category != "" else ""
    brand = text(brand, "brand", 100, empty=True) if brand != "" else ""
    product_code = text(product_code, "product_code", 120, empty=True) if product_code != "" else ""
    sku_id = text(sku_id, "sku_id", 120, empty=True) if sku_id != "" else ""
    doc_kind_clean = text(doc_kind, "doc_kind", 40, empty=True) if doc_kind != "" else ""
    doc_kind = choice(doc_kind_clean, list(DOC_KINDS), "doc_kind") if doc_kind_clean else ""
    ranked, admission_truncated = rank(query, principal)
    items = []
    for row, score in ranked[:limit]:
        item = record(
            row,
            "id source_type source_ref title version content_digest updated_at",
        )
        # tags_json is built here instead of through record()'s json_fields,
        # because record() does a raw json.loads with no malformed-value
        # guard, and tags_json has no application write path or DB CHECK
        # constraint (see AiKnowledgeEntries.tags_json) -- any valid-JSON
        # value, or even invalid JSON, can be stored there. This mirrors
        # rank()'s own degradation exactly: cap at 12 entries and drop any
        # non-string element, not just guard against a non-list value.
        # Without the [:12] cap and isinstance filter, a row with more than
        # 12 tags, or non-string tag elements (numbers, null, nested
        # objects/arrays), would reach this model-facing output even though
        # rank() never scored those extra/non-string entries as tags.
        try:
            parsed_tags = json.loads(row.tags_json)
        except json.JSONDecodeError:
            parsed_tags = None
        tags = parsed_tags[:12] if isinstance(parsed_tags, list) else []
        item["tags"] = [tag for tag in tags if isinstance(tag, str)]
        start = max(0, row.content.lower().find(query.lower()) - 80)
        item.update(
            excerpt=("…" if start else "")
            + row.content[start : start + 600]
            + ("…" if start + 600 < len(row.content) else ""),
            score=score,
        )
        items.append(item)
    out = {
        "query": query,
        "matchMode": "deterministic_lexical",
        "filtersApplied": {"role": principal.role, "status": "active"},
        "totalMatched": len(ranked),
        "returned": len(items),
        "truncated": len(ranked) > len(items),
        # Distinct from "truncated" above (output limit): this is true only
        # when the database admission scan itself hit CANDIDATE_ROW_CEILING,
        # meaning rows beyond the ceiling were never scored at all and could
        # have included a better match than anything in totalMatched. The
        # old implementation hit this silently on every call (recency window
        # of 100) with no way for a caller to tell; this field makes that
        # condition visible instead of leaving it undetectable.
        "admissionTruncated": admission_truncated,
        "items": items,
    }
    from . import knowledge_rag
    if AiKnowledgeDocument.objects.filter(status="active").exists():
        rag_res = knowledge_rag.hybrid_search(
            query,
            principal,
            limit=limit,
            category=category,
            brand=brand,
            product_code=product_code,
            sku_id=sku_id,
            doc_kind=doc_kind,
        )
        out["productKnowledge"] = rag_res
    return out


def _fit_context_block(row, query, max_encoded_chars):
    """Fit a ranked knowledge entry into the remaining <knowledge> character budget.

    Prefers the full content when it fits; otherwise slices a bounded excerpt
    centered on the matched query term so an oversized #1 hit never wipes out
    its own match or later shorter entries.
    """
    base = dict(id=row.id, source=row.source_ref, title=row.title, content="")
    overhead = len(canonical(base).replace("<", "\\u003c"))
    if overhead >= max_encoded_chars - 24:
        return None
    full = canonical({**base, "content": row.content}).replace("<", "\\u003c")
    if len(full) <= max_encoded_chars:
        return full
    lowered = row.content.lower()
    hit = lowered.find(query.lower())
    if hit < 0:
        for term in _terms(query):
            pos = lowered.find(term)
            if pos >= 0:
                hit = pos
                break
    # Start with a conservative raw character allowance and shrink if JSON
    # escaping (e.g. non-ASCII or quotes) expands the encoded string.
    available = max(60, max_encoded_chars - overhead - 8)
    for _ in range(8):
        start = max(0, hit - min(80, available // 3)) if hit >= 0 else 0
        snippet = (
            ("…" if start else "")
            + row.content[start : start + available]
            + ("…" if start + available < len(row.content) else "")
        )
        encoded = canonical({**base, "content": snippet}).replace("<", "\\u003c")
        if len(encoded) <= max_encoded_chars:
            return encoded
        available = int(available * 0.65)
        if available < 24:
            return None
    return None


def context(query, principal):
    if len((query or "").strip()) < 2:
        return ""
    from . import knowledge_rag
    retrieval_query, _ = knowledge_rag._build_retrieval_query(query, max_chars=200)
    if len(retrieval_query) < 2:
        return ""
    ranked, admission_truncated = rank(retrieval_query, principal)
    blocks = []
    used = 0
    for row, _ in ranked[:4]:
        remaining = 3000 - used
        if remaining < 80:
            break
        # Cap any single oversized entry to preserve room when multiple strong hits exist.
        per_entry_budget = min(remaining, 1800) if len(ranked) > 1 and not blocks else remaining
        encoded = _fit_context_block(row, retrieval_query, per_entry_budget)
        if encoded is None:
            continue
        blocks.append(encoded)
        used += len(encoded)
    note = "<truncated>知识库候选超过扫描上限，结果可能不完整</truncated>" if admission_truncated else ""
    legacy_block = ("\n<knowledge>" + "\n".join(blocks) + note + "</knowledge>") if (blocks or admission_truncated) else ""
    product_block = knowledge_rag.product_context(query, principal)
    return legacy_block + product_block
