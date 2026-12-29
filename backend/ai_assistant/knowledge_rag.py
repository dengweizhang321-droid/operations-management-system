"""Phase 5-A/5-C: Product Knowledge Base dual-track ingestion + Hybrid RRF Vector/BM25 RAG."""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import math
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from django.db import transaction
from django.utils import timezone

from . import document_parser, embedding_client
from .knowledge_rag_models import AiKnowledgeChunk, AiKnowledgeDocument, DOC_KINDS
from .policy import (
    AiError,
    boolean,
    canonical,
    choice,
    current_principal,
    fields,
    identifier,
    integer,
    text,
    uid,
)

MAX_KB_FILE_BYTES = 12 * 1024 * 1024
MAX_STRUCTURED_ROWS = 4000
MAX_CHUNKS_PER_DOC = 4000
CHUNK_TARGET_CHARS = 650
CHUNK_OVERLAP_CHARS = 100
HYBRID_SCAN_LIMIT = 5000
MAX_QUERY_SCAN_CHARS = 12_000

PRODUCT_CODE_COLS = ("货品编码", "规格编码", "型号", "产品型号", "款号", "货号", "model", "product_code", "spec_code")
SKU_ID_COLS = ("sku", "skuid", "sku_id", "sku编码", "商品id", "商品编码", "条码")
BRAND_COLS = ("品牌", "brand")
CATEGORY_COLS = ("品类", "类目", "二级类目", "细分品类", "category")
MODEL_CODE_RE = re.compile(r"[A-Za-z]{1,6}[-_]?[0-9]{2,}[A-Za-z0-9\-_]*")
_SUFFIX_WORD_RE = r"(?:pro|max|plus|ultra|lite|mini|air|se|gt|ti|turbo|neo|evo|v\d+(?:\.\d+)*)"
# Linear-time (ReDoS-free) model/SKU extractor:
# 1. Alphanumeric model/version code with disjoint separator runs + optional space-delimited suffixes
# 2. Short letter prefix + required suffix (e.g. "A Pro", "A-Pro", "Mate Pro")
# 3. Pure numeric SKU / barcode (6-18 digits)
_MODEL_EXTRACT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"[A-Za-z]{1,6}[-_]?[0-9]+[A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)*(?: " + _SUFFIX_WORD_RE + r")*"
    r"|"
    r"[A-Za-z]{1,6}(?:[ _-]" + _SUFFIX_WORD_RE + r")+"
    r"|"
    r"[0-9]{6,18}"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_EN_PREFIX_STOPWORDS = frozenset({
    "the", "this", "that", "for", "and", "with", "from", "need", "use", "buy",
    "get", "see", "new", "old", "all", "one", "two", "our", "its", "you",
    "can", "not", "are", "was", "has", "had", "but", "out", "too", "it",
    "is", "to", "in", "of", "on", "at", "by", "or", "as", "an", "be",
    "do", "go", "if", "no", "so", "up", "we", "my",
})
_DATE_8DIGIT_RE = re.compile(r"(?:19|20)\d{6}")
_CN_MOBILE_RE = re.compile(r"1[3-9]\d{9}")
_SINGLE_CHAR_BEFORE_RE = r"(?:型号|款号|货号|产品|机型|款式|系列)(?:\s*[:：为是]?\s*)"
_SINGLE_CHAR_AFTER_RE = r"(?:\s*(?:型号|款|系列|标准版|基础版|版))"


def _normalize_code_key(code: str) -> str:
    return re.sub(r"[\s_-]+", " ", (code or "").strip().lower())


def _extract_model_codes(raw_query: str) -> list[str]:
    """Scan up to MAX_QUERY_SCAN_CHARS and extract ordered, deduplicated model/SKU codes."""
    scanned = re.sub(r"\s+", " ", (raw_query or "").replace("\0", "")).strip()[:MAX_QUERY_SCAN_CHARS]
    if not scanned:
        return []
    codes: list[str] = []
    seen: set[str] = set()
    for match in _MODEL_EXTRACT_RE.finditer(scanned):
        token = match.group(0).strip("._- ")
        if not token:
            continue
        if token.isdigit():
            if _DATE_8DIGIT_RE.fullmatch(token) or _CN_MOBILE_RE.fullmatch(token):
                continue
        else:
            if not any(ch.isdigit() for ch in token):
                first_seg = re.split(r"[\s_-]+", token, maxsplit=1)[0]
                if first_seg.isalpha() and first_seg.lower() in _EN_PREFIX_STOPWORDS:
                    continue
        key = token.lower()
        if key not in seen:
            seen.add(key)
            codes.append(token)
    return codes


