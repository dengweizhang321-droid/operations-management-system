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

PRODUCT_CODE_COLS = ("货品编码", "规格编码", "型号", "产品型号", "款号", "货号", "model", "product_code", "spec_code")
SKU_ID_COLS = ("sku", "skuid", "sku_id", "sku编码", "商品id", "商品编码", "条码")
BRAND_COLS = ("品牌", "brand")
CATEGORY_COLS = ("品类", "类目", "二级类目", "细分品类", "category")
MODEL_CODE_RE = re.compile(r"[A-Za-z]{1,6}[-_]?[0-9]{2,}[A-Za-z0-9\-_]*")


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
    with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
        names = zf.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_bytes = zf.read("xl/sharedStrings.xml")
            if document_parser._DOCTYPE_RE.search(ss_bytes):
                raise AiError("共享字符串包含不允许的 XML 声明", "invalid_document", 400)
            root = ET.fromstring(ss_bytes)
            for si in root.findall(".//{*}si"):
                shared.append("".join(t.text or "" for t in si.findall(".//{*}t")))
        sheet_names = sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
        for sheet_idx, sheet_path in enumerate(sheet_names[:8], 1):
            xml_bytes = zf.read(sheet_path)
            if document_parser._DOCTYPE_RE.search(xml_bytes):
                raise AiError("工作表包含不允许的 XML 声明", "invalid_document", 400)
            root = ET.fromstring(xml_bytes)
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
    return tables


