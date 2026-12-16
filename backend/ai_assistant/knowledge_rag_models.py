"""Phase 5 models: Product Knowledge Base documents and hybrid vector/lexical RAG chunks."""
from __future__ import annotations

from django.db import models
from django.utils import timezone

DOC_KINDS = ("structured_table", "manual_doc", "after_sales_qa", "policy_doc")
CHUNK_KINDS = ("sku_row_card", "section_chunk")
EMBEDDING_STATUSES = ("pending", "ready", "failed", "skipped")


class AiKnowledgeDocument(models.Model):
    id = models.TextField(primary_key=True)
    title = models.TextField()
    doc_kind = models.TextField(default="manual_doc")
    file_name = models.TextField(default="")
    mime_type = models.TextField(default="text/plain")
    category = models.TextField(default="", db_index=True)
    brand = models.TextField(default="", db_index=True)
    version = models.TextField(default="1.0")
    status = models.TextField(default="active")
    source_sha256 = models.TextField(default="")
    chunk_count = models.PositiveIntegerField(default=0)
    indexed_chunk_count = models.PositiveIntegerField(default=0)
    metadata_json = models.TextField(default="{}")
    created_by = models.TextField(default="system")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_knowledge_documents"
        indexes = [
            models.Index(fields=["status", "doc_kind", "updated_at"], name="ai_kb_doc_status_idx"),
            models.Index(fields=["category", "brand"], name="ai_kb_doc_cat_brand_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(doc_kind__in=DOC_KINDS),
                name="ai_kb_doc_kind_ck",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["active", "archived"]),
                name="ai_kb_doc_status_ck",
            ),
        ]


class AiKnowledgeChunk(models.Model):
    id = models.TextField(primary_key=True)
    document = models.ForeignKey(
        AiKnowledgeDocument,
        on_delete=models.CASCADE,
        related_name="chunks",
        db_column="document_id",
    )
    chunk_index = models.PositiveIntegerField(default=0)
    chunk_kind = models.TextField(default="section_chunk")
    heading_path = models.TextField(default="")
    page_number = models.PositiveIntegerField(null=True, blank=True)
    product_code = models.TextField(default="", db_index=True)
    sku_id = models.TextField(default="", db_index=True)
    brand = models.TextField(default="", db_index=True)
    category = models.TextField(default="", db_index=True)
    content = models.TextField()
    content_sha256 = models.TextField(db_index=True)
    metadata_json = models.TextField(default="{}")
    embedding_model_id = models.TextField(default="")
    embedding_dim = models.PositiveIntegerField(default=0)
    embedding_blob_b64 = models.TextField(default="")
    embedding_status = models.TextField(default="pending")
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_knowledge_chunks"
        indexes = [
            models.Index(fields=["document", "chunk_index"], name="ai_kb_chunk_doc_idx"),
            models.Index(fields=["embedding_status", "embedding_model_id"], name="ai_kb_chunk_emb_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "chunk_index"],
                name="ai_kb_chunk_doc_ord_uq",
            ),
            models.CheckConstraint(
                condition=models.Q(chunk_kind__in=CHUNK_KINDS),
                name="ai_kb_chunk_kind_ck",
            ),
            models.CheckConstraint(
                condition=models.Q(embedding_status__in=EMBEDDING_STATUSES),
                name="ai_kb_chunk_emb_status_ck",
            ),
        ]