def _build_retrieval_query_with_codes(raw_query: str, max_chars: int = 200) -> tuple[str, list[str], set[str]]:
    """Build a bounded retrieval query preserving full-text extracted model codes, tail question, and head context."""
    scanned = re.sub(r"\s+", " ", (raw_query or "").replace("\0", "")).strip()[:MAX_QUERY_SCAN_CHARS]
    codes = _extract_model_codes(scanned)
    q_codes = {c.lower() for c in codes}
    if len(scanned) <= max_chars:
        return scanned, codes, q_codes

    code_budget = min(max_chars, max(40, int(max_chars * 0.45))) if codes else 0
    selected_codes: list[str] = []
    used_code_chars = 0
    for code in codes:
        add_len = len(code) + (1 if selected_codes else 0)
        if used_code_chars + add_len > code_budget:
            if not selected_codes:
                selected_codes.append(code[:code_budget])
                used_code_chars = len(selected_codes[0])
            break
        selected_codes.append(code)
        used_code_chars += add_len
    code_prefix = " ".join(selected_codes).strip()

    remaining = max_chars - len(code_prefix) - (1 if code_prefix else 0)
    if remaining <= 0:
        return code_prefix[:max_chars].strip(), codes, q_codes

    tail_budget = max(1, int(remaining * 0.65))
    head_budget = max(0, remaining - tail_budget - 1)
    if head_budget < 12:
        tail_part = scanned[-remaining:].strip()
        parts = [p for p in (code_prefix, tail_part) if p]
    else:
        tail_part = scanned[-tail_budget:].strip()
        head_part = scanned[:head_budget].strip()
        parts = [p for p in (code_prefix, tail_part, head_part) if p]
    combined = " ".join(parts)
    if len(combined) > max_chars:
        combined = combined[:max_chars].strip()
    return combined, codes, q_codes


def _build_retrieval_query(raw_query: str, max_chars: int = 200) -> tuple[str, set[str]]:
    combined, _, q_codes = _build_retrieval_query_with_codes(raw_query, max_chars=max_chars)
    return combined, q_codes


def _is_exact_code_match(code: str, query_lower: str, query_codes_norm: set[str]) -> bool:
    """Boundary-aware exact model/SKU matching that prevents base models (e.g. 'A', 'V2.0', 'ZG-70L')
    from receiving exact_hit boosts when the query specifies a suffixed/sub-version variant
    (e.g. 'A Pro', 'V2.0.1', 'ZG-70L.Pro'), and requires explicit model context for 1-char codes.
    """
    cleaned = re.sub(r"\s+", " ", (code or "").strip().lower())
    if not cleaned:
        return False
    norm_key = _normalize_code_key(cleaned)
    if norm_key in query_codes_norm:
        return True
    parts = [re.escape(p) for p in re.split(r"[\s_-]+", cleaned) if p]
    if not parts:
        return False
    code_pattern = r"[\s_-]+".join(parts)
    base_boundary = (
        r"(?<![A-Za-z0-9])(?<![A-Za-z0-9][._-])"
        + code_pattern
        + r"(?![A-Za-z0-9])(?![._-][A-Za-z0-9])"
        + r"(?!\s*[._-]?\s*"
        + _SUFFIX_WORD_RE
        + r"(?![A-Za-z0-9]))"
    )
    if len(cleaned) == 1:
        return bool(
            re.search(_SINGLE_CHAR_BEFORE_RE + base_boundary, query_lower, re.IGNORECASE)
            or re.search(base_boundary + _SINGLE_CHAR_AFTER_RE, query_lower, re.IGNORECASE)
        )
    return bool(re.search(base_boundary, query_lower, re.IGNORECASE))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _col_index_from_ref(cell_ref: str) -> int:
    match = re.match(r"^([A-Za-z]+)", cell_ref or "")
    if not match:
        return 0
    idx = 0
    for ch in match.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _read_xlsx_tables(raw: bytes) -> list[tuple[str, list[str], list[list[str]]]]:
    """Bounded, XXE-safe full-row XLSX reader (stdlib only) for structured product tables."""
    if document_parser._DOCTYPE_RE.search(raw[:4096]):
        raise AiError("工作簿包含不允许的 XML 实体声明", "invalid_document", 400)
    tables: list[tuple[str, list[str], list[list[str]]]] = []
    try:
        with document_parser._safe_zip_open(raw) as zf:
            names = zf.namelist()
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                ss_bytes = zf.read("xl/sharedStrings.xml")
                root = document_parser._parse_safe_xml(ss_bytes)
                for si in root.findall(".//{*}si"):
                    shared.append("".join(t.text or "" for t in si.findall(".//{*}t")))
            sheet_names = sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
            for sheet_idx, sheet_path in enumerate(sheet_names[:8], 1):
                xml_bytes = zf.read(sheet_path)
                root = document_parser._parse_safe_xml(xml_bytes)
                rows_raw: list[list[str]] = []
                for row_el in root.findall(".//{*}sheetData/{*}row"):
                    cells: dict[int, str] = {}
                    max_col = -1
                    for c in row_el.findall("{*}c"):
                        col_i = _col_index_from_ref(c.attrib.get("r", ""))
                        if col_i > 60:
                            continue
                        c_type = c.attrib.get("t", "")
                        val = ""
                        if c_type == "s":
                            v_el = c.find("{*}v")
                            if v_el is not None and v_el.text and v_el.text.isdigit():
                                si_i = int(v_el.text)
                                val = shared[si_i] if 0 <= si_i < len(shared) else ""
                        elif c_type == "inlineStr":
                            val = "".join(t.text or "" for t in c.findall(".//{*}t"))
                        else:
                            v_el = c.find("{*}v")
                            val = (v_el.text or "").strip() if v_el is not None else ""
                        cells[col_i] = val.strip()
                        max_col = max(max_col, col_i)
                    if max_col >= 0:
                        row_vals = [cells.get(i, "") for i in range(max_col + 1)]
                        if any(v for v in row_vals):
                            rows_raw.append(row_vals)
                    if len(rows_raw) > MAX_STRUCTURED_ROWS:
                        break
                if len(rows_raw) >= 2:
                    headers = [h.strip() or f"列{i + 1}" for i, h in enumerate(rows_raw[0])]
                    tables.append((f"Sheet{sheet_idx}", headers, rows_raw[1:]))
    except (zipfile.BadZipFile, ET.ParseError, ValueError, KeyError) as error:
        raise AiError("Excel 文件格式损坏或不受支持，无法解析", "invalid_document", 400) from error
    return tables