def _read_csv_tables(raw: bytes) -> list[tuple[str, list[str], list[list[str]]]]:
    decoded = document_parser._decode_text_bytes(raw)
    reader = csv.reader(io.StringIO(decoded))
    rows = [r for r in reader if any(cell.strip() for cell in r)]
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
            codes = MODEL_CODE_RE.findall(piece)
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
    """Incrementally embed pending/changed chunks; reuses vectors for unchanged content_sha256."""
    doc = AiKnowledgeDocument.objects.filter(id=doc_id).first()
    if not doc:
        raise AiError("知识文档不存在", "not_found", 404)
    model = embedding_client.get_active_embedding_model()
    chunks = list(doc.chunks.order_by("chunk_index"))
    if model is None or not model.api_key_encrypted:
        AiKnowledgeChunk.objects.filter(document=doc, embedding_status="pending").update(
            embedding_status="skipped", updated_at=timezone.now()
        )
        doc.indexed_chunk_count = doc.chunks.filter(embedding_status="ready").count()
        doc.updated_at = timezone.now()
        doc.save(update_fields=["indexed_chunk_count", "updated_at"])
        return {
            "documentId": doc.id,
            "modelId": "",
            "embedded": 0,
            "reused": 0,
            "skipped": len(chunks),
            "degradedToLexical": True,
        }

    # Build reuse cache from any already-indexed chunks with the same (content_sha256, model.id)
    hashes = {c.content_sha256 for c in chunks}
    existing_vectors = {
        row.content_sha256: (row.embedding_blob_b64, row.embedding_dim)
        for row in AiKnowledgeChunk.objects.filter(
            content_sha256__in=hashes,
            embedding_model_id=model.id,
            embedding_status="ready",
        ).exclude(embedding_blob_b64="")
    }
    to_embed: list[AiKnowledgeChunk] = []
    reused = 0
    now = timezone.now()
    for c in chunks:
        if not force and c.embedding_status == "ready" and c.embedding_model_id == model.id and c.embedding_blob_b64:
            reused += 1
            continue
        if not force and c.content_sha256 in existing_vectors:
            blob, dim = existing_vectors[c.content_sha256]
            c.embedding_model_id = model.id
            c.embedding_dim = dim
            c.embedding_blob_b64 = blob
            c.embedding_status = "ready"
            c.updated_at = now
            c.save(update_fields=["embedding_model_id", "embedding_dim", "embedding_blob_b64", "embedding_status", "updated_at"])
            reused += 1
        else:
            to_embed.append(c)

    embedded = 0
    failed = 0
    if to_embed:
        try:
            texts = [f"{c.heading_path}\n{c.content}" for c in to_embed]
            vectors, model_id = embedding_client.embed_texts(texts, model=model)
            for c, vec in zip(to_embed, vectors):
                blob, dim = embedding_client.pack_vector(vec)
                c.embedding_model_id = model_id
                c.embedding_dim = dim
                c.embedding_blob_b64 = blob
                c.embedding_status = "ready"
                c.updated_at = timezone.now()
                c.save(update_fields=["embedding_model_id", "embedding_dim", "embedding_blob_b64", "embedding_status", "updated_at"])
                embedded += 1
        except AiError:
            for c in to_embed:
                c.embedding_status = "failed"
                c.updated_at = timezone.now()
                c.save(update_fields=["embedding_status", "updated_at"])
                failed += 1

    doc.indexed_chunk_count = doc.chunks.filter(embedding_status="ready").count()
    doc.updated_at = timezone.now()
    doc.save(update_fields=["indexed_chunk_count", "updated_at"])
    return {
        "documentId": doc.id,
        "modelId": model.id,
        "embedded": embedded,
        "reused": reused,
        "failed": failed,
        "indexedCount": doc.indexed_chunk_count,
        "totalChunks": len(chunks),
        "degradedToLexical": failed > 0 and doc.indexed_chunk_count == 0,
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
    existing_doc = (
        AiKnowledgeDocument.objects.filter(id=identifier(payload["documentId"], "documentId")).first()
        if payload.get("documentId")
        else None
    )

    with transaction.atomic():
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

    index_report = reindex_document(doc.id) if payload.get("autoIndex", True) else None
    doc.refresh_from_db()
    return {"item": document_record(doc), "indexReport": index_report}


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
    q = text(query, "query", 200)
    limit = integer(limit, "limit", 1, 12)
    qs = AiKnowledgeChunk.objects.select_related("document").filter(document__status="active")
    if category:
        qs = qs.filter(category__icontains=category.strip())
    if brand:
        qs = qs.filter(brand__icontains=brand.strip())
    if product_code:
        qs = qs.filter(product_code__icontains=product_code.strip())
    if sku_id:
        qs = qs.filter(sku_id__icontains=sku_id.strip())
    if doc_kind:
        qs = qs.filter(document__doc_kind=doc_kind.strip())

    candidates = list(qs.order_by("-updated_at")[:HYBRID_SCAN_LIMIT])
    if not candidates:
        return {
            "query": q,
            "matchMode": "hybrid_rrf",
            "degradedToLexical": False,
            "reranked": False,
            "totalScanned": 0,
            "items": [],
        }

    q_lower = q.lower()
    terms = _tokenize(q)
    q_codes = {m.lower() for m in MODEL_CODE_RE.findall(q)}

    # Path 1: Exact product-code / SKU priority + BM25-weighted lexical score
    lex_scored: list[tuple[AiKnowledgeChunk, float, bool]] = []
    for c in candidates:
        c_code = c.product_code.lower()
        c_sku = c.sku_id.lower()
        exact_hit = bool(
            (c_code and (c_code in q_lower or c_code in q_codes))
            or (c_sku and (c_sku in q_lower or c_sku in q_codes))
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
        "totalScanned": len(candidates),
        "returned": len(items),
        "items": items,
    }


def product_context(query: str, principal) -> str:
    """Build bounded <product_knowledge> prompt block for Chat when product KB matches exist."""
    if len((query or "").strip()) < 2:
        return ""
    if not AiKnowledgeDocument.objects.filter(status="active").exists():
        return ""
    res = hybrid_search(query[:180], principal, limit=5)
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
    emb = embedding_client.get_active_embedding_model()
    rr = embedding_client.get_active_rerank_model()
    return {
        "items": [document_record(r) for r in rows],
        "total": len(rows),
        "embeddingModel": {"id": emb.id, "name": emb.name, "modelName": emb.model_name} if emb else None,
        "rerankModel": {"id": rr.id, "name": rr.name, "modelName": rr.model_name} if rr else None,
    }


def handle_post(payload: dict[str, Any], principal) -> dict[str, Any]:
    action = payload.get("action") or "ingest"
    if action == "ingest":
        return ingest_document(payload, principal)
    if action == "reindex":
        current_principal(principal, write=True, admin=True)
        fields(payload, {"action", "documentId", "force"}, {"action", "documentId"})
        return reindex_document(identifier(payload["documentId"], "documentId"), force=bool(payload.get("force")))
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