def _read_csv_tables(raw: bytes) -> list[tuple[str, list[str], list[list[str]]]]:
    decoded = document_parser._decode_text_bytes(raw).replace("\x00", "")
    try:
        reader = csv.reader(io.StringIO(decoded))
        rows = [r for r in reader if any(cell.strip() for cell in r)]
    except csv.Error as error:
        raise AiError("CSV 文件格式损坏，无法解析", "invalid_document", 400) from error
    if len(rows) < 2:
        return []
    headers = [h.strip() or f"列{i + 1}" for i, h in enumerate(rows[0])]
    return [("CSV", headers, rows[1 : MAX_STRUCTURED_ROWS + 1])]


def _match_header(headers: list[str], candidates: tuple[str, ...]) -> int | None:
    lowered = [h.lower().strip() for h in headers]
    for cand in candidates:
        for idx, h in enumerate(lowered):
            if h == cand or cand in h:
                return idx
    return None


def _build_structured_chunks(
    raw: bytes,
    *,
    file_name: str,
    title: str,
    version: str,
    default_brand: str,
    default_category: str,
) -> list[dict[str, Any]]:
    ext = Path(file_name).suffix.lower()
    tables = _read_xlsx_tables(raw) if ext == ".xlsx" else _read_csv_tables(raw)
    if not tables:
        raise AiError("未能从结构化参数表解析出表头与数据行", "empty_table", 400)
    chunks: list[dict[str, Any]] = []
    for sheet_name, headers, data_rows in tables:
        code_i = _match_header(headers, PRODUCT_CODE_COLS)
        sku_i = _match_header(headers, SKU_ID_COLS)
        brand_i = _match_header(headers, BRAND_COLS)
        cat_i = _match_header(headers, CATEGORY_COLS)
        for row_num, row_vals in enumerate(data_rows, 2):
            pairs = []
            for h, val in zip(headers, row_vals):
                v = (val or "").strip()
                if v:
                    pairs.append(f"{h}: {v}")
            if not pairs:
                continue
            product_code = (row_vals[code_i].strip() if code_i is not None and code_i < len(row_vals) else "")
            sku_id = (row_vals[sku_i].strip() if sku_i is not None and sku_i < len(row_vals) else "")
            brand = (row_vals[brand_i].strip() if brand_i is not None and brand_i < len(row_vals) else "") or default_brand
            category = (row_vals[cat_i].strip() if cat_i is not None and cat_i < len(row_vals) else "") or default_category
            heading = f"{title} v{version} › {sheet_name} › {product_code or sku_id or f'第{row_num}行'}"
            content = "\n".join(pairs)
            chunks.append({
                "chunkKind": "sku_row_card",
                "headingPath": heading,
                "pageNumber": None,
                "productCode": product_code[:120],
                "skuId": sku_id[:120],
                "brand": brand[:100],
                "category": category[:100],
                "content": content,
                "metadata": {"sheet": sheet_name, "rowNumber": row_num},
            })
            if len(chunks) >= MAX_CHUNKS_PER_DOC:
                break
    return chunks


def _split_window(text_body: str, *, target: int = CHUNK_TARGET_CHARS, overlap: int = CHUNK_OVERLAP_CHARS) -> list[str]:
    cleaned = text_body.strip()
    if not cleaned:
        return []
    if len(cleaned) <= target + 150:
        return [cleaned]
    out: list[str] = []
    start = 0
    step = max(120, target - overlap)
    while start < len(cleaned):
        end = min(len(cleaned), start + target)
        if end < len(cleaned):
            # Prefer breaking at newline or Chinese/English sentence punctuation
            for sep in ("\n\n", "\n", "。", "；", ". ", "; "):
                pos = cleaned.rfind(sep, start + target // 2, end)
                if pos > start:
                    end = pos + len(sep)
                    break
        piece = cleaned[start:end].strip()
        if piece:
            out.append(piece)
        if end >= len(cleaned):
            break
        start = max(start + step, end - overlap)
    return out


def _build_unstructured_chunks(
    raw: bytes,
    *,
    file_name: str,
    mime_type: str,
    title: str,
    version: str,
    default_brand: str,
    default_category: str,
) -> list[dict[str, Any]]:
    parsed = document_parser.parse_document(raw, file_name=file_name, mime_type=mime_type, max_chars=240_000)
    sections = parsed.get("sections") or []
    if not sections:
        sections = [{"heading": title, "page": None, "text": parsed.get("text", "")}]
    chunks: list[dict[str, Any]] = []
    for sec in sections:
        sec_heading = str(sec.get("heading") or "正文").strip()
        page_num = sec.get("page") if isinstance(sec.get("page"), int) else None
        sec_text = str(sec.get("text") or "").strip()
        if not sec_text:
            continue
        page_suffix = f" › 第{page_num}页" if page_num else ""
        heading_path = f"{title} v{version} › {sec_heading}{page_suffix}"
        for piece in _split_window(sec_text):
            codes = _extract_model_codes(piece) or _extract_model_codes(sec_heading)
            inferred_code = codes[0][:120] if codes else ""
            chunks.append({
                "chunkKind": "section_chunk",
                "headingPath": heading_path,
                "pageNumber": page_num,
                "productCode": inferred_code,
                "skuId": "",
                "brand": default_brand[:100],
                "category": default_category[:100],
                "content": piece,
                "metadata": {"section": sec_heading},
            })
            if len(chunks) >= MAX_CHUNKS_PER_DOC:
                break
        if len(chunks) >= MAX_CHUNKS_PER_DOC:
            break
    if not chunks:
        raise AiError("文档未解析出可检索文本内容", "empty_document", 400)
    return chunks


def reindex_document(doc_id: str, *, force: bool = False) -> dict[str, Any]:
    """Incrementally embed pending/changed chunks outside any DB lock/transaction;
    reuses vectors for unchanged content_sha256 and writes back in a short atomic block
    guarded by (id, content_sha256).
    """
    doc = AiKnowledgeDocument.objects.filter(id=doc_id).first()
    if not doc:
        raise AiError("知识文档不存在", "not_found", 404)
    model = embedding_client.get_active_embedding_model()
    chunks = list(
        doc.chunks.order_by("chunk_index").values(
            "id",
            "content_sha256",
            "heading_path",
            "content",
            "embedding_status",
            "embedding_model_id",
            "embedding_blob_b64",
        )
    )
    if model is None or not model.api_key_encrypted:
        now = timezone.now()
        with transaction.atomic():
            live_doc = AiKnowledgeDocument.objects.select_for_update().filter(id=doc_id).first()
            if live_doc is None:
                return {
                    "documentId": doc_id,
                    "modelId": "",
                    "embedded": 0,
                    "reused": 0,
                    "skipped": 0,
                    "skippedDeleted": True,
                    "degradedToLexical": True,
                }
            AiKnowledgeChunk.objects.filter(document_id=doc_id, embedding_status="pending").update(
                embedding_status="skipped", updated_at=now
            )
            indexed_count = AiKnowledgeChunk.objects.filter(document_id=doc_id, embedding_status="ready").count()
            AiKnowledgeDocument.objects.filter(id=doc_id).update(
                indexed_chunk_count=indexed_count, updated_at=now
            )
        return {
            "documentId": doc_id,
            "modelId": "",
            "embedded": 0,
            "reused": 0,
            "skipped": len(chunks),
            "degradedToLexical": True,
        }

    # Build reuse cache read-only outside any write lock/transaction
    hashes = {c["content_sha256"] for c in chunks}
    existing_vectors = {
        row["content_sha256"]: (row["embedding_blob_b64"], row["embedding_dim"])
        for row in AiKnowledgeChunk.objects.filter(
            content_sha256__in=hashes,
            embedding_model_id=model.id,
            embedding_status="ready",
        )
        .exclude(embedding_blob_b64="")
        .values("content_sha256", "embedding_blob_b64", "embedding_dim")
    }
    already_ready = 0
    reuse_updates: list[tuple[str, str, str, int]] = []
    to_embed: list[tuple[str, str, str]] = []
    for c in chunks:
        if (
            not force
            and c["embedding_status"] == "ready"
            and c["embedding_model_id"] == model.id
            and c["embedding_blob_b64"]
        ):
            already_ready += 1
            continue
        if not force and c["content_sha256"] in existing_vectors:
            blob, dim = existing_vectors[c["content_sha256"]]
            reuse_updates.append((c["id"], c["content_sha256"], blob, dim))
        else:
            to_embed.append((c["id"], c["content_sha256"], f"{c['heading_path']}\n{c['content']}"))

    # Perform all external embedding HTTP calls completely outside transaction.atomic() / locks
    embedded_updates: list[tuple[str, str, str, int, str]] = []
    failed_updates: list[tuple[str, str]] = []
    if to_embed:
        try:
            texts = [item[2] for item in to_embed]
            vectors, model_id = embedding_client.embed_texts(texts, model=model)
            for (cid, c_sha, _), vec in zip(to_embed, vectors):
                blob, dim = embedding_client.pack_vector(vec)
                embedded_updates.append((cid, c_sha, blob, dim, model_id))
            if len(vectors) < len(to_embed):
                for cid, c_sha, _ in to_embed[len(vectors) :]:
                    failed_updates.append((cid, c_sha))
        except (AiError, ValueError, TypeError):
            failed_updates = [(cid, c_sha) for cid, c_sha, _ in to_embed]

    # Write back in a short local atomic transaction serialized on document row lock
    # and guarded by (id, content_sha256)
    now = timezone.now()
    reused = already_ready
    embedded = 0
    failed = 0
    with transaction.atomic():
        live_doc = AiKnowledgeDocument.objects.select_for_update().filter(id=doc_id).first()
        if live_doc is None:
            return {
                "documentId": doc_id,
                "modelId": model.id,
                "embedded": 0,
                "reused": 0,
                "failed": 0,
                "indexedCount": 0,
                "totalChunks": len(chunks),
                "skippedDeleted": True,
                "degradedToLexical": False,
            }
        for cid, c_sha, blob, dim in reuse_updates:
            updated = AiKnowledgeChunk.objects.filter(
                id=cid,
                document_id=doc_id,
                content_sha256=c_sha,
            ).update(
                embedding_model_id=model.id,
                embedding_dim=dim,
                embedding_blob_b64=blob,
                embedding_status="ready",
                updated_at=now,
            )
            if updated:
                reused += 1
        for cid, c_sha, blob, dim, model_id in embedded_updates:
            updated = AiKnowledgeChunk.objects.filter(
                id=cid,
                document_id=doc_id,
                content_sha256=c_sha,
            ).update(
                embedding_model_id=model_id,
                embedding_dim=dim,
                embedding_blob_b64=blob,
                embedding_status="ready",
                updated_at=now,
            )
            if updated:
                embedded += 1
        for cid, c_sha in failed_updates:
            updated = AiKnowledgeChunk.objects.filter(
                id=cid,
                document_id=doc_id,
                content_sha256=c_sha,
            ).update(
                embedding_status="failed",
                updated_at=now,
            )
            if updated:
                failed += 1
        indexed_count = AiKnowledgeChunk.objects.filter(document_id=doc_id, embedding_status="ready").count()
        AiKnowledgeDocument.objects.filter(id=doc_id).update(
            indexed_chunk_count=indexed_count, updated_at=now
        )

    return {
        "documentId": doc_id,
        "modelId": model.id,
        "embedded": embedded,
        "reused": reused,
        "failed": failed,
        "indexedCount": indexed_count,
        "totalChunks": len(chunks),
        "degradedToLexical": failed > 0 and indexed_count == 0,
    }


def ingest_document(payload: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=True, admin=True)
    fields(
        payload,
        {"action", "title", "docKind", "fileName", "mimeType", "base64", "textContent", "category", "brand", "version", "documentId", "autoIndex"},
        {"title"},
    )
    title = text(payload["title"], "title", 180)
    doc_kind = choice(payload.get("docKind") or "manual_doc", list(DOC_KINDS), "docKind")
    file_name = text(payload.get("fileName") or f"{title}.txt", "fileName", 200)
    mime_type = text(payload.get("mimeType") or "text/plain", "mimeType", 120)
    category = text(payload.get("category", ""), "category", 100, empty=True)
    brand = text(payload.get("brand", ""), "brand", 100, empty=True)
    version = text(payload.get("version") or "1.0", "version", 40)
    auto_index = bool(boolean(payload["autoIndex"], "autoIndex")) if "autoIndex" in payload else True

    if payload.get("base64"):
        try:
            raw = base64.b64decode(payload["base64"], validate=True)
        except Exception as error:
            raise AiError("文件内容不是合法的 base64", "invalid_request", 400) from error
    elif payload.get("textContent"):
        raw = str(payload["textContent"]).encode("utf-8")
    else:
        raise AiError("请上传文件（base64）或粘贴知识正文（textContent）", "invalid_request", 400)
    if len(raw) > MAX_KB_FILE_BYTES:
        raise AiError("知识库单文件不能超过 12 MB", "payload_too_large", 413)

    ext = Path(file_name).suffix.lower()
    is_structured = doc_kind == "structured_table" or ext in {".xlsx", ".csv"}
    if is_structured and ext in {".xlsx", ".csv"}:
        built = _build_structured_chunks(
            raw,
            file_name=file_name,
            title=title,
            version=version,
            default_brand=brand,
            default_category=category,
        )
    else:
        built = _build_unstructured_chunks(
            raw,
            file_name=file_name,
            mime_type=mime_type,
            title=title,
            version=version,
            default_brand=brand,
            default_category=category,
        )

    source_sha = hashlib.sha256(raw).hexdigest()
    now = timezone.now()
    target_doc_id = identifier(payload["documentId"], "documentId") if payload.get("documentId") else None

    with transaction.atomic():
        existing_doc = (
            AiKnowledgeDocument.objects.select_for_update().filter(id=target_doc_id).first()
            if target_doc_id
            else None
        )
        # Preserve prior embeddings by content_sha256 for incremental reuse
        prior_map: dict[str, tuple[str, int, str]] = {}
        if existing_doc:
            for old in existing_doc.chunks.filter(embedding_status="ready").exclude(embedding_blob_b64=""):
                prior_map[old.content_sha256] = (old.embedding_model_id, old.embedding_dim, old.embedding_blob_b64)
            doc = existing_doc
            doc.title = title
            doc.doc_kind = doc_kind
            doc.file_name = file_name
            doc.mime_type = mime_type
            doc.category = category
            doc.brand = brand
            doc.version = version
            doc.source_sha256 = source_sha
            doc.status = "active"
            doc.chunk_count = len(built)
            doc.updated_at = now
            doc.save()
            doc.chunks.all().delete()
        else:
            doc = AiKnowledgeDocument.objects.create(
                id=uid("ai-kb-doc"),
                title=title,
                doc_kind=doc_kind,
                file_name=file_name,
                mime_type=mime_type,
                category=category,
                brand=brand,
                version=version,
                status="active",
                source_sha256=source_sha,
                chunk_count=len(built),
                indexed_chunk_count=0,
                created_by=principal.email.lower(),
                created_at=now,
                updated_at=now,
            )
        chunk_rows = []
        for idx, item in enumerate(built):
            c_sha = _sha256_text(item["content"])
            reused = prior_map.get(c_sha)
            chunk_rows.append(
                AiKnowledgeChunk(
                    id=uid("ai-kb-chunk"),
                    document=doc,
                    chunk_index=idx,
                    chunk_kind=item["chunkKind"],
                    heading_path=item["headingPath"],
                    page_number=item["pageNumber"],
                    product_code=item["productCode"],
                    sku_id=item["skuId"],
                    brand=item["brand"],
                    category=item["category"],
                    content=item["content"],
                    content_sha256=c_sha,
                    metadata_json=canonical(item["metadata"]),
                    embedding_model_id=reused[0] if reused else "",
                    embedding_dim=reused[1] if reused else 0,
                    embedding_blob_b64=reused[2] if reused else "",
                    embedding_status="ready" if reused else "pending",
                    updated_at=now,
                )
            )
        AiKnowledgeChunk.objects.bulk_create(chunk_rows, batch_size=200)

    index_report = reindex_document(doc.id) if auto_index else None
    live_doc = AiKnowledgeDocument.objects.filter(id=doc.id).first()
    return {"item": document_record(live_doc or doc), "indexReport": index_report}


def _tokenize(query: str) -> list[str]:
    norm = re.sub(r"\s+", " ", query.lower()).strip()
    parts = [p for p in re.split(r"[\s,，。；;：:、/|()\[\]{}？?!！]+", norm) if len(p) >= 2]
    bigrams = [p[i : i + 2] for p in parts if len(p) > 4 for i in range(len(p) - 1)]
    return list(dict.fromkeys(parts + bigrams))[:28]


def _citation_label(chunk: AiKnowledgeChunk) -> str:
    doc = chunk.document
    tail = chunk.product_code or chunk.sku_id or chunk.heading_path.split("›")[-1].strip()
    return f"[出处：{doc.title} v{doc.version} · {tail}]"


def hybrid_search(
    query: str,
    principal,
    *,
    limit: int = 5,
    category: str = "",
    brand: str = "",
    product_code: str = "",
    sku_id: str = "",
    doc_kind: str = "",
) -> dict[str, Any]:
    """Hybrid RRF Retrieval: Exact Code Boost + Lexical BM25 + Dense Vector Cosine + Optional Rerank."""
    raw_q = text(query, "query", MAX_QUERY_SCAN_CHARS)
    q, extracted_codes, q_codes = _build_retrieval_query_with_codes(raw_q, max_chars=200)
    limit = integer(limit, "limit", 1, 12)
    category_val = text(category, "category", 100, empty=True) if category != "" else ""
    brand_val = text(brand, "brand", 100, empty=True) if brand != "" else ""
    product_code_val = text(product_code, "product_code", 120, empty=True) if product_code != "" else ""
    sku_id_val = text(sku_id, "sku_id", 120, empty=True) if sku_id != "" else ""
    doc_kind_clean = text(doc_kind, "doc_kind", 40, empty=True) if doc_kind != "" else ""
    doc_kind_val = choice(doc_kind_clean, list(DOC_KINDS), "doc_kind") if doc_kind_clean else ""
    filters_applied: dict[str, str] = {}
    qs = AiKnowledgeChunk.objects.select_related("document").filter(document__status="active")
    if category_val:
        qs = qs.filter(category__icontains=category_val)
        filters_applied["category"] = category_val
    if brand_val:
        qs = qs.filter(brand__icontains=brand_val)
        filters_applied["brand"] = brand_val
    if product_code_val:
        qs = qs.filter(product_code__icontains=product_code_val)
        filters_applied["product_code"] = product_code_val
    if sku_id_val:
        qs = qs.filter(sku_id__icontains=sku_id_val)
        filters_applied["sku_id"] = sku_id_val
    if doc_kind_val:
        qs = qs.filter(document__doc_kind=doc_kind_val)
        filters_applied["doc_kind"] = doc_kind_val

    candidates = list(qs.order_by("-updated_at")[:HYBRID_SCAN_LIMIT])
    if not candidates:
        return {
            "query": q,
            "matchMode": "hybrid_rrf",
            "degradedToLexical": False,
            "reranked": False,
            "filtersApplied": filters_applied,
            "totalScanned": 0,
            "returned": 0,
            "items": [],
        }

    q_lower = q.lower()
    raw_q_lower = re.sub(r"\s+", " ", raw_q.lower()).strip()
    q_codes_norm = {_normalize_code_key(code) for code in q_codes}
    code_terms = [code for code in extracted_codes if len(code) >= 2]
    terms = list(dict.fromkeys([c.lower() for c in code_terms] + _tokenize(q)))[:28]

    # Path 1: Exact product-code / SKU priority (boundary-safe) + BM25-weighted lexical score
    lex_scored: list[tuple[AiKnowledgeChunk, float, bool]] = []
    for c in candidates:
        c_code = c.product_code.lower()
        c_sku = c.sku_id.lower()
        exact_hit = bool(
            (c_code and _is_exact_code_match(c_code, raw_q_lower, q_codes_norm))
            or (c_sku and _is_exact_code_match(c_sku, raw_q_lower, q_codes_norm))
        )
        score = 200.0 if exact_hit else 0.0
        hay_head = f"{c.heading_path} {c.brand} {c.category}".lower()
        hay_body = c.content.lower()
        if q_lower in hay_body:
            score += 40.0
        for term in terms:
            if term in hay_head:
                score += 12.0
            tf = hay_body.count(term)
            if tf > 0:
                score += 6.0 * (1.0 + math.log(1.0 + tf))
        if score > 0:
            lex_scored.append((c, score, exact_hit))
    lex_scored.sort(key=lambda t: (-t[1], t[0].id))

    # Path 2: Dense Vector Cosine Similarity (gracefully degrades if unconfigured or unreachable)
    vec_scored: list[tuple[AiKnowledgeChunk, float]] = []
    degraded_to_lexical = False
    emb_model = embedding_client.get_active_embedding_model()
    if emb_model is not None:
        indexed = [c for c in candidates if c.embedding_status == "ready" and c.embedding_model_id == emb_model.id and c.embedding_blob_b64]
        if indexed:
            try:
                q_vecs, _ = embedding_client.embed_texts([q], model=emb_model)
                q_blob, _ = embedding_client.pack_vector(q_vecs[0])
                q_arr = embedding_client.unpack_vector(q_blob)
                for c in indexed:
                    sim = embedding_client.cosine_similarity(q_arr, embedding_client.unpack_vector(c.embedding_blob_b64))
                    if sim > 0.15:
                        vec_scored.append((c, sim))
                vec_scored.sort(key=lambda t: (-t[1], t[0].id))
            except Exception:
                degraded_to_lexical = True
    else:
        degraded_to_lexical = True

    # RRF Fusion (k = 60) + strong exact-code bonus
    rrf_scores: dict[str, float] = {}
    chunk_by_id: dict[str, AiKnowledgeChunk] = {}
    meta_scores: dict[str, dict[str, Any]] = {}

    for rank_idx, (c, lex_s, exact_hit) in enumerate(lex_scored[:60], 1):
        chunk_by_id[c.id] = c
        rrf_scores[c.id] = rrf_scores.get(c.id, 0.0) + (1.0 / (60.0 + rank_idx)) + (0.5 if exact_hit else 0.0)
        meta_scores.setdefault(c.id, {})["lexicalScore"] = round(lex_s, 3)
        meta_scores[c.id]["exactCodeHit"] = exact_hit

    for rank_idx, (c, vec_s) in enumerate(vec_scored[:60], 1):
        chunk_by_id[c.id] = c
        rrf_scores[c.id] = rrf_scores.get(c.id, 0.0) + (1.0 / (60.0 + rank_idx))
        meta_scores.setdefault(c.id, {})["vectorScore"] = round(vec_s, 4)

    top_ids = [cid for cid, _ in sorted(rrf_scores.items(), key=lambda kv: (-kv[1], kv[0]))[:20]]
    top_chunks = [chunk_by_id[cid] for cid in top_ids]

    reranked = False
    if top_chunks:
        rerank_out = embedding_client.rerank_candidates(
            q,
            [f"{c.heading_path}\n{c.content}" for c in top_chunks],
            top_n=limit,
        )
        if rerank_out:
            reranked = True
            ordered_chunks = []
            for idx, r_score in rerank_out:
                c = top_chunks[idx]
                meta_scores.setdefault(c.id, {})["rerankScore"] = round(r_score, 4)
                ordered_chunks.append(c)
            top_chunks = ordered_chunks

    final_chunks = top_chunks[:limit]
    items = [
        {
            "id": c.id,
            "documentId": c.document_id,
            "documentTitle": c.document.title,
            "docKind": c.document.doc_kind,
            "version": c.document.version,
            "chunkKind": c.chunk_kind,
            "headingPath": c.heading_path,
            "pageNumber": c.page_number,
            "productCode": c.product_code,
            "skuId": c.sku_id,
            "brand": c.brand,
            "category": c.category,
            "citation": _citation_label(c),
            "content": c.content[:1200],
            "rrfScore": round(rrf_scores.get(c.id, 0.0), 5),
            **meta_scores.get(c.id, {}),
        }
        for c in final_chunks
    ]
    return {
        "query": q,
        "matchMode": "hybrid_rrf" if vec_scored else "lexical_fallback",
        "degradedToLexical": degraded_to_lexical,
        "reranked": reranked,
        "filtersApplied": filters_applied,
        "totalScanned": len(candidates),
        "returned": len(items),
        "items": items,
    }


def product_context(query: str, principal) -> str:
    """Build bounded <product_knowledge> prompt block for Chat when product KB matches exist."""
    cleaned = (query or "").replace("\r\n", "\n").replace("\r", "\n").replace("\0", "").strip()
    if len(cleaned) < 2:
        return ""
    if not AiKnowledgeDocument.objects.filter(status="active").exists():
        return ""
    res = hybrid_search(cleaned[:MAX_QUERY_SCAN_CHARS], principal, limit=5)
    items = res.get("items") or []
    if not items:
        return ""
    blocks = []
    used = 0
    for item in items:
        entry = canonical({
            "citation": item["citation"],
            "productCode": item["productCode"],
            "brand": item["brand"],
            "category": item["category"],
            "heading": item["headingPath"],
            "content": item["content"][:700],
        }).replace("<", "\\u003c")
        if used + len(entry) > 3600:
            break
        blocks.append(entry)
        used += len(entry)
    if not blocks:
        return ""
    return "\n<product_knowledge>" + "\n".join(blocks) + "</product_knowledge>"


def document_record(doc: AiKnowledgeDocument, *, include_chunks: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": doc.id,
        "title": doc.title,
        "docKind": doc.doc_kind,
        "fileName": doc.file_name,
        "mimeType": doc.mime_type,
        "category": doc.category,
        "brand": doc.brand,
        "version": doc.version,
        "status": doc.status,
        "chunkCount": doc.chunk_count,
        "indexedChunkCount": doc.indexed_chunk_count,
        "sourceSha256": doc.source_sha256,
        "createdBy": doc.created_by,
        "createdAt": doc.created_at.isoformat(),
        "updatedAt": doc.updated_at.isoformat(),
    }
    if include_chunks:
        out["chunks"] = [
            {
                "id": c.id,
                "chunkIndex": c.chunk_index,
                "chunkKind": c.chunk_kind,
                "headingPath": c.heading_path,
                "productCode": c.product_code,
                "skuId": c.sku_id,
                "brand": c.brand,
                "category": c.category,
                "embeddingStatus": c.embedding_status,
                "embeddingDim": c.embedding_dim,
                "content": c.content[:800],
            }
            for c in doc.chunks.order_by("chunk_index")[:100]
        ]
    return out


def handle_get(params: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=False)
    fields(params, {"id", "status", "docKind"})
    if params.get("id"):
        doc = AiKnowledgeDocument.objects.prefetch_related("chunks").filter(id=identifier(params["id"], "id")).first()
        if not doc:
            raise AiError("知识文档不存在", "not_found", 404)
        return {"item": document_record(doc, include_chunks=True)}
    qs = AiKnowledgeDocument.objects.all()
    if params.get("status"):
        qs = qs.filter(status=choice(params["status"], ["active", "archived"], "status"))
    if params.get("docKind"):
        qs = qs.filter(doc_kind=choice(params["docKind"], list(DOC_KINDS), "docKind"))
    rows = list(qs.order_by("-updated_at")[:200])
    return {
        "items": [document_record(r) for r in rows],
        "total": len(rows),
        "embeddingModel": embedding_client.get_active_embedding_model_summary(),
        "rerankModel": embedding_client.get_active_rerank_model_summary(),
    }


def handle_post(payload: dict[str, Any], principal) -> dict[str, Any]:
    action = payload.get("action") or "ingest"
    if action == "ingest":
        return ingest_document(payload, principal)
    if action == "reindex":
        current_principal(principal, write=True, admin=True)
        fields(payload, {"action", "documentId", "force"}, {"action", "documentId"})
        force = bool(boolean(payload["force"], "force")) if "force" in payload else False
        return reindex_document(identifier(payload["documentId"], "documentId"), force=force)
    if action == "search":
        current_principal(principal, write=False)
        fields(payload, {"action", "query", "limit", "category", "brand", "productCode", "skuId", "docKind"}, {"action", "query"})
        return hybrid_search(
            payload["query"],
            principal,
            limit=payload.get("limit", 5),
            category=str(payload.get("category") or ""),
            brand=str(payload.get("brand") or ""),
            product_code=str(payload.get("productCode") or ""),
            sku_id=str(payload.get("skuId") or ""),
            doc_kind=str(payload.get("docKind") or ""),
        )
    if action == "archive":
        current_principal(principal, write=True, admin=True)
        fields(payload, {"action", "id", "status"}, {"action", "id", "status"})
        doc = AiKnowledgeDocument.objects.filter(id=identifier(payload["id"], "id")).first()
        if not doc:
            raise AiError("知识文档不存在", "not_found", 404)
        doc.status = choice(payload["status"], ["active", "archived"], "status")
        doc.updated_at = timezone.now()
        doc.save(update_fields=["status", "updated_at"])
        return {"item": document_record(doc)}
    raise AiError("不支持的产品知识库操作", "invalid_request", 400)


def handle_delete(params: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=True, admin=True)
    fields(params, {"id"}, {"id"})
    deleted, _ = AiKnowledgeDocument.objects.filter(id=identifier(params["id"], "id")).delete()
    if not deleted:
        raise AiError("知识文档不存在", "not_found", 404)
    return {"ok": True, "deleted": True}
