"""Liveness and fail-closed readiness probes for the local Django service."""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import DatabaseError, connection
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from sales.runtime_guard import (
    WriterRuntimeGuardError,
    validate_erp_reference_runtime_state,
    validate_writer_runtime_state,
)


logger = logging.getLogger(__name__)
HEX_64 = re.compile(r"^[0-9a-f]{64}$")

REQUIRED_ERP_RUNTIME_COLUMNS = {
    "sales_data_revisions": {"domain", "revision", "source_digest"},
    "erp_product_master": {
        "product_code", "product_name", "brand", "specification", "barcode",
        "category", "supplier", "product_status", "source_row_number",
        "last_import_batch_id", "migration_generation",
    },
    "erp_combo_items": {
        "id", "parent_code", "parent_name", "child_code", "child_name",
        "child_quantity_milli", "source_row_number", "last_import_batch_id",
        "migration_generation",
    },
    "erp_reference_import_batches_pg": {
        "id", "source_key", "status", "raw_file_hash", "content_hash", "scope_key",
        "published_state_token", "row_count", "migration_generation",
    },
    "erp_reference_import_scope_heads": {
        "scope_key", "source_key", "state_token", "status", "owner_token",
        "generation", "current_batch_id",
    },
    "erp_reference_write_authority": {
        "id", "status", "authority_epoch", "cutover_id", "migration_verify_run_id",
    },
}

REQUIRED_BI_COLUMNS = {
    "bi_migration_runs": {
        "id", "plan_id", "status", "contract_version", "source_digest",
        "source_revisions_json", "source_counts_json", "source_snapshot_json",
        "created_at", "verified_at",
    },
}
REQUIRED_ACCESS_CONTROL_COLUMNS = {
    "access_control_roles": {"code", "label", "rank", "permissions", "version"},
    "access_control_users": {
        "email", "display_name", "role", "status", "scope", "version",
        "created_at", "updated_at", "migration_generation",
    },
    "access_control_permission_audits": {
        "sequence", "event_id", "request_id", "actor_email", "actor_role",
        "target_email", "action", "before_state", "after_state",
        "before_digest", "after_digest", "reason", "occurred_at",
    },
    "access_control_data_revisions": {"domain", "revision", "source_digest"},
    "access_control_staff_profiles": {
        "user_id", "job_label", "pages", "can_view_cost", "updated_at", "updated_by",
    },
    "access_control_login_identities": {
        "user_id", "provider", "corp_id", "staff_id", "union_id", "bot_enabled", "status", "updated_at", "updated_by",
    },
    "access_control_login_states": {
        "state_hash", "nonce_hash", "source_ip", "created_at", "expires_at", "used_at",
    },
    "access_control_sessions": {
        "token_hash", "user_id", "user_version", "created_at", "expires_at", "revoked_at", "revoke_reason", "ip", "user_agent",
    },
    "access_control_access_events": {
        "id", "user_email", "display_name_snapshot", "staff_id", "event_type", "reason", "page", "store_keys", "ip", "occurred_at",
    },
}
REQUIRED_ACCESS_CONTROL_WRITER_COLUMNS = {
    **REQUIRED_ACCESS_CONTROL_COLUMNS,
    "access_control_write_authority": {
        "id", "status", "authority_epoch", "cutover_id", "migration_verify_run_id",
    },
    "access_control_write_request_receipts": {
        "request_id", "body_sha256", "query_sha256", "method", "path",
        "actor_email", "status", "response_payload",
    },
}
REQUIRED_ACCESS_CONTROL_INDEXES = {
    "access_user_role_status_idx", "access_user_status_time_idx",
    "access_audit_target_time_idx", "access_audit_action_time_idx",
}
ACCESS_CONTROL_ROLE_CONTRACT = [
    ("viewer", 10, ["data.read"]),
    ("analyst", 20, ["data.read", "analytics.read", "ai.query"]),
    ("operator", 30, [
        "data.read", "analytics.read", "ai.query", "operations.write",
        "workflow.execute",
    ]),
    ("admin", 40, [
        "data.read", "analytics.read", "ai.query", "operations.write",
        "workflow.execute", "imports.execute", "settings.write",
        "access_control.manage", "access_control.audit.read",
    ]),
]
ACCESS_CONTROL_READER_TABLE_PRIVILEGES = {
    table: ("SELECT",) for table in REQUIRED_ACCESS_CONTROL_COLUMNS
}
ACCESS_CONTROL_WRITER_TABLE_PRIVILEGES = {
    "access_control_roles": ("SELECT",),
    "access_control_users": ("SELECT", "INSERT", "UPDATE"),
    "access_control_permission_audits": ("SELECT", "INSERT"),
    "access_control_data_revisions": ("SELECT", "UPDATE"),
    "access_control_write_authority": ("SELECT",),
    "access_control_write_request_receipts": ("SELECT", "INSERT", "UPDATE"),
    "access_control_staff_profiles": ("SELECT", "INSERT", "UPDATE"),
    "access_control_login_identities": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "access_control_login_states": ("SELECT", "INSERT", "UPDATE"),
    "access_control_sessions": ("SELECT", "INSERT", "UPDATE"),
    "access_control_access_events": ("SELECT", "INSERT", "UPDATE", "DELETE"),
}
ACCESS_CONTROL_WRITER_AUTO_ID_TABLES = (
    ("access_control_permission_audits", "sequence"),
    ("access_control_access_events", "id"),
)

REQUIRED_SALES_OPTIONS_COLUMNS = {
    "sales_analysis_options": {"id", "platform", "shop", "channel", "first_date", "last_date", "row_count", "entry_json", "entry_digest"},
    "sales_analysis_options_state": {"id", "status", "generation", "directory_digest", "identity_count", "stored_bytes", "source_sales_revision", "reason"},
}
REQUIRED_SUBDIVISION_COLUMNS = {
    "sales_subdivision_labels": {"id", "major_category", "name", "sort_order", "is_deleted", "updated_at"},
    "sales_product_subdivision_overrides": {"product_code", "major_category", "label", "source_name", "updated_at"},
}
REQUIRED_COLUMNS = {
    **REQUIRED_SALES_OPTIONS_COLUMNS,
    **REQUIRED_SUBDIVISION_COLUMNS,
    "sales_order_lines": {
        "business_date",
        "platform_key",
        "channel_key",
        "shop_key",
        "resolved_category",
        "order_identity",
        "is_business_row",
        "is_net_sales_row",
        "is_net_quantity_row",
        "migration_generation",
    },
    "sales_import_batches": {"migration_generation"},
    **REQUIRED_ERP_RUNTIME_COLUMNS,
}
REQUIRED_SALES_INDEXES = {
    "sales_biz_date_idx",
    "sales_excluded_date_idx",
    "sales_platform_shop_date_idx",
    "sales_channel_date_idx",
    "sales_category_date_idx",
    "sales_product_date_idx",
}
REQUIRED_FINANCE_COLUMNS = {
    "finance_import_batches": {
        "id", "status", "raw_file_hash", "content_hash", "scope_key",
        "published_state_token", "migration_generation",
    },
    "finance_months": {"month", "batch_id", "status", "migration_generation"},
    "finance_lines": {
        "month", "section", "metric_key", "subject_name", "scope_key",
        "scope_type", "scope_name", "group_name", "amount_cents", "rate_bps",
        "migration_generation",
    },
    "finance_targets_scoped": {
        "id", "period_type", "period_key", "platform", "shop_name", "category", "version",
    },
    "finance_erp_targets": {"id", "period_type", "period_key", "platform", "shop_name", "sales_target_cents", "version", "created_at", "updated_at", "updated_by"},
    "finance_data_revisions": {"domain", "revision", "source_digest"},
}
REQUIRED_FINANCE_WRITER_COLUMNS = {
    **REQUIRED_FINANCE_COLUMNS,
    "finance_target_deletion_audits": {"audit_id", "target_id", "old_version", "reason"},
    "finance_import_scope_heads": {"scope_key", "state_token", "status", "owner_token", "generation"},
    "finance_import_attempts": {"id", "scope_key", "outcome", "error_code"},
    "finance_import_fingerprints": {"batch_id", "scope_key", "content_hash"},
    "finance_write_authority": {"id", "status", "authority_epoch", "cutover_id"},
    "finance_write_request_receipts": {
        "request_id", "body_sha256", "query_sha256", "status", "response_payload",
    },
}
REQUIRED_FINANCE_INDEXES = {
    "fin_line_scope_idx", "fin_line_metric_idx", "fin_line_subject_idx", "fin_line_shop_idx",
}
REQUIRED_FINANCE_READER_COLLATION = "zh-Hans-CN-x-icu"
FINANCE_MARKER_MIGRATION = "0003_finance_source_revision_guard"
FINANCE_MARKER_TABLE = "finance_source_revision_markers"
FINANCE_MARKER_TRIGGERS = {
    ("finance_erp_targets", "finance_erp_target_revision_required", "finance_source_mark_revision_required", 30, False, False),
    ("finance_lines", "finance_line_revision_required", "finance_source_mark_revision_required", 30, False, False),
    ("finance_months", "finance_month_revision_required", "finance_source_mark_revision_required", 30, False, False),
    ("finance_import_batches", "finance_batch_revision_required", "finance_source_mark_revision_required", 30, False, False),
    (FINANCE_MARKER_TABLE, "finance_source_revision_required", "finance_source_revision_required_at_commit", 5, True, True),
}
FINANCE_MARKER_FUNCTIONS = {"finance_source_mark_revision_required",
    "finance_source_revision_required_at_commit"}
FINANCE_MONOTONIC_MIGRATION = "0004_finance_revision_monotonic"
FINANCE_MONOTONIC_FUNCTION = "finance_revision_monotonic_guard"
FINANCE_MONOTONIC_TRIGGER = ("finance_data_revisions",
    "finance_revision_monotonic", FINANCE_MONOTONIC_FUNCTION, "O", 31, False, False)
NETSHOP_MARKER_MIGRATION = "0003_netshop_source_revision_guard"
NETSHOP_MARKER_TABLE = "netshop_source_revision_markers"
NETSHOP_MARKER_TRIGGERS = {
    ("netshop_rows", "netshop_row_revision_required", "netshop_source_mark_revision_required", "O", 30, False, False),
    ("netshop_import_batches", "netshop_batch_revision_required", "netshop_source_mark_revision_required", "O", 30, False, False),
    (NETSHOP_MARKER_TABLE, "netshop_source_revision_required", "netshop_source_revision_required_at_commit", "O", 5, True, True),
    ("netshop_data_revisions", "netshop_source_revision_monotonic", "netshop_source_revision_monotonic", "O", 31, False, False),
}
NETSHOP_MARKER_FUNCTIONS = {"netshop_source_mark_revision_required": True,
    "netshop_source_revision_required_at_commit": True,
    "netshop_source_revision_monotonic": False}
FINANCE_WRITER_TABLE_PRIVILEGES = {
    "finance_import_batches": ("SELECT", "INSERT", "UPDATE"),
    "finance_months": ("SELECT", "INSERT", "UPDATE"),
    "finance_lines": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "finance_targets_scoped": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "finance_erp_targets": ("SELECT", "INSERT", "UPDATE"),
    "finance_target_deletion_audits": ("SELECT", "INSERT"),
    "finance_import_scope_heads": ("SELECT", "INSERT", "UPDATE"),
    "finance_import_attempts": ("SELECT", "INSERT", "UPDATE"),
    "finance_import_fingerprints": ("SELECT", "INSERT"),
    "finance_data_revisions": ("SELECT", "INSERT", "UPDATE"),
    "finance_write_authority": ("SELECT",),
    "finance_write_request_receipts": ("SELECT", "INSERT", "UPDATE"),
}
FINANCE_WRITER_FORBIDDEN_TABLES = (
    "sales_order_lines",
    "sales_import_batches",
    "sales_data_revisions",
    "sales_write_authority",
    "erp_product_master",
    "erp_combo_items",
    "erp_reference_import_batches_pg",
    "erp_reference_import_scope_heads",
    "erp_reference_write_authority",
    "finance_migration_runs",
)
FINANCE_WRITER_AUTO_ID_TABLES = ("finance_lines", "finance_import_fingerprints")
REQUIRED_NETSHOP_COLUMNS = {
    "netshop_import_batches": {
        "id", "source", "dataset", "platform", "shop_name", "status",
        "raw_file_hash", "content_hash", "scope_key", "published_state_token",
        "migration_generation",
    },
    "netshop_rows": {
        "source_row_key", "last_import_batch_id", "source", "dataset",
        "platform", "shop_name", "business_date", "snapshot_date", "sku_id",
        "spu_id", "transaction_amount_cents", "spend_cents", "migration_generation",
        "numeric_presence_mask", "numeric_presence_null_mask", "numeric_presence_rule",
        "numeric_presence_row_hash", "numeric_presence_batch_id",
    },
    "netshop_promotion_product_daily": {
        "platform", "shop_name", "business_date", "product_id", "spend_cents",
        "net_transaction_amount_cents", "source_batch_id",
    },
    "netshop_promotion_shop_daily": {
        "platform", "shop_name", "business_date", "product_count", "spend_cents",
        "net_transaction_amount_cents", "source_batch_id",
    },
    "netshop_promotion_aggregate_state": {
        "platform", "shop_name", "business_date", "ready", "source_batch_id",
    },
    "netshop_promotion_aggregate_manifest": {"platform", "ready", "data_version"},
    "netshop_product_daily_revisions": {"platform", "data_version"},
    "netshop_product_daily_scope_revisions": {"platform", "shop_name", "data_version"},
    "netshop_promotion_scope_revisions": {"platform", "shop_name", "data_version"},
    "netshop_data_revisions": {"domain", "revision", "source_digest"},
    "netshop_exclusions": {
        "id", "platform", "shop_name", "business_date", "code_type", "code",
        "sales_deduct_cents", "qty_deduct", "uv_deduct", "buyers_deduct",
        "spu_uv_deduct", "spu_buyers_deduct", "ad_spend_deduct_cents",
        "trigger_source", "source_order_refs", "note", "status",
        "draft_id", "created_by", "created_at",
    },
    "netshop_jzt_autopilot_configs": {
        "id", "shop_name", "account_id", "dry_run", "shadow_started_at",
        "enabled", "fused", "fused_at", "fuse_kind", "fuse_reason",
        "fuse_reset_at", "fuse_reset_by", "roi_fuse_window_days",
        "roi_fuse_threshold", "max_total_day_budget_cents",
        "target_margin_bps", "updated_at",
    },
    "netshop_jzt_patrol_runs": {
        "id", "config_id", "patrol_date", "dry_run", "status",
        "mature_roi_payload", "proposals_json", "verification_json",
        "draft_id", "created_at", "completed_at",
    },
    "netshop_jzt_negative_tickets": {
        "id", "config_id", "patrol_run_id", "campaign_id", "adgroup_id",
        "words_json", "reason", "status", "draft_id", "verified_at",
        "created_at",
    },
}
REQUIRED_NETSHOP_WRITER_COLUMNS = {
    **REQUIRED_NETSHOP_COLUMNS,
    "netshop_import_scope_heads": {"scope_key", "state_token", "status", "owner_token", "generation"},
    "netshop_import_attempts": {"id", "scope_key", "outcome", "error_code"},
    "netshop_import_fingerprints": {"batch_id", "scope_key", "content_hash"},
    "netshop_promotion_aggregate_control": {"platform", "maintenance_version", "maintenance_token"},
    "netshop_asset_uploads": {"id", "fingerprint", "status", "owner_generation"},
    "netshop_asset_upload_chunks": {"upload_id", "chunk_index", "object_key", "sha256"},
    "netshop_asset_upload_results": {"upload_id", "result_json"},
    "netshop_write_authority": {"id", "status", "authority_epoch", "cutover_id"},
    "netshop_write_request_receipts": {"request_id", "body_sha256", "query_sha256", "status"},
}
REQUIRED_NETSHOP_INDEXES = {
    "net_scope_date_idx", "net_master_head_idx", "net_batch_page_idx",
}
NETSHOP_WRITER_TABLE_PRIVILEGES = {
    "netshop_import_batches": ("SELECT", "INSERT", "UPDATE"),
    "netshop_rows": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_promotion_product_daily": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_promotion_shop_daily": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_promotion_aggregate_state": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_promotion_aggregate_manifest": ("SELECT", "INSERT", "UPDATE"),
    "netshop_promotion_aggregate_control": ("SELECT", "INSERT", "UPDATE"),
    "netshop_product_daily_revisions": ("SELECT", "INSERT", "UPDATE"),
    "netshop_product_daily_scope_revisions": ("SELECT", "INSERT", "UPDATE"),
    "netshop_promotion_scope_revisions": ("SELECT", "INSERT", "UPDATE"),
    "netshop_data_revisions": ("SELECT", "INSERT", "UPDATE"),
    "netshop_import_scope_heads": ("SELECT", "INSERT", "UPDATE"),
    "netshop_import_attempts": ("SELECT", "INSERT", "UPDATE"),
    "netshop_import_fingerprints": ("SELECT", "INSERT"),
    "netshop_asset_uploads": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_asset_upload_chunks": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_asset_upload_results": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_write_authority": ("SELECT",),
    "netshop_write_request_receipts": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_exclusions": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_jzt_autopilot_configs": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_jzt_patrol_runs": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "netshop_jzt_negative_tickets": ("SELECT", "INSERT", "UPDATE", "DELETE"),
}
NETSHOP_WRITER_AUTO_ID_TABLES = (
    "netshop_rows", "netshop_promotion_product_daily", "netshop_promotion_shop_daily",
    "netshop_promotion_aggregate_state", "netshop_product_daily_scope_revisions",
    "netshop_promotion_scope_revisions", "netshop_import_fingerprints",
    "netshop_asset_upload_chunks",
    "netshop_exclusions", "netshop_jzt_autopilot_configs",
    "netshop_jzt_patrol_runs", "netshop_jzt_negative_tickets",
)
REQUIRED_MARKET_COLUMNS = {
    "market_analysis_options": {"id", "category", "scope", "ranking_dimension", "price_band_filter", "first_date", "last_date", "entry_json", "entry_digest", "search_casefold"},
    "market_analysis_options_state": {"id", "status", "generation", "directory_digest", "identity_count", "stored_bytes", "source_revision", "reason"},
    "market_import_batches": {
        "id", "source_type", "status", "raw_file_hash", "content_hash",
        "scope_json", "published_state_token", "migration_generation",
    },
    "market_ranking_entries": {
        "natural_key", "period_start", "period_end", "category", "scope",
        "price_band_filter", "ranking_dimension", "sku_code", "gmv_cents",
        "last_import_batch_id", "migration_generation",
    },
    "market_master_identities": {
        "category", "scope", "ranking_dimension", "sku_code", "latest_entry_id",
    },
    "market_price_snapshots": {
        "category", "scope", "sku_code", "ranking_dimension", "month",
        "image_content_sha256", "confirmation_status",
        "confirmed_market_price_cents", "migration_generation",
    },
    "market_image_cache": {
        "source_url", "status", "object_key", "content_sha256", "migration_generation",
    },
    "market_annotation_jobs": {
        "id", "category", "prompt_version_id", "status", "migration_generation",
    },
    "market_annotation_items": {
        "id", "job_id", "category", "scope", "sku_code", "ranking_dimension",
        "month", "image_content_sha256", "status", "version", "migration_generation",
    },
    "market_netshop_projection": {
        "projection_revision", "projection_key", "kind", "business_date",
        "sku_id", "spu_id", "transaction_amount_cents",
    },
    "market_netshop_projection_control": {
        "id", "active_revision", "active_total", "syncing_revision",
        "owner_token_hash", "lease_expires_at",
    },
    "market_data_revisions": {"domain", "revision", "source_digest"},
    "market_benchmark_groups": {
        "id", "name", "category", "scope", "ranking_dimension",
        "price_band_filter", "owner_email", "sentinel_enabled",
        "rank_drop_threshold", "price_change_pct_threshold",
        "gmv_change_pct_threshold", "created_at", "updated_at",
    },
    "market_benchmark_members": {
        "id", "group_id", "sku_code", "role", "note", "created_at",
    },
}
REQUIRED_MARKET_WRITER_COLUMNS = {
    **REQUIRED_MARKET_COLUMNS,
    "market_import_scope_heads": {
        "scope_key", "state_token", "status", "owner_token", "generation",
    },
    "market_import_attempts": {"id", "scope_key", "outcome", "error_code"},
    "market_import_fingerprints": {
        "batch_id", "scope_key", "content_hash", "published_state_token",
    },
    "market_write_authority": {
        "id", "status", "authority_epoch", "cutover_id", "migration_verify_run_id",
    },
    "market_write_request_receipts": {
        "request_id", "body_sha256", "query_sha256", "status", "response_payload",
    },
    "market_image_cache_jobs": {"id", "scope_key", "status", "lease_epoch"},
    "market_image_cache_job_items": {"job_id", "source_url", "status"},
    "market_image_cache_claims": {
        "source_url", "job_id", "claim_token_hash", "job_epoch", "lease_expires_at",
    },
    "market_annotation_commit_receipts": {
        "id", "job_item_id", "idempotency_key", "request_digest",
    },
}
REQUIRED_MARKET_INDEXES = {
    "mkt_entry_period_idx", "mkt_entry_category_idx", "mkt_entry_identity_idx",
    "mkt_facet_scope_idx", "mkt_facet_dimension_idx",
    "mkt_facet_operation_idx", "mkt_facet_subcategory_idx",
}
MARKET_WRITER_TABLE_PRIVILEGES = {
    "market_analysis_options": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_analysis_options_state": ("SELECT", "UPDATE"),
    "market_import_batches": ("SELECT", "INSERT", "UPDATE"),
    "market_ranking_entries": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_master_identities": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_sku_gmv_totals": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_price_snapshots": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_data_revisions": ("SELECT", "INSERT", "UPDATE"),
    "market_import_scope_heads": ("SELECT", "INSERT", "UPDATE"),
    "market_import_attempts": ("SELECT", "INSERT", "UPDATE"),
    "market_import_fingerprints": ("SELECT", "INSERT"),
    "market_write_authority": ("SELECT",),
    "market_write_request_receipts": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_image_cache": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_image_cache_jobs": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_image_cache_job_items": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_image_cache_claims": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_price_band_versions": ("SELECT", "INSERT", "UPDATE"),
    "market_price_band_items": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_master_mapping_rules": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_subcategory_taxonomy": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_brand_suggestions": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_brand_recognition_jobs": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_brand_seeds": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_download_configs": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_download_tasks": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_master_audit_logs": ("SELECT", "INSERT"),
    "market_annotation_prompt_versions": ("SELECT", "INSERT", "UPDATE"),
    "market_annotation_jobs": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_annotation_items": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_sku_annotations": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_annotation_commit_receipts": ("SELECT", "INSERT"),
    "market_annotation_validation_samples": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_annotation_validation_runs": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_annotation_validation_results": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_annotation_prompt_audits": ("SELECT", "INSERT"),
    "market_annotation_local_agents": ("SELECT", "INSERT", "UPDATE"),
    "market_annotation_concurrency_settings": ("SELECT", "INSERT", "UPDATE"),
    "market_annotation_cloud_runs": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_netshop_projection": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_netshop_projection_control": ("SELECT", "INSERT", "UPDATE"),
    "market_benchmark_groups": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "market_benchmark_members": ("SELECT", "INSERT", "UPDATE", "DELETE"),
}
MARKET_WRITER_AUTO_ID_TABLES = (
    "market_analysis_options",
    "market_ranking_entries", "market_master_identities", "market_import_fingerprints",
    "market_image_cache_job_items", "market_annotation_concurrency_settings",
    "market_netshop_projection",
    "market_benchmark_groups", "market_benchmark_members",
)
REQUIRED_PRODUCTS_COLUMNS = {
    "sales_order_lines": {"business_date", "product_code", "platform", "shop_name"},
    "sales_import_batches": {"id", "status", "completed_at"},
    **REQUIRED_ERP_RUNTIME_COLUMNS,
    "product_shipping_rate_import_batches": {
        "id", "status", "raw_file_hash", "content_hash", "scope_key",
        "published_state_token", "migration_generation",
    },
    "product_shipping_rates": {
        "product_code", "shipping_rate", "last_import_batch_id", "migration_generation",
    },
    "product_data_revisions": {"domain", "revision", "source_digest"},
    "product_inventory_projection": {
        "projection_revision", "product_code", "available_quantity",
        "known_stock_value_cents", "priced_available_quantity", "source_batch_id",
    },
    "product_inventory_projection_control": {
        "id", "active_revision", "active_total", "active_source_batch_id",
        "active_snapshot_date", "syncing_revision", "owner_token_hash", "lease_expires_at",
    },
}
REQUIRED_PRODUCTS_WRITER_COLUMNS = {
    **{
        table: columns
        for table, columns in REQUIRED_PRODUCTS_COLUMNS.items()
        if table.startswith("product_")
    },
    "product_import_scope_heads": {
        "scope_key", "state_token", "status", "owner_token", "generation",
    },
    "product_import_attempts": {"id", "scope_key", "outcome", "error_code"},
    "product_import_fingerprints": {
        "batch_id", "scope_key", "content_hash", "published_state_token",
    },
    "product_write_authority": {
        "id", "status", "authority_epoch", "cutover_id", "migration_verify_run_id",
    },
    "product_write_request_receipts": {
        "request_id", "body_sha256", "query_sha256", "status", "response_payload",
    },
    "product_raw_upload_sessions": {
        "id", "fingerprint", "actor_email", "status", "owner_token",
        "owner_generation", "result_batch_id", "expires_at",
    },
    "product_raw_upload_chunks": {
        "session_id", "chunk_index", "object_key", "sha256", "payload",
    },
}
REQUIRED_PRODUCTS_READER_INDEXES = {
    "prod_rate_batch_created_idx", "prod_rate_batch_status_idx", "prod_inventory_projection_idx",
}
REQUIRED_PRODUCTS_WRITER_INDEXES = REQUIRED_PRODUCTS_READER_INDEXES | {
    "prod_attempt_scope_idx", "prod_upload_fingerprint_idx",
    "prod_upload_expiry_idx", "prod_raw_chunk_order_idx",
}
PRODUCTS_WRITER_TABLE_PRIVILEGES = {
    "product_shipping_rate_import_batches": ("SELECT", "INSERT", "UPDATE"),
    "product_shipping_rates": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "product_import_scope_heads": ("SELECT", "UPDATE"),
    "product_import_attempts": ("SELECT", "INSERT", "UPDATE"),
    "product_import_fingerprints": ("SELECT", "INSERT", "UPDATE"),
    "product_data_revisions": ("SELECT", "UPDATE"),
    "product_write_authority": ("SELECT",),
    "product_write_request_receipts": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "product_inventory_projection": ("SELECT", "INSERT", "DELETE"),
    "product_inventory_projection_control": ("SELECT", "UPDATE"),
    "product_raw_upload_sessions": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "product_raw_upload_chunks": ("SELECT", "INSERT", "UPDATE", "DELETE"),
}
PRODUCTS_WRITER_AUTO_ID_TABLES = (
    "product_import_fingerprints", "product_inventory_projection", "product_raw_upload_chunks",
)
REQUIRED_JD_INVENTORY_READER_COLUMNS = {
    "inventory_jd_logistics_deliveries": {"id", "idempotency_key", "business_date", "department_ids", "status", "owner_token", "risk_count", "displayed_count", "risk_snapshot", "scope_snapshot", "run_metadata", "message_text", "message_hash", "config_digest", "source_digest", "scope_digest", "target_digest", "receipt_hash", "error_code", "actor", "created_at", "updated_at", "sent_at"},
    "inventory_jd_logistics_departments": {"id", "name", "business_unit_code", "store_keys", "capabilities", "logistics_enabled", "monitor_enabled", "push_enabled", "stockout_threshold_days", "replenishment_cycle_days", "warehouse_preferences", "product_order", "unmonitored_product_codes", "revision", "updated_by", "updated_at"},
    "inventory_jd_logistics_scopes": {"id", "department_id", "source_kind", "revision", "owner_token", "updated_at"},
    "inventory_jd_logistics_batches": {"id", "department_id", "source_kind", "range_start", "range_end", "warehouse_code", "warehouse_key", "raw_file_hash", "content_hash", "file_name", "row_count", "status", "reference_batch_id", "scope_revision", "origin", "store_key", "identity_evidence", "collector_evidence", "collected_at", "source_as_of", "actor", "created_at"},
    "inventory_jd_logistics_facts": {"id", "department_id", "batch_id", "source_kind", "business_date", "warehouse_code", "warehouse_key", "goods_code", "goods_code_kind", "document_no", "row_hash", "occurrence", "data"},
    "inventory_jd_logistics_mappings": {"id", "department_id", "goods_code", "goods_code_kind", "erp_goods_code", "erp_goods_name", "status", "note", "revision", "updated_by", "updated_at"},
    "inventory_jd_logistics_manual_states": {"id", "department_id", "document_no", "goods_code", "transfer_status", "erp_document_no", "note", "flow_revision", "revision", "updated_by", "updated_at"},
}
REQUIRED_TMALL_INVENTORY_READER_COLUMNS = {
    'inventory_tmall_warehouse_scopes': {'owner_token', 'owner', 'updated_at', 'revision', 'latest_snapshot_date'},
    'inventory_tmall_warehouse_batches': {'status', 'warehouse_membership', 'owner', 'raw_file_hash', 'scope_revision', 'source_as_of', 'collector_evidence', 'created_at', 'file_name', 'reference_batch_id', 'content_hash', 'row_count', 'snapshot_date', 'source_url', 'actor', 'source_date', 'id', 'collected_at'},
    'inventory_tmall_warehouse_facts': {'goods_id', 'good_occupied_quantity', 'owner', 'sales_30d_quantity', 'goods_name', 'purchase_in_transit_quantity', 'sales_7d_quantity', 'source_attributes', 'warehouse_key', 'region', 'transfer_in_transit_quantity', 'sales_occupied_quantity', 'snapshot_date', 'defective_quantity', 'on_hand_quantity', 'source_row_number', 'good_available_quantity', 'warehouse', 'warehouse_code', 'available_quantity', 'goods_code', 'id', 'brand', 'batch_id'},
}
# BI consumes the established inventory overview, not JD logistics facts.
REQUIRED_BI_INVENTORY_COLUMNS = {
    "inventory_guangdong_monitor_items": {"product_code", "active", "notes", "lead_days_override", "buffer_days_override", "operator_name_override", "buyer_override", "risk_override", "risk_reason_override", "updated_by", "updated_at"},
    "inventory_guangdong_supplier_cycles": {"supplier", "lead_days", "buffer_days", "updated_by", "updated_at"},
    "sales_order_lines": {"business_date", "product_code", "platform", "shop_name"},
    "sales_import_batches": {"id", "status", "completed_at"},
    **REQUIRED_ERP_RUNTIME_COLUMNS,
    "inventory_import_batches": {
        "id", "dataset", "status", "snapshot_date", "completed_at", "row_count",
        "published_state_token", "migration_generation",
    },
    "inventory_stock_lines": {
        "batch_id", "row_key", "snapshot_date", "warehouse", "product_code",
        "available_quantity", "unit_cost_cents", "migration_generation", "stock_in_quantity",
    },
    "inventory_age_lines": {
        "batch_id", "row_key", "snapshot_date", "warehouse", "product_code",
        "available_quantity", "inventory_age_days", "stock_value_cents",
        "migration_generation",
    },
    "inventory_data_revisions": {"domain", "revision", "source_digest"},
    "replenishment_plan_items": {
        "id", "source_batch_id", "product_code", "warehouse", "planned_quantity",
        "status", "migration_generation", "brand", "category", "supplier", "buyer",
        "operator_name", "department", "plan_type", "order_date",
        "expected_arrival_date", "requires_inspection", "current_stock_quantity",
        "sales_30d_quantity", "notes", "guangdong_health",
    },
    "inventory_operating_settings": {
        "id", "target_days", "critical_days", "slow_days", "stagnant_days",
        "auto_replenishment", "inventory_alert", "allow_negative_inventory",
        "warehouse_mapping_json", "warehouse_mapping_updated_by",
        "warehouse_mapping_updated_at",
        "guangdong_category_rules_json", "guangdong_category_rules_updated_by",
        "guangdong_category_rules_updated_at",
    },
}
REQUIRED_INVENTORY_COLUMNS = {
    **REQUIRED_BI_INVENTORY_COLUMNS,
    **REQUIRED_JD_INVENTORY_READER_COLUMNS,
    **REQUIRED_TMALL_INVENTORY_READER_COLUMNS,
    "inventory_bulk_holds": {
        "id", "warehouse_type", "shop_name", "sku_code", "product_code",
        "hold_reason", "note", "active", "created_by", "created_at",
        "released_at", "relock_exempt",
    },
    "inventory_arrival_segments": {
        "id", "warehouse", "product_code", "segment_start", "segment_end", "start_batch_id",
        "end_batch_id", "opening_quantity", "closing_quantity", "outbound_quantity",
        "raw_quantity", "received_quantity", "status", "computed_at",
    },
    "replenishment_plan_arrival_allocations": {
        "id", "plan_id", "product_code", "source", "source_key", "arrival_date", "quantity",
        "basis", "uncertain", "doubts", "computed_at",
    },
    "replenishment_plan_arrival_overrides": {
        "id", "plan_id", "kind", "active", "received_quantity", "through_date",
        "recognized_quantity", "manual_quantity", "manual_through_date",
        "planned_quantity", "cancelled_quantity", "previous_received", "previous_status",
        "next_status", "reason", "actor", "created_at", "ledger",
    },
    "inventory_arrival_states": {
        "id", "warehouse", "product_code", "status", "rule_version", "plans_digest", "plan_ids",
        "override_ids", "source_token",
        "covered_through", "sales_as_of", "error_code", "computed_at",
    },
    "replenishment_plan_events": {
        "id", "plan_id", "action", "actor", "from_status", "to_status", "planned_before",
        "planned_after", "received_quantity", "reason", "detail", "created_at",
    },
    "replenishment_plan_baselines": {
        "plan_id", "lead_days", "lead_source", "lead_set_at", "due_date", "due_source",
        "grace_until", "recorded_at",
    },
    "replenishment_submissions": {
        "id", "source_key", "content_sha256", "confirmed_by", "confirmer_name", "status", "step",
        "group_delivery_id", "group_status", "error", "detail", "lease_owner", "lease_until",
        "created_at", "updated_at",
    },
    "replenishment_approvals": {
        "id", "submission_id", "sequence", "main_plan_id", "mode", "status", "replaces_id",
        "snapshot", "snapshot_sha256", "image_sha256", "progress", "execution_id",
        "approval_url", "declared_by", "approval_status", "approval_checked_at",
        "launch_started_at", "launched_at", "reject_notified_at", "purchase_notice_delivery_id",
        "error", "created_at", "updated_at",
    },
    "replenishment_approval_items": {
        "id", "approval_id", "plan_id", "position", "record_id", "record_no", "active",
    },
}
REQUIRED_INVENTORY_WRITER_COLUMNS = {
    "inventory_tmall_warehouse_audits": {"id", "owner", "batch_id", "actor", "status", "result", "created_at"},
    "inventory_jd_logistics_audits": {"id", "department_id", "operation", "object_key", "actor", "before", "after", "created_at"},
    "inventory_guangdong_monitor_audits": {"id", "action", "source", "raw_hash", "content_hash", "actor", "status", "result", "created_at"},
    **REQUIRED_INVENTORY_COLUMNS,
    "inventory_import_scope_heads": {
        "dataset", "scope_key", "state_token", "status", "owner_token", "generation",
    },
    "inventory_import_attempts": {
        "id", "dataset", "scope_key", "row_count", "excluded_count", "outcome",
        "error_code", "metadata",
    },
    "inventory_import_fingerprints": {
        "dataset", "batch_id", "scope_key", "content_hash", "published_state_token",
    },
    "inventory_write_authority": {
        "id", "status", "authority_epoch", "cutover_id", "migration_verify_run_id",
    },
    "inventory_write_request_receipts": {
        "request_id", "body_sha256", "query_sha256", "status", "response_payload",
    },
    "inventory_raw_upload_sessions": {
        "id", "fingerprint", "dataset", "actor_email", "status", "owner_token",
        "owner_generation", "result_batch_id", "expires_at",
    },
    "inventory_raw_upload_chunks": {
        "session_id", "chunk_index", "object_key", "sha256", "payload",
    },
    "inventory_replenishment_group_deliveries": {
        "id", "idempotency_key", "plan_ids", "target_group_name", "robot_name",
        "message_sha256", "message_text", "status", "provider_receipt",
        "error_code", "claimed_by", "created_at", "updated_at", "delivered_at",
    },
}
REQUIRED_BI_INVENTORY_INDEXES = {
    "inv_batch_scope_idx", "inv_batch_created_idx", "inv_stock_lookup_idx",
    "inv_stock_product_idx", "inv_age_lookup_idx", "inv_age_product_idx",
    "inv_plan_status_idx",
}
REQUIRED_INVENTORY_READER_INDEXES = REQUIRED_BI_INVENTORY_INDEXES | {
    "inv_jdl_delivery_guard_idx", "inv_jdl_batch_idx",
    "inv_jdl_fact_scope_idx", "inv_jdl_fact_doc_idx",
    "inv_tmw_batch_scope_idx", "inv_tmw_fact_scope_idx",
}
REQUIRED_INVENTORY_WRITER_INDEXES = REQUIRED_INVENTORY_READER_INDEXES | {
    "inv_attempt_scope_idx", "inv_upload_fingerprint_idx", "inv_upload_expiry_idx",
    "inv_raw_chunk_order_idx", "inv_group_delivery_time_idx",
    "inv_group_delivery_status_idx",
}
INVENTORY_WRITER_TABLE_PRIVILEGES = {
    "inventory_tmall_warehouse_scopes": ('SELECT', 'INSERT', 'UPDATE'),
    "inventory_tmall_warehouse_batches": ('SELECT', 'INSERT'),
    "inventory_tmall_warehouse_facts": ('SELECT', 'INSERT', 'DELETE'),
    "inventory_tmall_warehouse_audits": ('SELECT', 'INSERT'),

    "inventory_jd_logistics_deliveries": ("SELECT", "INSERT", "UPDATE"),
    "inventory_jd_logistics_departments": ("SELECT", "INSERT", "UPDATE"),
    "inventory_jd_logistics_scopes": ("SELECT", "INSERT", "UPDATE"),
    "inventory_jd_logistics_batches": ("SELECT", "INSERT"),
    "inventory_jd_logistics_facts": ("SELECT", "INSERT", "DELETE"),
    "inventory_jd_logistics_mappings": ("SELECT", "INSERT", "UPDATE"),
    "inventory_jd_logistics_manual_states": ("SELECT", "INSERT", "UPDATE"),
    "inventory_jd_logistics_audits": ("SELECT", "INSERT"),
    "inventory_guangdong_monitor_items": ("SELECT", "INSERT", "UPDATE"),
    "inventory_guangdong_supplier_cycles": ("SELECT", "INSERT", "UPDATE"),
    "inventory_guangdong_monitor_audits": ("SELECT", "INSERT"),
    "sales_order_lines": ("SELECT",),
    "sales_import_batches": ("SELECT",),
    "sales_data_revisions": ("SELECT",),
    "erp_product_master": ("SELECT",),
    "erp_combo_items": ("SELECT",),
    "erp_reference_import_batches_pg": ("SELECT",),
    "erp_reference_import_scope_heads": ("SELECT",),
    "erp_reference_write_authority": ("SELECT",),
    "inventory_import_batches": ("SELECT", "INSERT", "UPDATE"),
    "inventory_stock_lines": ("SELECT", "INSERT", "DELETE"),
    "inventory_age_lines": ("SELECT", "INSERT", "DELETE"),
    "inventory_import_scope_heads": ("SELECT", "UPDATE"),
    "inventory_import_attempts": ("SELECT", "INSERT", "UPDATE"),
    "inventory_import_fingerprints": ("SELECT", "INSERT"),
    "inventory_data_revisions": ("SELECT", "UPDATE"),
    "inventory_write_authority": ("SELECT",),
    "inventory_write_request_receipts": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "inventory_raw_upload_sessions": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "inventory_raw_upload_chunks": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "replenishment_plan_items": ("SELECT", "INSERT", "UPDATE"),
    "inventory_replenishment_group_deliveries": ("SELECT", "INSERT", "UPDATE"),
    "inventory_operating_settings": ("SELECT", "UPDATE"),
    "inventory_bulk_holds": ("SELECT", "INSERT", "UPDATE"),
    "inventory_arrival_segments": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "replenishment_plan_arrival_allocations": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "replenishment_plan_arrival_overrides": ("SELECT", "INSERT", "UPDATE"),
    "inventory_arrival_states": ("SELECT", "INSERT", "UPDATE"),
    "replenishment_plan_events": ("SELECT", "INSERT"),
    "replenishment_plan_baselines": ("SELECT", "INSERT"),
    "replenishment_submissions": ("SELECT", "INSERT", "UPDATE"),
    "replenishment_approvals": ("SELECT", "INSERT", "UPDATE"),
    "replenishment_approval_items": ("SELECT", "INSERT", "UPDATE"),
}
INVENTORY_WRITER_AUTO_ID_TABLES = (
    "inventory_tmall_warehouse_facts",
    "inventory_stock_lines", "inventory_age_lines", "inventory_import_fingerprints",
    "inventory_raw_upload_chunks",
    "inventory_bulk_holds",
    "inventory_arrival_segments", "replenishment_plan_arrival_allocations",
    "replenishment_plan_arrival_overrides", "inventory_arrival_states",
    "replenishment_plan_events",
    "replenishment_approvals", "replenishment_approval_items",
)
REQUIRED_WORKFLOW_COLUMNS = {
    "workflow_data_revisions": {"domain", "revision", "source_digest"},
    "workflow_write_authority": {
        "id", "status", "authority_epoch", "cutover_id", "migration_verify_run_id",
    },
    "workflow_operations_write_authority": {
        "id", "status", "authority_epoch", "cutover_id", "migration_verify_run_id",
    },
    "workflow_tasks": {
        "id", "title", "work_content", "category", "owner", "shop_name",
        "start_date", "due_date", "status", "priority", "version", "created_by",
        "updated_by", "created_at", "updated_at", "deleted_at", "deleted_by",
    },
    "workflow_task_comments": {"id", "task_id", "content", "created_by", "created_at"},
    "workflow_task_activity_logs": {"id", "task_id", "action", "summary", "metadata", "actor_email", "created_at"},
    "workflow_task_reminders": {"id", "task_id", "remind_at", "note", "status", "created_by", "updated_at"},
    "workflow_task_templates": {"id", "name", "title", "active", "version", "created_by", "updated_by", "updated_at"},
    "workflow_task_entity_links": {"id", "task_id", "entity_type", "entity_id", "label", "url", "created_by"},
    "workflow_task_attachments": {"id", "task_id", "file_name", "mime_type", "size_bytes", "sha256", "object_key", "created_by"},
    "workflow_operation_records": {
        "id", "record_type", "title", "status", "priority", "platform", "channel",
        "shop_name", "occurred_at", "version", "created_by", "updated_by", "deleted_at",
    },
    "workflow_operation_activities": {"id", "record_id", "action", "actor_email", "actor_role", "from_version", "to_version", "detail"},
    "workflow_shop_followup_checks": {"id", "store_key", "run_date", "data_date", "complete", "result"},
    "workflow_shop_followup_issues": {
        "id", "store_key", "kind", "object_key", "status", "suppressing", "first_found_date", "last_data_date",
        "clear_streak", "evidence", "first_evidence", "timeline", "version",
    },
    "workflow_shop_followup_notices": {"id", "item_key", "attempt", "run_id", "issue_id", "purpose", "status", "check_date"},
    "workflow_new_product_projects": {
        "id", "product_name", "supplier_name", "brand", "category",
        "erp_product_code", "sku_code", "spu_code", "proposed_date", "owner", "shop_plan",
        "target_launch_date", "lifecycle_status", "priority", "source_ref", "version",
        "created_at", "updated_at", "deleted_at",
    },
    "workflow_new_product_targets": {
        "id", "project_id", "platform", "shop_name", "channel", "listing_sku", "status",
    },
    "workflow_new_product_stages": {
        "id", "project_id", "stage_key", "status", "owner", "planned_due_date",
        "completed_at", "blocker", "evidence_url", "version",
    },
    "workflow_new_product_activities": {
        "id", "project_id", "action", "actor_email", "actor_role", "from_version",
        "to_version", "stage_key", "changed_fields", "created_at",
    },
    "workflow_new_product_lines": {
        "id", "name", "match_terms", "product_image_url", "monitoring_start_date",
        "product_image_file_name", "product_image_mime_type", "product_image_size_bytes",
        "product_image_sha256", "product_image_bytes",
        "weekly_unit_target", "weekly_sales_target_cents", "active", "version",
        "created_at", "updated_at", "deleted_at",
    },
    "workflow_new_product_line_codes": {
        "id", "product_line_id", "product_code", "product_name", "source",
        "source_batch_id", "active", "created_at", "updated_at",
    },
    "workflow_new_product_weekly_report_config": {
        "id", "enabled", "target_group_name", "robot_name", "send_weekday",
        "send_local_time", "version", "updated_at",
    },
    "workflow_new_product_weekly_deliveries": {
        "id", "week_start", "week_end", "target_group_name", "robot_name",
        "idempotency_key", "report_sha256", "data_cutoff_date", "status",
        "attempt_count", "provider_receipt", "error_code", "created_at", "updated_at",
    },
    "sales_order_lines": {
        "product_code", "business_date", "quantity", "allocated_amount_cents",
        "gross_profit_cents", "is_business_row", "is_net_sales_row", "is_net_quantity_row",
    },
    "sales_import_batches": {"id", "status", "file_name", "completed_at"},
    "erp_product_master": {"product_code", "product_name", "last_import_batch_id"},
}
REQUIRED_WORKFLOW_WRITER_COLUMNS = {
    **REQUIRED_WORKFLOW_COLUMNS,
    "workflow_write_request_receipts": {
        "request_id", "body_sha256", "query_sha256", "method", "path", "actor_email",
        "status", "claim_token", "response_status", "response_payload", "expires_at",
    },
    "workflow_attachment_cleanup_queue": {"object_key", "attempts", "last_error", "enqueued_at", "updated_at"},
}
REQUIRED_WORKFLOW_INDEXES = {
    "workflow_np_status_due_idx", "workflow_np_supplier_idx", "workflow_np_updated_idx",
    "workflow_np_target_shop_idx", "workflow_np_stage_state_idx", "workflow_np_activity_idx",
    "workflow_npl_active_start_idx", "workflow_npl_updated_idx", "workflow_npl_code_line_idx",
    "workflow_npl_active_name_uq", "workflow_npl_code_batch_idx", "workflow_npl_delivery_week_idx", "workflow_npl_delivery_time_idx",
    "workflow_followup_check_uq", "workflow_followup_active_uq", "workflow_followup_status_idx",
    "workflow_followup_notice_uq", "workflow_followup_run_idx",
    "workflow_task_status_idx", "workflow_task_deleted_idx", "workflow_task_updated_idx",
    "workflow_task_comment_idx", "workflow_task_activity_idx", "workflow_task_reminder_idx",
    "workflow_template_active_idx", "workflow_task_link_idx", "workflow_task_link_uq",
    "workflow_task_attach_idx", "workflow_ops_type_time_idx", "workflow_ops_shop_time_idx",
    "workflow_ops_updated_idx", "workflow_ops_activity_idx", "workflow_attach_cleanup_idx",
}
WORKFLOW_WRITER_TABLE_PRIVILEGES = {
    "workflow_data_revisions": ("SELECT", "UPDATE"),
    "workflow_write_authority": ("SELECT",),
    "workflow_operations_write_authority": ("SELECT",),
    "workflow_write_request_receipts": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "workflow_new_product_projects": ("SELECT", "INSERT", "UPDATE"),
    "workflow_new_product_targets": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "workflow_new_product_stages": ("SELECT", "INSERT", "UPDATE"),
    "workflow_new_product_activities": ("SELECT", "INSERT"),
    "workflow_new_product_lines": ("SELECT", "INSERT", "UPDATE"),
    "workflow_new_product_line_codes": ("SELECT", "INSERT", "UPDATE"),
    "workflow_new_product_weekly_report_config": ("SELECT", "UPDATE"),
    "workflow_new_product_weekly_deliveries": ("SELECT", "INSERT", "UPDATE"),
    "workflow_tasks": ("SELECT", "INSERT", "UPDATE"),
    "workflow_task_comments": ("SELECT", "INSERT"),
    "workflow_task_activity_logs": ("SELECT", "INSERT"),
    "workflow_task_reminders": ("SELECT", "INSERT", "UPDATE"),
    "workflow_task_templates": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "workflow_task_entity_links": ("SELECT", "INSERT", "DELETE"),
    "workflow_task_attachments": ("SELECT", "INSERT", "DELETE"),
    "workflow_attachment_cleanup_queue": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "workflow_operation_records": ("SELECT", "INSERT", "UPDATE"),
    "workflow_operation_activities": ("SELECT", "INSERT"),
    "workflow_shop_followup_checks": ("SELECT", "INSERT", "UPDATE"),
    "workflow_shop_followup_issues": ("SELECT", "INSERT", "UPDATE"),
    "workflow_shop_followup_notices": ("SELECT", "INSERT", "UPDATE"),
    "sales_order_lines": ("SELECT",),
    "sales_import_batches": ("SELECT",),
    "erp_product_master": ("SELECT",),
    # 2026-12-03 jd-logistics task-queue unit (方案 B): the writer claims/
    # heartbeats/reports autoimport tasks into these three tables.
    # automation_modules deliberately gets SELECT only -- the writer never
    # inserts/updates module registry rows (docs/jd-logistics-task-queue-20261203/方案.md
    # "不写 automation_modules 行").
    "automation_logical_runs": ("SELECT", "INSERT", "UPDATE"),
    "automation_attempts": ("SELECT", "INSERT", "UPDATE"),
    "automation_module_results": ("SELECT", "INSERT", "UPDATE"),
    "automation_modules": ("SELECT",),
}
# These four tables are the only ones in WORKFLOW_WRITER_TABLE_PRIVILEGES whose
# grant is issued by a *separate*, later operator action (ProvisionRoles) than
# the ordinary structure release that adds this unit's code
# (docs/jd-logistics-task-queue-20261203/授权下发步骤.md). Until that one-time
# step runs, the writer role has none of these four tables' privileges at all
# -- that is the reviewed "before" state, not a misconfiguration -- so
# _validate_workflow_writer_permissions tolerates exactly two states for this
# subset (see that function): the historical owner-only "before" state (no
# privilege at all) or the fully-provisioned "after" state (exactly this
# dict's entries). Every other table in WORKFLOW_WRITER_TABLE_PRIVILEGES is
# unaffected and keeps the single-state missing/excessive check unchanged.
WORKFLOW_WRITER_CONDITIONAL_AUTOIMPORT_TABLES = (
    "automation_logical_runs", "automation_attempts",
    "automation_module_results", "automation_modules",
)
# Only automation_module_results has a BigAutoField id; the other three key on
# UUID or CharField (see backend/workflow/automation_models.py), matching the
# "Only this table has a BigAutoField" comment in tools/workflow_automation_catalog.py.
WORKFLOW_WRITER_AUTO_ID_TABLES = ("automation_module_results",)
# The sequence backing automation_module_results.id; USAGE is part of the same
# conditional "after" state as the table grants above -- absent entirely
# before ProvisionRoles runs, granted exactly once it has.
WORKFLOW_WRITER_CONDITIONAL_AUTO_ID_TABLES = ("automation_module_results",)
REQUIRED_CUSTOMER_SERVICE_COLUMNS = {
    "customer_service_import_batches": {
        "id", "shop_name", "status", "raw_file_hash", "import_hash", "content_hash",
        "identity_set_hash", "scope_key", "published_state_token", "conversation_count",
        "migration_generation", "created_at", "completed_at",
    },
    "customer_service_conversations": {
        "id", "conversation_key", "first_import_batch_id", "last_import_batch_id",
        "shop_name", "consulted_at", "agent", "product_sku", "messages", "match_status",
        "robot_scope", "problem_type", "conversion_status", "version", "migration_generation",
        "updated_at",
    },
    "customer_service_data_revisions": {"domain", "revision", "source_digest"},
    "customer_service_shop_settings": {
        "id", "shop_name", "attribution_days", "conversion_days",
        "slow_response_secs", "busy_per_agent_threshold",
        "welcome_strip_patterns", "updated_by", "updated_at",
    },
    "customer_service_agent_groups": {
        "id", "shop_name", "agent_name", "group_type", "active",
        "updated_by", "updated_at",
    },
    "customer_service_customer_exclusions": {
        "id", "shop_name", "customer_id", "customer_alias",
        "reason", "note", "created_by", "created_at",
    },
}
REQUIRED_CUSTOMER_SERVICE_WRITER_COLUMNS = {
    **REQUIRED_CUSTOMER_SERVICE_COLUMNS,
    "customer_service_deletion_audits": {
        "audit_id", "conversation_id", "conversation_key", "actor", "old_version",
        "expected_version", "reason", "deleted_at", "migration_generation",
    },
    "customer_service_import_scope_heads": {
        "scope_key", "shop_name", "state_token", "status", "owner_token", "generation",
        "current_batch_id",
    },
    "customer_service_import_fingerprints": {
        "id", "domain", "batch_id", "scope_key", "scope_json", "import_hash",
        "raw_file_hash", "content_hash", "row_count", "outcome", "published_state_token",
        "migration_generation",
    },
    "customer_service_import_attempts": {
        "id", "domain", "batch_id", "scope_key", "scope_json", "raw_file_hash",
        "content_hash", "row_count", "outcome", "error_code", "migration_generation",
    },
    "customer_service_write_authority": {
        "id", "status", "authority_epoch", "cutover_id", "migration_verify_run_id",
    },
    "customer_service_write_request_receipts": {
        "request_id", "actor_email", "method", "path", "body_sha256", "query_sha256",
        "status", "claim_token", "response_status", "response_payload", "expires_at",
    },
    "customer_service_raw_upload_sessions": {
        "id", "fingerprint", "kind", "actor_email", "file_name", "file_size_bytes",
        "chunk_size_bytes", "chunk_count", "received_chunk_count", "received_bytes",
        "status", "owner_token", "owner_generation", "result_payload", "expires_at",
    },
    "customer_service_raw_upload_chunks": {
        "id", "session_id", "chunk_index", "size_bytes", "sha256", "payload",
    },
}
REQUIRED_CUSTOMER_SERVICE_READER_INDEXES = {
    "cs_batch_created_idx", "cs_batch_shop_idx", "cs_conversation_date_idx",
    "cs_conversation_filter_idx", "cs_conversation_batch_idx",
}
REQUIRED_CUSTOMER_SERVICE_WRITER_INDEXES = REQUIRED_CUSTOMER_SERVICE_READER_INDEXES | {
    "cs_attempt_scope_idx", "cs_attempt_raw_idx", "cs_upload_fingerprint_idx",
    "cs_upload_expiry_idx", "cs_upload_chunk_idx",
}
CUSTOMER_SERVICE_WRITER_TABLE_PRIVILEGES = {
    "customer_service_import_batches": ("SELECT", "INSERT", "UPDATE"),
    "customer_service_conversations": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "customer_service_deletion_audits": ("SELECT", "INSERT"),
    "customer_service_import_scope_heads": ("SELECT", "INSERT", "UPDATE"),
    "customer_service_import_fingerprints": ("SELECT", "INSERT"),
    "customer_service_import_attempts": ("SELECT", "INSERT", "UPDATE"),
    "customer_service_data_revisions": ("SELECT", "UPDATE"),
    "customer_service_write_authority": ("SELECT",),
    "customer_service_write_request_receipts": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "customer_service_raw_upload_sessions": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "customer_service_raw_upload_chunks": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "customer_service_shop_settings": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "customer_service_agent_groups": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "customer_service_customer_exclusions": ("SELECT", "INSERT", "UPDATE", "DELETE"),
}
CUSTOMER_SERVICE_WRITER_AUTO_ID_TABLES = (
    "customer_service_conversations", "customer_service_import_fingerprints",
    "customer_service_raw_upload_chunks",
    "customer_service_shop_settings", "customer_service_agent_groups",
    "customer_service_customer_exclusions",
)
REQUIRED_ERP_REFERENCE_COLUMNS = {
    **REQUIRED_ERP_RUNTIME_COLUMNS,
    "erp_product_cost_history": {
        "id", "product_code", "effective_from", "effective_to",
        "unit_cost_cents", "cost_currency", "source_kind",
        "source_ref", "created_by", "created_at",
    },
}
REQUIRED_ERP_REFERENCE_WRITER_COLUMNS = {
    **REQUIRED_ERP_REFERENCE_COLUMNS,
    "erp_reference_import_fingerprints": {
        "id", "batch_id", "source_key", "scope_key", "scope_json", "import_hash",
        "raw_file_hash", "content_hash", "row_count", "published_state_token",
        "outcome", "migration_generation",
    },
    "erp_reference_import_attempts": {
        "id", "batch_id", "source_key", "scope_key", "scope_json", "import_hash",
        "raw_file_hash", "content_hash", "row_count", "outcome", "error_code",
        "migration_generation", "raw_upload_id", "upload_fingerprint",
    },
    "erp_reference_write_request_receipts": {
        "request_id", "actor_email", "method", "path", "body_sha256", "query_sha256",
        "status", "claim_token", "response_status", "response_payload", "expires_at",
    },
    "erp_reference_raw_upload_sessions": {
        "id", "fingerprint", "source_key", "actor_email", "file_name",
        "file_size_bytes", "chunk_size_bytes", "chunk_count", "received_chunk_count",
        "received_bytes", "status", "owner_token", "owner_generation",
        "result_payload", "expires_at",
    },
    "erp_reference_raw_upload_chunks": {
        "id", "session_id", "chunk_index", "size_bytes", "sha256", "payload",
    },
}
REQUIRED_ERP_REFERENCE_READER_INDEXES = {
    "erp_product_name_idx", "erp_product_barcode_idx", "erp_product_batch_idx",
    "erp_combo_identity_uq", "erp_combo_parent_idx", "erp_combo_child_idx",
    "erp_batch_source_created_idx", "erp_batch_status_idx",
}
REQUIRED_ERP_REFERENCE_WRITER_INDEXES = REQUIRED_ERP_REFERENCE_READER_INDEXES | {
    "erp_fingerprint_scope_import_uq", "erp_attempt_source_idx", "erp_attempt_raw_idx",
    "erp_upload_fingerprint_idx", "erp_upload_expiry_idx", "erp_upload_chunk_idx",
}
ERP_REFERENCE_WRITER_TABLE_PRIVILEGES = {
    "sales_data_revisions": ("SELECT", "UPDATE"),
    "sales_order_lines": ("SELECT", "UPDATE"),
    "erp_reference_write_authority": ("SELECT",),
    "erp_reference_import_batches_pg": ("SELECT", "INSERT", "UPDATE"),
    "erp_product_master": ("SELECT", "INSERT", "DELETE"),
    "erp_combo_items": ("SELECT", "INSERT", "DELETE"),
    "erp_reference_import_scope_heads": ("SELECT", "UPDATE"),
    "erp_reference_import_fingerprints": ("SELECT", "INSERT"),
    "erp_reference_import_attempts": ("SELECT", "INSERT", "UPDATE"),
    "erp_reference_write_request_receipts": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "erp_reference_raw_upload_sessions": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "erp_reference_raw_upload_chunks": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "erp_product_cost_history": ("SELECT", "INSERT", "UPDATE"),
}
ERP_REFERENCE_WRITER_AUTO_ID_TABLES = (
    "erp_combo_items", "erp_reference_import_fingerprints",
    "erp_reference_raw_upload_chunks",
    "erp_product_cost_history",
)
REQUIRED_WRITER_COLUMNS = {
    **REQUIRED_SALES_OPTIONS_COLUMNS,
    **REQUIRED_SUBDIVISION_COLUMNS,
    "sales_order_lines": {
        "source_line_key",
        "last_import_batch_id",
        "business_date",
    },
    "sales_import_batches": {
        "id",
        "status",
        "content_hash",
        "scope_key",
        "published_state_token",
    },
    "sales_data_revisions": {"domain", "revision", "source_digest"},
    "sales_write_authority": {"id", "status", "authority_epoch", "cutover_id"},
    "sales_cutover_attestations": {
        "cutover_id",
        "d1_authority_epoch",
        "source_path_digest",
        "migration_apply_run_id",
        "migration_verify_run_id",
        "cleanup_manifest_id",
        "cleanup_manifest_sha256",
        "payload",
        "payload_sha256",
        "observed_at",
    },
    "sales_import_scope_heads": {
        "scope_key",
        "state_token",
        "status",
        "owner_token",
        "generation",
    },
    "sales_import_attempts": {"id", "scope_key", "outcome", "error_code", "raw_upload_id", "upload_fingerprint"},
    "sales_import_fingerprints": {
        "domain",
        "batch_id",
        "scope_key",
        "content_hash",
    },
    "sales_raw_upload_sessions": {
        "id",
        "status",
        "owner_token",
        "owner_generation",
        "result_batch_id",
        "expires_at",
        "publication_baseline",
    },
    "sales_raw_upload_chunks": {
        "session_id", "chunk_index", "object_key", "sha256", "payload",
    },
    "sales_staged_import_sessions": {
        "id",
        "status",
        "owner_token",
        "raw_upload_owner_token",
        "raw_upload_owner_generation",
        "expires_at",
    },
    "sales_staged_import_chunks": {"session_id", "chunk_index", "content_hash"},
    "sales_write_request_receipts": {
        "request_id",
        "body_sha256",
        "claim_token",
        "status",
        "response_payload",
    },
    "erp_product_master": {"product_code"},
    **REQUIRED_ERP_RUNTIME_COLUMNS,
}
WRITER_TABLE_PRIVILEGES = {
    "sales_analysis_options": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "sales_analysis_options_state": ("SELECT", "UPDATE"),
    "sales_subdivision_labels": ("SELECT", "INSERT", "UPDATE"),
    "sales_product_subdivision_overrides": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "sales_order_lines": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "sales_import_batches": ("SELECT", "INSERT", "UPDATE"),
    "sales_data_revisions": ("SELECT", "INSERT", "UPDATE"),
    "sales_write_authority": ("SELECT",),
    "sales_cutover_attestations": ("SELECT",),
    "sales_import_scope_heads": ("SELECT", "INSERT", "UPDATE"),
    "sales_import_attempts": ("SELECT", "INSERT", "UPDATE"),
    "sales_import_fingerprints": ("SELECT", "INSERT"),
    "sales_raw_upload_sessions": ("SELECT", "INSERT", "UPDATE"),
    "sales_raw_upload_chunks": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "sales_staged_import_sessions": ("SELECT", "INSERT", "UPDATE"),
    "sales_staged_import_chunks": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "sales_write_request_receipts": ("SELECT", "INSERT", "UPDATE"),
    "erp_product_master": ("SELECT",),
    "erp_combo_items": ("SELECT",),
    "erp_reference_import_batches_pg": ("SELECT",),
    "erp_reference_import_scope_heads": ("SELECT",),
    "erp_reference_write_authority": ("SELECT",),
}
WRITER_FORBIDDEN_PROTECTED_TABLE_PRIVILEGES = {
    "sales_write_authority": ("INSERT", "UPDATE", "DELETE", "TRUNCATE"),
    "erp_product_master": ("INSERT", "UPDATE", "DELETE", "TRUNCATE"),
    "erp_combo_items": ("INSERT", "UPDATE", "DELETE", "TRUNCATE"),
    "erp_reference_import_batches_pg": ("INSERT", "UPDATE", "DELETE", "TRUNCATE"),
    "erp_reference_import_scope_heads": ("INSERT", "UPDATE", "DELETE", "TRUNCATE"),
    "erp_reference_write_authority": ("INSERT", "UPDATE", "DELETE", "TRUNCATE"),
    "sales_cutover_attestations": ("INSERT", "UPDATE", "DELETE", "TRUNCATE"),
    "sales_legacy_upload_audits": ("INSERT", "UPDATE", "DELETE", "TRUNCATE"),
}
WRITER_AUTO_ID_TABLES = (
    "sales_analysis_options",
    "sales_subdivision_labels",
    "sales_order_lines",
    "sales_import_fingerprints",
    "sales_raw_upload_chunks",
    "sales_staged_import_chunks",
)


class ReadinessError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _response(payload: dict[str, object], status: int = 200) -> JsonResponse:
    response = JsonResponse(payload, status=status)
    response["Cache-Control"] = "no-store"
    return response


def _column_names(cursor, table: str) -> set[str]:
    return {item.name for item in connection.introspection.get_table_description(cursor, table)}


def _validate_sales_options(cursor) -> None:
    if connection.vendor != "postgresql":
        return
    constraints = connection.introspection.get_constraints(cursor, "sales_analysis_options")
    if not {"sales_options_shape_ck", "sales_options_page_idx"}.issubset(constraints):
        raise ReadinessError("sales_options_constraints_incomplete")
    if "sales_options_state_ck" not in connection.introspection.get_constraints(cursor, "sales_analysis_options_state"):
        raise ReadinessError("sales_options_constraints_incomplete")
    if settings.DJANGO_PROCESS_ROLE in {"reader", "sales_writer"}:
        for table in REQUIRED_SALES_OPTIONS_COLUMNS:
            cursor.execute("SELECT has_table_privilege(current_user,%s,'SELECT')", [table])
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("sales_options_privilege_missing")
        for column in ("email", "role", "status", "scope", "version"):
            cursor.execute("SELECT has_column_privilege(current_user,'access_control_users',%s,'SELECT')", [column])
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("sales_options_identity_privilege_missing")


def _validate_schema(cursor) -> None:
    _validate_sales_options(cursor)
    tables = set(connection.introspection.table_names(cursor))
    for table, expected_columns in REQUIRED_COLUMNS.items():
        if table not in tables:
            raise ReadinessError("projection_schema_missing")
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError("projection_schema_incomplete")
    if connection.vendor == "postgresql":
        # The analysis API reads the subdivision edit tables on every request.
        for table in REQUIRED_SUBDIVISION_COLUMNS:
            cursor.execute("SELECT has_table_privilege(current_user,%s,'SELECT')", [table])
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("sales_subdivision_privilege_missing")

    constraints = connection.introspection.get_constraints(cursor, "sales_order_lines")
    present_indexes = {name for name, value in constraints.items() if value.get("index")}
    if not REQUIRED_SALES_INDEXES.issubset(present_indexes):
        raise ReadinessError("projection_indexes_incomplete")


def _validate_writer_schema(cursor) -> None:
    _validate_sales_options(cursor)
    tables = set(connection.introspection.table_names(cursor))
    for table, expected_columns in REQUIRED_WRITER_COLUMNS.items():
        if table not in tables:
            raise ReadinessError("sales_writer_schema_missing")
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError("sales_writer_schema_incomplete")


def _validate_finance_source_marker_guard(cursor) -> None:
    """Only finance.0003 requires the private marker and exact live guards."""
    if connection.vendor != "postgresql":
        return
    cursor.execute("SELECT EXISTS(SELECT 1 FROM django_migrations "
        "WHERE app='finance' AND name='0003_finance_source_revision_guard')")
    migrated = cursor.fetchone()[0] is True
    cursor.execute("SELECT pg_catalog.to_regclass('public.finance_source_revision_markers') IS NOT NULL")
    present = cursor.fetchone()[0] is True
    if not migrated:
        if present:
            raise ReadinessError("finance_source_marker_without_migration")
        return
    if not present:
        raise ReadinessError("finance_source_marker_schema_missing")
    cursor.execute(
        "SELECT a.attname,a.attnotnull,pg_catalog.format_type(a.atttypid,a.atttypmod) "
        "FROM pg_catalog.pg_attribute a "
        "JOIN pg_catalog.pg_class c ON c.oid=a.attrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relname='finance_source_revision_markers' "
        "AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum"
    )
    if cursor.fetchall() != [
        ("transaction_id",True,"bigint"),
        ("baseline_revision",True,"bigint"),
        ("baseline_digest",True,"character varying(64)"),
    ]:
        raise ReadinessError("finance_source_marker_schema_incomplete")
    cursor.execute(
        "SELECT pg_catalog.pg_get_constraintdef(con.oid) "
        "FROM pg_catalog.pg_constraint con "
        "JOIN pg_catalog.pg_class c ON c.oid=con.conrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relname='finance_source_revision_markers' "
        "AND con.contype='p'"
    )
    if cursor.fetchall() != [("PRIMARY KEY (transaction_id)",)]:
        raise ReadinessError("finance_source_marker_primary_key_missing")
    cursor.execute(
        "SELECT c.relname,t.tgname,p.proname,t.tgtype,t.tgdeferrable,t.tginitdeferred "
        "FROM pg_catalog.pg_trigger t "
        "JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid "
        "WHERE n.nspname='public' AND t.tgenabled='O' AND NOT t.tgisinternal "
        "AND t.tgname=ANY(%s)",
        ([item[1] for item in FINANCE_MARKER_TRIGGERS],),
    )
    found = {(str(table),str(name),str(function),int(kind),bool(deferred),bool(initial))
        for table,name,function,kind,deferred,initial in cursor.fetchall()}
    if found != FINANCE_MARKER_TRIGGERS:
        raise ReadinessError("finance_source_marker_triggers_incomplete")
    cursor.execute(
        "SELECT p.proname,p.prosecdef,p.proconfig "
        "FROM pg_catalog.pg_proc p "
        "JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace "
        "WHERE n.nspname='public' AND pg_catalog.pg_get_function_identity_arguments(p.oid)='' "
        "AND p.proname=ANY(%s)", (list(FINANCE_MARKER_FUNCTIONS),),
    )
    functions = {str(name):(bool(definer), config) for name,definer,config in cursor.fetchall()}
    if (set(functions) != FINANCE_MARKER_FUNCTIONS or any(not definer or
            [str(item).replace(" ", "") for item in (config or [])
                if str(item).startswith("search_path=")] != ["search_path=pg_catalog,public"]
            for definer,config in functions.values())):
        raise ReadinessError("finance_source_marker_functions_incomplete")
    privileges = [("teruisi_finance_writer", "INSERT"),
        ("teruisi_finance_writer", "UPDATE"),
        ("teruisi_finance_writer", "DELETE"),
        ("teruisi_finance_writer", "TRUNCATE"),
        *(("teruisi_finance_reader", privilege) for privilege in
            ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"))]
    clauses = ["pg_catalog.has_table_privilege(%s,%s,%s)" for _ in privileges]
    arguments = []
    for role, privilege in privileges:
        arguments.extend((role, "public.finance_source_revision_markers", privilege))
    for role, grants in (
            ("teruisi_finance_writer", ("INSERT", "UPDATE")),
            ("teruisi_finance_reader", ("SELECT", "INSERT", "UPDATE"))):
        for column in ("transaction_id", "baseline_revision", "baseline_digest"):
            for privilege in grants:
                clauses.append("pg_catalog.has_column_privilege(%s,%s,%s,%s)")
                arguments.extend((role,"public.finance_source_revision_markers",
                    column,privilege))
    for role in ("teruisi_finance_writer", "teruisi_finance_reader"):
        for function in sorted(FINANCE_MARKER_FUNCTIONS):
            clauses.append("pg_catalog.has_function_privilege(%s,%s,%s)")
            arguments.extend((role, f"public.{function}()", "EXECUTE"))
    cursor.execute("SELECT " + ",".join(clauses), arguments)
    if not all(value is False for value in cursor.fetchone()):
        raise ReadinessError("finance_source_marker_privilege_excessive")


def _validate_finance_monotonic_guard(cursor) -> None:
    if connection.vendor != "postgresql":
        return
    cursor.execute("SELECT EXISTS(SELECT 1 FROM django_migrations "
        "WHERE app='finance' AND name='0004_finance_revision_monotonic')")
    migrated = cursor.fetchone()[0] is True
    cursor.execute(
        "SELECT c.relname,t.tgname,p.proname,t.tgenabled,t.tgtype,"
        "t.tgdeferrable,t.tginitdeferred "
        "FROM pg_catalog.pg_trigger t "
        "JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid "
        "WHERE n.nspname='public' AND NOT t.tgisinternal "
        "AND t.tgname='finance_revision_monotonic'"
    )
    found = {(str(table),str(name),str(function),str(enabled),int(kind),
        bool(deferred),bool(initial)) for table,name,function,enabled,kind,deferred,initial
        in cursor.fetchall()}
    cursor.execute(
        "SELECT p.proname,p.prosecdef,p.proconfig "
        "FROM pg_catalog.pg_proc p "
        "JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace "
        "WHERE n.nspname='public' AND pg_catalog.pg_get_function_identity_arguments(p.oid)='' "
        "AND p.proname='finance_revision_monotonic_guard'"
    )
    functions = {str(name):(bool(definer),config) for name,definer,config in cursor.fetchall()}
    if not migrated:
        if found or functions:
            raise ReadinessError("finance_monotonic_without_migration")
        return
    if found != {FINANCE_MONOTONIC_TRIGGER} or set(functions) != {FINANCE_MONOTONIC_FUNCTION}:
        raise ReadinessError("finance_monotonic_guard_missing")
    definer, config = functions[FINANCE_MONOTONIC_FUNCTION]
    if definer or [str(item).replace(" ", "") for item in (config or [])
            if str(item).startswith("search_path=")] != ["search_path=pg_catalog,public"]:
        raise ReadinessError("finance_monotonic_function_invalid")
    checks, values = [], []
    for privilege in ("DELETE","TRUNCATE","TRIGGER"):
        checks.append("pg_catalog.has_table_privilege(%s,%s,%s)")
        values.extend(("teruisi_finance_writer","public.finance_data_revisions",privilege))
    checks.append("pg_catalog.has_function_privilege(%s,%s,%s)")
    values.extend(("teruisi_finance_writer",
        "public.finance_revision_monotonic_guard()","EXECUTE"))
    cursor.execute("SELECT "+",".join(checks),values)
    if not all(value is False for value in cursor.fetchone()):
        raise ReadinessError("finance_monotonic_writer_privilege_excessive")
    cursor.execute(
        "SELECT pg_catalog.pg_has_role(%s,c.relowner,'MEMBER'),r.rolsuper "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_catalog.pg_roles r ON r.rolname=%s "
        "WHERE n.nspname='public' AND c.relname='finance_data_revisions'",
        ("teruisi_finance_writer","teruisi_finance_writer"),
    )
    if cursor.fetchone() != (False,False):
        raise ReadinessError("finance_monotonic_writer_can_disable_trigger")


def _validate_finance_schema(cursor, *, writer: bool) -> None:
    tables = set(connection.introspection.table_names(cursor))
    _validate_finance_source_marker_guard(cursor)
    _validate_finance_monotonic_guard(cursor)
    expected = REQUIRED_FINANCE_WRITER_COLUMNS if writer else REQUIRED_FINANCE_COLUMNS
    for table, expected_columns in expected.items():
        if table not in tables:
            raise ReadinessError("finance_writer_schema_missing" if writer else "finance_reader_schema_missing")
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError("finance_writer_schema_incomplete" if writer else "finance_reader_schema_incomplete")
    constraints = connection.introspection.get_constraints(cursor, "finance_lines")
    present_indexes = {name for name, value in constraints.items() if value.get("index")}
    if not REQUIRED_FINANCE_INDEXES.issubset(present_indexes):
        raise ReadinessError("finance_projection_indexes_incomplete")
    if not writer and connection.vendor == "postgresql":
        cursor.execute(
            "SELECT 1 FROM pg_collation WHERE collname = %s",
            [REQUIRED_FINANCE_READER_COLLATION],
        )
        if cursor.fetchone() is None:
            raise ReadinessError("finance_reader_collation_missing")


def _validate_finance_revision(cursor) -> None:
    cursor.execute(
        "SELECT revision, source_digest FROM finance_data_revisions WHERE domain='finance'"
    )
    row = cursor.fetchone()
    if row is None or int(row[0]) < 0 or not HEX_64.fullmatch(str(row[1] or "")):
        raise ReadinessError("finance_reader_revision_invalid")


def _validate_finance_source_reader_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("finance_source_requires_postgresql")
        return
    from finance.business_source_permissions import FinanceSourcePermissionError, validate_reader
    try:
        validate_reader(cursor)
    except FinanceSourcePermissionError as error:
        raise ReadinessError(str(error)) from error


def _validate_finance_writer_authority(cursor) -> None:
    cursor.execute(
        "SELECT status, authority_epoch, cutover_id FROM finance_write_authority WHERE id = 1"
    )
    row = cursor.fetchone()
    if row is None or str(row[0]) != "postgres":
        raise ReadinessError("finance_writer_authority_inactive")
    try:
        epoch = str(uuid.UUID(str(row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("finance_writer_authority_invalid") from error
    if epoch != settings.FINANCE_WRITE_AUTHORITY_EPOCH or str(row[2]) != settings.FINANCE_WRITE_CUTOVER_ID:
        raise ReadinessError("finance_writer_authority_mismatch")


def _validate_finance_writer_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("finance_writer_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "off":
        raise ReadinessError("finance_writer_database_read_only")
    for table, privileges in FINANCE_WRITER_TABLE_PRIVILEGES.items():
        for privilege in privileges:
            cursor.execute("SELECT has_table_privilege(current_user, %s, %s)", [table, privilege])
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("finance_writer_database_privilege_missing")
    for table in FINANCE_WRITER_FORBIDDEN_TABLES:
        for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            cursor.execute("SELECT has_table_privilege(current_user, %s, %s)", [table, privilege])
            if cursor.fetchone()[0] is not False:
                raise ReadinessError("finance_writer_database_privilege_excessive")
    for table in FINANCE_WRITER_AUTO_ID_TABLES:
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
        sequence = cursor.fetchone()[0]
        if sequence:
            cursor.execute("SELECT has_sequence_privilege(current_user, %s, 'USAGE')", [sequence])
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("finance_writer_database_privilege_missing")


def _validate_netshop_source_marker_guard(cursor) -> None:
    if connection.vendor != "postgresql":
        return
    cursor.execute("SELECT EXISTS(SELECT 1 FROM django_migrations "
        "WHERE app='netshop' AND name='0003_netshop_source_revision_guard')")
    migrated = cursor.fetchone()[0] is True
    cursor.execute("SELECT pg_catalog.to_regclass('public.netshop_source_revision_markers') IS NOT NULL")
    present = cursor.fetchone()[0] is True
    if not migrated:
        if present:
            raise ReadinessError("netshop_source_marker_without_migration")
        return
    if not present:
        raise ReadinessError("netshop_source_marker_schema_missing")
    cursor.execute(
        "SELECT a.attname,a.attnotnull,pg_catalog.format_type(a.atttypid,a.atttypmod) "
        "FROM pg_catalog.pg_attribute a "
        "JOIN pg_catalog.pg_class c ON c.oid=a.attrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relname='netshop_source_revision_markers' "
        "AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum"
    )
    if cursor.fetchall() != [("transaction_id",True,"bigint"),
            ("baseline_revision",True,"bigint"),
            ("baseline_digest",True,"character varying(64)")]:
        raise ReadinessError("netshop_source_marker_schema_incomplete")
    cursor.execute(
        "SELECT pg_catalog.pg_get_constraintdef(con.oid) "
        "FROM pg_catalog.pg_constraint con "
        "JOIN pg_catalog.pg_class c ON c.oid=con.conrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relname='netshop_source_revision_markers' "
        "AND con.contype='p'"
    )
    if cursor.fetchall() != [("PRIMARY KEY (transaction_id)",)]:
        raise ReadinessError("netshop_source_marker_primary_key_missing")
    cursor.execute(
        "SELECT c.relname,t.tgname,p.proname,t.tgenabled,t.tgtype,"
        "t.tgdeferrable,t.tginitdeferred "
        "FROM pg_catalog.pg_trigger t "
        "JOIN pg_catalog.pg_class c ON c.oid=t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_catalog.pg_proc p ON p.oid=t.tgfoid "
        "WHERE n.nspname='public' AND NOT t.tgisinternal "
        "AND t.tgname=ANY(%s)",
        ([item[1] for item in NETSHOP_MARKER_TRIGGERS],),
    )
    found = {(str(table),str(name),str(function),str(enabled),int(kind),
        bool(deferred),bool(initial)) for table,name,function,enabled,kind,deferred,initial
        in cursor.fetchall()}
    if found != NETSHOP_MARKER_TRIGGERS:
        raise ReadinessError("netshop_source_marker_triggers_incomplete")
    cursor.execute(
        "SELECT p.proname,p.prosecdef,p.proconfig "
        "FROM pg_catalog.pg_proc p "
        "JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace "
        "WHERE n.nspname='public' AND pg_catalog.pg_get_function_identity_arguments(p.oid)='' "
        "AND p.proname=ANY(%s)", (list(NETSHOP_MARKER_FUNCTIONS),),
    )
    functions = {str(name):(bool(definer),config) for name,definer,config in cursor.fetchall()}
    if set(functions) != set(NETSHOP_MARKER_FUNCTIONS):
        raise ReadinessError("netshop_source_marker_functions_missing")
    for name, expected_definer in NETSHOP_MARKER_FUNCTIONS.items():
        definer,config = functions[name]
        if definer is not expected_definer or [str(item).replace(" ", "")
                for item in (config or []) if str(item).startswith("search_path=")] != ["search_path=pg_catalog,public"]:
            raise ReadinessError("netshop_source_marker_function_invalid")
    clauses, values = [], []
    for role in ("teruisi_netshop_writer","teruisi_netshop_reader"):
        for privilege in ("SELECT","INSERT","UPDATE","DELETE","TRUNCATE"):
            clauses.append("pg_catalog.has_table_privilege(%s,%s,%s)")
            values.extend((role,"public.netshop_source_revision_markers",privilege))
        for column in ("transaction_id","baseline_revision","baseline_digest"):
            for privilege in ("SELECT","INSERT","UPDATE"):
                clauses.append("pg_catalog.has_column_privilege(%s,%s,%s,%s)")
                values.extend((role,"public.netshop_source_revision_markers",column,privilege))
        for function in sorted(NETSHOP_MARKER_FUNCTIONS):
            clauses.append("pg_catalog.has_function_privilege(%s,%s,%s)")
            values.extend((role,f"public.{function}()","EXECUTE"))
    cursor.execute("SELECT "+",".join(clauses),values)
    if not all(value is False for value in cursor.fetchone()):
        raise ReadinessError("netshop_source_marker_privilege_excessive")


def _validate_netshop_presence_cache(cursor) -> None:
    if connection.vendor != "postgresql":
        return
    from netshop.promotion_presence import verify_cache_catalog
    try:
        verify_cache_catalog(cursor)
    except RuntimeError as error:
        raise ReadinessError(str(error)) from error


def _validate_netshop_schema(cursor, *, writer: bool) -> None:
    _validate_netshop_source_marker_guard(cursor)
    _validate_netshop_presence_cache(cursor)
    if connection.vendor == "postgresql" and not writer:
        from netshop.analysis_permissions import validate_actor_read
        from netshop.jd_sku_erp_lookup_permissions import validate_jd_sku_erp_lookup_read
        try:
            validate_actor_read(cursor)
        except ValueError as error:
            raise ReadinessError("netshop_analysis_identity_privilege_missing") from error
        try:
            validate_jd_sku_erp_lookup_read(cursor)
        except ValueError as error:
            raise ReadinessError("netshop_jd_sku_erp_lookup_privilege_missing") from error
    tables = set(connection.introspection.table_names(cursor))
    expected = REQUIRED_NETSHOP_WRITER_COLUMNS if writer else REQUIRED_NETSHOP_COLUMNS
    for table, expected_columns in expected.items():
        if table not in tables:
            raise ReadinessError("netshop_writer_schema_missing" if writer else "netshop_reader_schema_missing")
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError("netshop_writer_schema_incomplete" if writer else "netshop_reader_schema_incomplete")
    constraints = connection.introspection.get_constraints(cursor, "netshop_rows")
    present_indexes = {name for name, value in constraints.items() if value.get("index")}
    if not REQUIRED_NETSHOP_INDEXES.issubset(present_indexes):
        raise ReadinessError("netshop_projection_indexes_incomplete")


def _validate_netshop_revision(cursor) -> None:
    cursor.execute(
        "SELECT revision, source_digest FROM netshop_data_revisions WHERE domain='netshop'"
    )
    row = cursor.fetchone()
    if row is None or int(row[0]) < 1 or not HEX_64.fullmatch(str(row[1] or "")):
        raise ReadinessError("netshop_reader_revision_invalid")


def _validate_netshop_writer_authority(cursor) -> None:
    cursor.execute(
        "SELECT status, authority_epoch, cutover_id FROM netshop_write_authority WHERE id = 1"
    )
    row = cursor.fetchone()
    if row is None or str(row[0]) != "postgres":
        raise ReadinessError("netshop_writer_authority_inactive")
    try:
        epoch = str(uuid.UUID(str(row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("netshop_writer_authority_invalid") from error
    if epoch != settings.NETSHOP_WRITE_AUTHORITY_EPOCH or str(row[2]) != settings.NETSHOP_WRITE_CUTOVER_ID:
        raise ReadinessError("netshop_writer_authority_mismatch")


def _validate_netshop_relation_privilege_rows(
    rows, *, application_schema: str
) -> None:
    for row in rows:
        schema_name, table_name = str(row[0]), str(row[1])
        actual = {
            "INSERT": bool(row[2]) or bool(row[6]),
            "UPDATE": bool(row[3]) or bool(row[7]),
            "DELETE": bool(row[4]),
            "TRUNCATE": bool(row[5]),
        }
        allowed = (
            set(NETSHOP_WRITER_TABLE_PRIVILEGES.get(table_name, ()))
            if schema_name == application_schema
            else set()
        )
        if any(
            granted and privilege not in allowed
            for privilege, granted in actual.items()
        ):
            raise ReadinessError("netshop_writer_database_privilege_excessive")


def _validate_netshop_writer_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("netshop_writer_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "off":
        raise ReadinessError("netshop_writer_database_read_only")
    cursor.execute("SELECT current_schema()")
    application_schema = str(cursor.fetchone()[0])
    cursor.execute(
        "SELECT has_schema_privilege(current_user, current_schema(), 'CREATE'), "
        "has_database_privilege(current_user, current_database(), 'CREATE')"
    )
    ddl_privileges = cursor.fetchone()
    if bool(ddl_privileges[0]) or bool(ddl_privileges[1]):
        raise ReadinessError("netshop_writer_database_privilege_excessive")
    for table, privileges in NETSHOP_WRITER_TABLE_PRIVILEGES.items():
        for privilege in privileges:
            cursor.execute("SELECT has_table_privilege(current_user, %s, %s)", [table, privilege])
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("netshop_writer_database_privilege_missing")
    cursor.execute(
        "SELECT n.nspname,c.relname,"
        "has_table_privilege(current_user,c.oid,'INSERT'),"
        "has_table_privilege(current_user,c.oid,'UPDATE'),"
        "has_table_privilege(current_user,c.oid,'DELETE'),"
        "has_table_privilege(current_user,c.oid,'TRUNCATE'),"
        "has_any_column_privilege(current_user,c.oid,'INSERT'),"
        "has_any_column_privilege(current_user,c.oid,'UPDATE') "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE c.relkind IN ('r','p','v','m','f') "
        "AND n.nspname <> 'information_schema' "
        "AND n.nspname NOT LIKE 'pg\\_%' ESCAPE '\\'"
    )
    _validate_netshop_relation_privilege_rows(
        cursor.fetchall(), application_schema=application_schema
    )
    for table in NETSHOP_WRITER_AUTO_ID_TABLES:
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
        sequence = cursor.fetchone()[0]
        if sequence:
            cursor.execute("SELECT has_sequence_privilege(current_user, %s, 'USAGE')", [sequence])
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("netshop_writer_database_privilege_missing")


def _validate_market_schema(cursor, *, writer: bool) -> None:
    if connection.vendor == "postgresql":
        for column in ("email", "role", "status", "scope", "version"):
            cursor.execute("SELECT has_column_privilege(current_user, 'access_control_users', %s, 'SELECT')", [column])
            if not cursor.fetchone()[0]:
                raise ReadinessError("market_current_principal_columns_missing")
    if connection.vendor == "postgresql" and not writer:
        from market.own_sales_permissions import validate_own_sales_read
        try:
            validate_own_sales_read(cursor)
        except ValueError as error:
            raise ReadinessError("market_reader_own_sales_columns_missing") from error
    tables = set(connection.introspection.table_names(cursor))
    expected = REQUIRED_MARKET_WRITER_COLUMNS if writer else REQUIRED_MARKET_COLUMNS
    for table, expected_columns in expected.items():
        if table not in tables:
            raise ReadinessError(
                "market_writer_schema_missing" if writer else "market_reader_schema_missing"
            )
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError(
                "market_writer_schema_incomplete" if writer else "market_reader_schema_incomplete"
            )
    constraints = connection.introspection.get_constraints(
        cursor, "market_ranking_entries"
    )
    present_indexes = {
        name for name, value in constraints.items() if value.get("index")
    }
    if not REQUIRED_MARKET_INDEXES.issubset(present_indexes):
        raise ReadinessError("market_projection_indexes_incomplete")
    if connection.vendor == "postgresql":
        option_constraints = connection.introspection.get_constraints(cursor, "market_analysis_options")
        if not {"mkt_options_page_idx", "mkt_options_shape_ck"}.issubset(option_constraints):
            raise ReadinessError("market_options_constraints_incomplete")
        if "mkt_options_state_ck" not in connection.introspection.get_constraints(cursor, "market_analysis_options_state"):
            raise ReadinessError("market_options_constraints_incomplete")


def _validate_market_revision(cursor) -> None:
    cursor.execute(
        "SELECT revision, source_digest FROM market_data_revisions WHERE domain='market'"
    )
    row = cursor.fetchone()
    if row is None or int(row[0]) < 1 or not HEX_64.fullmatch(str(row[1] or "")):
        raise ReadinessError("market_reader_revision_invalid")


def _validate_market_writer_authority(cursor) -> None:
    cursor.execute(
        "SELECT status, authority_epoch, cutover_id "
        "FROM market_write_authority WHERE id = 1"
    )
    row = cursor.fetchone()
    if row is None or str(row[0]) != "postgres":
        raise ReadinessError("market_writer_authority_inactive")
    try:
        epoch = str(uuid.UUID(str(row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("market_writer_authority_invalid") from error
    if (
        epoch != settings.MARKET_WRITE_AUTHORITY_EPOCH
        or str(row[2]) != settings.MARKET_WRITE_CUTOVER_ID
    ):
        raise ReadinessError("market_writer_authority_mismatch")


def _validate_market_writer_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("market_writer_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "off":
        raise ReadinessError("market_writer_database_read_only")
    cursor.execute("SELECT current_schema()")
    application_schema = str(cursor.fetchone()[0])
    cursor.execute(
        "SELECT has_schema_privilege(current_user, current_schema(), 'CREATE'), "
        "has_database_privilege(current_user, current_database(), 'CREATE')"
    )
    ddl_privileges = cursor.fetchone()
    if bool(ddl_privileges[0]) or bool(ddl_privileges[1]):
        raise ReadinessError("market_writer_database_privilege_excessive")
    for table, privileges in MARKET_WRITER_TABLE_PRIVILEGES.items():
        for privilege in privileges:
            cursor.execute(
                "SELECT has_table_privilege(current_user, %s, %s)",
                [table, privilege],
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("market_writer_database_privilege_missing")
    cursor.execute(
        "SELECT n.nspname,c.relname,"
        "has_table_privilege(current_user,c.oid,'INSERT'),"
        "has_table_privilege(current_user,c.oid,'UPDATE'),"
        "has_table_privilege(current_user,c.oid,'DELETE'),"
        "has_table_privilege(current_user,c.oid,'TRUNCATE'),"
        "has_any_column_privilege(current_user,c.oid,'INSERT'),"
        "has_any_column_privilege(current_user,c.oid,'UPDATE') "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE c.relkind IN ('r','p','v','m','f') "
        "AND n.nspname <> 'information_schema' "
        "AND n.nspname NOT LIKE 'pg\\_%' ESCAPE '\\'"
    )
    for row in cursor.fetchall():
        schema_name, table_name = str(row[0]), str(row[1])
        actual = {
            "INSERT": bool(row[2]) or bool(row[6]),
            "UPDATE": bool(row[3]) or bool(row[7]),
            "DELETE": bool(row[4]),
            "TRUNCATE": bool(row[5]),
        }
        allowed = (
            set(MARKET_WRITER_TABLE_PRIVILEGES.get(table_name, ()))
            if schema_name == application_schema
            else set()
        )
        if any(
            granted and privilege not in allowed
            for privilege, granted in actual.items()
        ):
            raise ReadinessError("market_writer_database_privilege_excessive")
    for table in MARKET_WRITER_AUTO_ID_TABLES:
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
        sequence = cursor.fetchone()[0]
        if sequence:
            cursor.execute(
                "SELECT has_sequence_privilege(current_user, %s, 'USAGE')",
                [sequence],
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("market_writer_database_privilege_missing")


def _validate_products_schema(cursor, *, writer: bool) -> None:
    tables = set(connection.introspection.table_names(cursor))
    expected = REQUIRED_PRODUCTS_WRITER_COLUMNS if writer else REQUIRED_PRODUCTS_COLUMNS
    for table, expected_columns in expected.items():
        if table not in tables:
            raise ReadinessError(
                "products_writer_schema_missing" if writer else "products_reader_schema_missing"
            )
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError(
                "products_writer_schema_incomplete" if writer else "products_reader_schema_incomplete"
            )
    indexed_tables = (
        "product_shipping_rate_import_batches",
        "product_import_attempts",
        "product_inventory_projection",
        "product_raw_upload_sessions",
        "product_raw_upload_chunks",
    )
    present_indexes: set[str] = set()
    for table in indexed_tables:
        if table in tables:
            constraints = connection.introspection.get_constraints(cursor, table)
            present_indexes.update(
                name for name, value in constraints.items() if value.get("index")
            )
    required_indexes = (
        REQUIRED_PRODUCTS_WRITER_INDEXES if writer else REQUIRED_PRODUCTS_READER_INDEXES
    )
    if not required_indexes.issubset(present_indexes):
        raise ReadinessError("products_projection_indexes_incomplete")


def _validate_products_revision(cursor) -> None:
    cursor.execute(
        "SELECT revision, source_digest FROM product_data_revisions WHERE domain='products'"
    )
    row = cursor.fetchone()
    if row is None or int(row[0]) < 1 or not HEX_64.fullmatch(str(row[1] or "")):
        raise ReadinessError("products_reader_revision_invalid")


def _validate_products_writer_authority(cursor) -> None:
    cursor.execute(
        "SELECT status, authority_epoch, cutover_id "
        "FROM product_write_authority WHERE id = 1"
    )
    row = cursor.fetchone()
    if row is None or str(row[0]) != "postgres":
        raise ReadinessError("products_writer_authority_inactive")
    try:
        epoch = str(uuid.UUID(str(row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("products_writer_authority_invalid") from error
    if (
        epoch != settings.PRODUCTS_WRITE_AUTHORITY_EPOCH
        or str(row[2]) != settings.PRODUCTS_WRITE_CUTOVER_ID
    ):
        raise ReadinessError("products_writer_authority_mismatch")


def _validate_products_writer_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("products_writer_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "off":
        raise ReadinessError("products_writer_database_read_only")
    cursor.execute("SELECT current_schema()")
    application_schema = str(cursor.fetchone()[0])
    cursor.execute(
        "SELECT has_schema_privilege(current_user, current_schema(), 'CREATE'), "
        "has_database_privilege(current_user, current_database(), 'CREATE')"
    )
    ddl_privileges = cursor.fetchone()
    if bool(ddl_privileges[0]) or bool(ddl_privileges[1]):
        raise ReadinessError("products_writer_database_privilege_excessive")
    for table, privileges in PRODUCTS_WRITER_TABLE_PRIVILEGES.items():
        for privilege in privileges:
            cursor.execute(
                "SELECT has_table_privilege(current_user, %s, %s)",
                [table, privilege],
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("products_writer_database_privilege_missing")
    cursor.execute(
        "SELECT n.nspname,c.relname,"
        "has_table_privilege(current_user,c.oid,'INSERT'),"
        "has_table_privilege(current_user,c.oid,'UPDATE'),"
        "has_table_privilege(current_user,c.oid,'DELETE'),"
        "has_table_privilege(current_user,c.oid,'TRUNCATE'),"
        "has_any_column_privilege(current_user,c.oid,'INSERT'),"
        "has_any_column_privilege(current_user,c.oid,'UPDATE') "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE c.relkind IN ('r','p','v','m','f') "
        "AND n.nspname <> 'information_schema' "
        "AND n.nspname NOT LIKE 'pg\\_%' ESCAPE '\\'"
    )
    for row in cursor.fetchall():
        schema_name, table_name = str(row[0]), str(row[1])
        actual = {
            "INSERT": bool(row[2]) or bool(row[6]),
            "UPDATE": bool(row[3]) or bool(row[7]),
            "DELETE": bool(row[4]),
            "TRUNCATE": bool(row[5]),
        }
        allowed = (
            set(PRODUCTS_WRITER_TABLE_PRIVILEGES.get(table_name, ()))
            if schema_name == application_schema
            else set()
        )
        if any(
            granted and privilege not in allowed
            for privilege, granted in actual.items()
        ):
            raise ReadinessError("products_writer_database_privilege_excessive")
    for table in PRODUCTS_WRITER_AUTO_ID_TABLES:
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
        sequence = cursor.fetchone()[0]
        if sequence:
            cursor.execute(
                "SELECT has_sequence_privilege(current_user, %s, 'USAGE')",
                [sequence],
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("products_writer_database_privilege_missing")


def _validate_inventory_schema(cursor, *, writer: bool, bi_consumer: bool = False) -> None:
    if connection.vendor == "postgresql" and not writer and not bi_consumer:
        from inventory.jd_sku_mapping_permissions import validate_jd_sku_mapping_read
        try:
            validate_jd_sku_mapping_read(cursor)
        except ValueError as error:
            raise ReadinessError("inventory_reader_jd_sku_mapping_columns_missing") from error
        from inventory.arrival_permissions import validate_group_delivery_read
        try:
            validate_group_delivery_read(cursor)
        except ValueError as error:
            raise ReadinessError("inventory_reader_group_delivery_columns_missing") from error
    tables = set(connection.introspection.table_names(cursor))
    expected = (REQUIRED_BI_INVENTORY_COLUMNS if bi_consumer else
                REQUIRED_INVENTORY_WRITER_COLUMNS if writer else REQUIRED_INVENTORY_COLUMNS)
    for table, expected_columns in expected.items():
        if table not in tables:
            raise ReadinessError(
                "inventory_writer_schema_missing" if writer else "inventory_reader_schema_missing"
            )
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError(
                "inventory_writer_schema_incomplete" if writer else "inventory_reader_schema_incomplete"
            )
    indexed_tables = (
        "inventory_import_batches", "inventory_stock_lines", "inventory_age_lines",
        "inventory_import_attempts", "inventory_raw_upload_sessions",
        "inventory_raw_upload_chunks", "replenishment_plan_items",
        "inventory_replenishment_group_deliveries",
        "inventory_jd_logistics_batches", "inventory_jd_logistics_facts",
        "inventory_jd_logistics_deliveries",
        "inventory_tmall_warehouse_batches", "inventory_tmall_warehouse_facts",
    )
    present_indexes: set[str] = set()
    for table in indexed_tables:
        if table in tables and (not bi_consumer or table in expected):
            constraints = connection.introspection.get_constraints(cursor, table)
            present_indexes.update(
                name for name, value in constraints.items() if value.get("index")
            )
    required_indexes = (
        REQUIRED_BI_INVENTORY_INDEXES if bi_consumer else
        REQUIRED_INVENTORY_WRITER_INDEXES if writer else REQUIRED_INVENTORY_READER_INDEXES
    )
    if not required_indexes.issubset(present_indexes):
        raise ReadinessError("inventory_indexes_incomplete")


def _validate_inventory_revision(cursor) -> None:
    cursor.execute(
        "SELECT revision, source_digest FROM inventory_data_revisions "
        "WHERE domain='inventory'"
    )
    row = cursor.fetchone()
    if row is None or int(row[0]) < 1 or not HEX_64.fullmatch(str(row[1] or "")):
        raise ReadinessError("inventory_reader_revision_invalid")


def _validate_inventory_arrival_read() -> None:
    # 整表结构检查管不到只按列授权的表；到货汇总要读这样的表，所以照实读一遍。
    if connection.vendor != "postgresql":
        return
    from inventory.arrivals import summary

    try:
        summary()
    except DatabaseError as error:
        raise ReadinessError("inventory_reader_arrival_read_denied") from error


def _validate_bi_reader_state(cursor) -> None:
    tables = set(connection.introspection.table_names(cursor))
    for table, expected_columns in REQUIRED_BI_COLUMNS.items():
        if table not in tables:
            raise ReadinessError("bi_reader_schema_missing")
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError("bi_reader_schema_incomplete")
    constraints = connection.introspection.get_constraints(cursor, "bi_migration_runs")
    if "bi_migration_status_idx" not in constraints:
        raise ReadinessError("bi_reader_indexes_incomplete")
    # BI uses the same Guangdong health rules as the inventory overview.
    _validate_inventory_schema(cursor, writer=False, bi_consumer=True)
    _validate_bi_monitor_permissions(cursor)
    _validate_inventory_revision(cursor)
    _validate_reader_state(cursor)
    cursor.execute(
        "SELECT id,contract_version,source_digest FROM bi_migration_runs "
        "WHERE status='verified' ORDER BY verified_at DESC,created_at DESC LIMIT 1"
    )
    row = cursor.fetchone()
    if (
        row is None
        or not re.fullmatch(r"bi-apply-[0-9a-f]{32}", str(row[0] or ""))
        or str(row[1]) != "bi-dashboard-read-model-v1"
        or not HEX_64.fullmatch(str(row[2] or ""))
    ):
        raise ReadinessError("bi_reader_migration_unverified")


def _validate_bi_monitor_permissions(cursor) -> None:
    for table in (
        "inventory_guangdong_monitor_items", "inventory_guangdong_supplier_cycles",
        # 库存总览扣减备货计划时要读到货核销。
        "inventory_arrival_states", "inventory_arrival_segments", "replenishment_plan_arrival_allocations",
        "replenishment_plan_arrival_overrides", "replenishment_plan_baselines",
    ):
        # A schema/introspection check alone does not prove SELECT permission.
        # LIMIT 0 checks every ORM column without reading business records.
        cursor.execute(f'SELECT * FROM "{table}" LIMIT 0')
        if connection.vendor == "postgresql" and settings.DJANGO_EXPECT_READ_ONLY:
            cursor.execute(
                "SELECT has_table_privilege(current_user,%s,'INSERT,UPDATE,DELETE,TRUNCATE'),"
                "has_any_column_privilege(current_user,%s,'INSERT,UPDATE')",
                [table, table],
            )
            if any(cursor.fetchone()):
                raise ReadinessError("bi_reader_database_privilege_excessive")


def _validate_inventory_writer_authority(cursor) -> None:
    cursor.execute(
        "SELECT status, authority_epoch, cutover_id, migration_verify_run_id "
        "FROM inventory_write_authority WHERE id = 1"
    )
    row = cursor.fetchone()
    if row is None or str(row[0]) != "postgres":
        raise ReadinessError("inventory_writer_authority_inactive")
    try:
        epoch = str(uuid.UUID(str(row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("inventory_writer_authority_invalid") from error
    if (
        epoch != settings.INVENTORY_WRITE_AUTHORITY_EPOCH
        or str(row[2]) != settings.INVENTORY_WRITE_CUTOVER_ID
        or not re.fullmatch(r"inventory-apply-[0-9a-f]{32}", str(row[3] or ""))
    ):
        raise ReadinessError("inventory_writer_authority_mismatch")


def _validate_inventory_notification_authority_permissions(cursor) -> None:
    # PostgreSQL row locking needs UPDATE on at least one column. The writer
    # gets only the non-authoritative timestamp column, never authority state.
    cursor.execute("SELECT has_table_privilege(current_user,'inventory_write_authority','UPDATE')")
    if cursor.fetchone()[0]:
        raise ReadinessError("inventory_writer_database_privilege_excessive")
    cursor.execute(
        "SELECT a.attname FROM pg_catalog.pg_attribute a "
        "WHERE a.attrelid='inventory_write_authority'::regclass "
        "AND a.attnum>0 AND NOT a.attisdropped "
        "AND has_column_privilege(current_user,a.attrelid,a.attname,'UPDATE')"
    )
    columns = {str(row[0]) for row in cursor.fetchall()}
    if columns != {"updated_at"}:
        raise ReadinessError("inventory_writer_database_privilege_excessive" if columns - {"updated_at"} else "inventory_writer_database_privilege_missing")


def _validate_inventory_writer_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("inventory_writer_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "off":
        raise ReadinessError("inventory_writer_database_read_only")
    cursor.execute("SELECT current_schema()")
    application_schema = str(cursor.fetchone()[0])
    cursor.execute(
        "SELECT has_schema_privilege(current_user, current_schema(), 'CREATE'), "
        "has_database_privilege(current_user, current_database(), 'CREATE')"
    )
    if any(bool(value) for value in cursor.fetchone()):
        raise ReadinessError("inventory_writer_database_privilege_excessive")
    _validate_inventory_notification_authority_permissions(cursor)
    for table, privileges in INVENTORY_WRITER_TABLE_PRIVILEGES.items():
        for privilege in privileges:
            cursor.execute(
                "SELECT has_table_privilege(current_user, %s, %s)",
                [table, privilege],
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("inventory_writer_database_privilege_missing")
    cursor.execute(
        "SELECT n.nspname,c.relname,"
        "has_table_privilege(current_user,c.oid,'INSERT'),"
        "has_table_privilege(current_user,c.oid,'UPDATE'),"
        "has_table_privilege(current_user,c.oid,'DELETE'),"
        "has_table_privilege(current_user,c.oid,'TRUNCATE'),"
        "has_any_column_privilege(current_user,c.oid,'INSERT'),"
        "has_any_column_privilege(current_user,c.oid,'UPDATE') "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE c.relkind IN ('r','p','v','m','f') "
        "AND n.nspname <> 'information_schema' "
        "AND n.nspname NOT LIKE 'pg\\_%' ESCAPE '\\'"
    )
    for row in cursor.fetchall():
        schema_name, table_name = str(row[0]), str(row[1])
        actual = {
            "INSERT": bool(row[2]) or bool(row[6]),
            "UPDATE": bool(row[3]) or bool(row[7]),
            "DELETE": bool(row[4]),
            "TRUNCATE": bool(row[5]),
        }
        allowed = (
            set(INVENTORY_WRITER_TABLE_PRIVILEGES.get(table_name, ()))
            if schema_name == application_schema
            else set()
        )
        if schema_name == application_schema and table_name == "inventory_write_authority" and not bool(row[3]):
            # Exact permitted column set was proved above; this is not a grant
            # of table UPDATE or any status/epoch/cutover field to the writer.
            actual["UPDATE"] = False
        if any(granted and privilege not in allowed for privilege, granted in actual.items()):
            raise ReadinessError("inventory_writer_database_privilege_excessive")
    for table in INVENTORY_WRITER_AUTO_ID_TABLES:
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
        sequence = cursor.fetchone()[0]
        if sequence:
            cursor.execute(
                "SELECT has_sequence_privilege(current_user, %s, 'USAGE')",
                [sequence],
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("inventory_writer_database_privilege_missing")


def _validate_workflow_schema(cursor, *, writer: bool) -> None:
    tables = set(connection.introspection.table_names(cursor))
    expected = REQUIRED_WORKFLOW_WRITER_COLUMNS if writer else REQUIRED_WORKFLOW_COLUMNS
    for table, expected_columns in expected.items():
        if table not in tables:
            raise ReadinessError(
                "workflow_writer_schema_missing" if writer else "workflow_reader_schema_missing"
            )
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError(
                "workflow_writer_schema_incomplete" if writer else "workflow_reader_schema_incomplete"
            )
    present_indexes: set[str] = set()
    for table in (
        "workflow_new_product_projects", "workflow_new_product_targets",
        "workflow_new_product_stages", "workflow_new_product_activities",
        "workflow_new_product_lines", "workflow_new_product_line_codes",
        "workflow_new_product_weekly_deliveries",
        "workflow_tasks", "workflow_task_comments", "workflow_task_activity_logs",
        "workflow_task_reminders", "workflow_task_templates", "workflow_task_entity_links",
        "workflow_task_attachments", "workflow_attachment_cleanup_queue",
        "workflow_operation_records", "workflow_operation_activities",
        "workflow_shop_followup_checks", "workflow_shop_followup_issues", "workflow_shop_followup_notices",
    ):
        constraints = connection.introspection.get_constraints(cursor, table)
        present_indexes.update(
            name for name, value in constraints.items()
            if value.get("index") or value.get("unique")
        )
    if not REQUIRED_WORKFLOW_INDEXES.issubset(present_indexes):
        raise ReadinessError("workflow_indexes_incomplete")


def _validate_workflow_revision(cursor) -> None:
    cursor.execute(
        "SELECT revision, source_digest FROM workflow_data_revisions WHERE domain='workflow'"
    )
    row = cursor.fetchone()
    if row is None or int(row[0]) < 1 or not HEX_64.fullmatch(str(row[1] or "")):
        raise ReadinessError("workflow_reader_revision_invalid")


def _validate_workflow_writer_authority(cursor) -> None:
    cursor.execute(
        "SELECT status, authority_epoch, cutover_id, migration_verify_run_id "
        "FROM workflow_write_authority WHERE id=1"
    )
    row = cursor.fetchone()
    if row is None or str(row[0]) != "postgres":
        raise ReadinessError("workflow_writer_authority_inactive")
    try:
        epoch = str(uuid.UUID(str(row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("workflow_writer_authority_invalid") from error
    if (
        epoch != settings.WORKFLOW_WRITE_AUTHORITY_EPOCH
        or str(row[2]) != settings.WORKFLOW_WRITE_CUTOVER_ID
        or not re.fullmatch(r"workflow-[0-9a-f]{32}", str(row[3] or ""))
    ):
        raise ReadinessError("workflow_writer_authority_mismatch")
    cursor.execute(
        "SELECT status, authority_epoch, cutover_id, migration_verify_run_id "
        "FROM workflow_operations_write_authority WHERE id=1"
    )
    operations_row = cursor.fetchone()
    if operations_row is None or str(operations_row[0]) != "postgres":
        raise ReadinessError("workflow_operations_writer_authority_inactive")
    try:
        operations_epoch = str(uuid.UUID(str(operations_row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("workflow_operations_writer_authority_invalid") from error
    if (
        operations_epoch != settings.WORKFLOW_OPERATIONS_WRITE_AUTHORITY_EPOCH
        or str(operations_row[2]) != settings.WORKFLOW_OPERATIONS_WRITE_CUTOVER_ID
        or not re.fullmatch(r"workflow-ops-[0-9a-f]{32}", str(operations_row[3] or ""))
    ):
        raise ReadinessError("workflow_operations_writer_authority_mismatch")


def _workflow_writer_autoimport_provisioned(cursor) -> bool:
    """Decides, from the live ACL alone, whether the four autoimport tables
    are in the "before" (owner-only, no grant) or "after" (fully provisioned)
    state -- the only two reviewed states (docs/jd-logistics-task-queue-20261203/
    授权下发步骤.md). Probes exactly the first configured privilege of the
    first table as the discriminator, then every other check below demands
    that *every* privilege on *every* one of the four tables matches that same
    single state exactly; a table caught straddling the two states (some
    privileges present, some missing, relative to whichever state the
    discriminator picked) still fails via the missing/excessive checks that
    follow this function, never silently passes as "whichever is closer"."""
    first_table = WORKFLOW_WRITER_CONDITIONAL_AUTOIMPORT_TABLES[0]
    first_privilege = WORKFLOW_WRITER_TABLE_PRIVILEGES[first_table][0]
    cursor.execute(
        "SELECT has_table_privilege(current_user, %s, %s)", [first_table, first_privilege]
    )
    return cursor.fetchone()[0] is True


def _validate_workflow_writer_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("workflow_writer_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "off":
        raise ReadinessError("workflow_writer_database_read_only")
    cursor.execute("SELECT current_schema()")
    application_schema = str(cursor.fetchone()[0])
    cursor.execute(
        "SELECT has_schema_privilege(current_user, current_schema(), 'CREATE'), "
        "has_database_privilege(current_user, current_database(), 'CREATE')"
    )
    if any(bool(value) for value in cursor.fetchone()):
        raise ReadinessError("workflow_writer_database_privilege_excessive")
    autoimport_provisioned = _workflow_writer_autoimport_provisioned(cursor)
    for table, privileges in WORKFLOW_WRITER_TABLE_PRIVILEGES.items():
        conditional = table in WORKFLOW_WRITER_CONDITIONAL_AUTOIMPORT_TABLES
        for privilege in privileges:
            cursor.execute(
                "SELECT has_table_privilege(current_user, %s, %s)", [table, privilege]
            )
            granted = cursor.fetchone()[0] is True
            if conditional:
                # Exact match against whichever of the two reviewed states the
                # discriminator picked -- a table granted only part of its
                # "after" privilege set (or retaining any privilege while the
                # discriminator says "before") fails here, never passes as a
                # partial/mixed state.
                if granted is not autoimport_provisioned:
                    raise ReadinessError(
                        "workflow_writer_database_privilege_excessive"
                        if granted else "workflow_writer_database_privilege_missing"
                    )
            elif not granted:
                raise ReadinessError("workflow_writer_database_privilege_missing")
    cursor.execute(
        "SELECT n.nspname,c.relname,"
        "has_table_privilege(current_user,c.oid,'INSERT'),"
        "has_table_privilege(current_user,c.oid,'UPDATE'),"
        "has_table_privilege(current_user,c.oid,'DELETE'),"
        "has_table_privilege(current_user,c.oid,'TRUNCATE'),"
        "has_any_column_privilege(current_user,c.oid,'INSERT'),"
        "has_any_column_privilege(current_user,c.oid,'UPDATE') "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE c.relkind IN ('r','p','v','m','f') "
        "AND n.nspname <> 'information_schema' "
        "AND n.nspname NOT LIKE 'pg\\_%' ESCAPE '\\'"
    )
    for row in cursor.fetchall():
        schema_name, table_name = str(row[0]), str(row[1])
        actual = {
            "INSERT": bool(row[2]) or bool(row[6]),
            "UPDATE": bool(row[3]) or bool(row[7]),
            "DELETE": bool(row[4]),
            "TRUNCATE": bool(row[5]),
        }
        if (
            schema_name == application_schema
            and table_name in WORKFLOW_WRITER_CONDITIONAL_AUTOIMPORT_TABLES
        ):
            allowed = (
                set(WORKFLOW_WRITER_TABLE_PRIVILEGES[table_name])
                if autoimport_provisioned else set()
            )
        else:
            allowed = (
                set(WORKFLOW_WRITER_TABLE_PRIVILEGES.get(table_name, ()))
                if schema_name == application_schema
                else set()
            )
        if any(granted and privilege not in allowed for privilege, granted in actual.items()):
            raise ReadinessError("workflow_writer_database_privilege_excessive")
    for table in WORKFLOW_WRITER_AUTO_ID_TABLES:
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
        sequence = cursor.fetchone()[0]
        if sequence:
            cursor.execute(
                "SELECT has_sequence_privilege(current_user, %s, 'USAGE')",
                [sequence],
            )
            granted = cursor.fetchone()[0] is True
            if table in WORKFLOW_WRITER_CONDITIONAL_AUTO_ID_TABLES:
                if granted is not autoimport_provisioned:
                    raise ReadinessError(
                        "workflow_writer_database_privilege_excessive"
                        if granted else "workflow_writer_database_privilege_missing"
                    )
            elif not granted:
                raise ReadinessError("workflow_writer_database_privilege_missing")


def _validate_erp_reference_schema(cursor, *, writer: bool) -> None:
    tables = set(connection.introspection.table_names(cursor))
    expected = REQUIRED_ERP_REFERENCE_WRITER_COLUMNS if writer else REQUIRED_ERP_REFERENCE_COLUMNS
    for table, expected_columns in expected.items():
        if table not in tables:
            raise ReadinessError(
                "erp_reference_writer_schema_missing" if writer else "erp_reference_reader_schema_missing"
            )
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError(
                "erp_reference_writer_schema_incomplete" if writer else "erp_reference_reader_schema_incomplete"
            )
    present_indexes: set[str] = set()
    for table in expected:
        constraints = connection.introspection.get_constraints(cursor, table)
        present_indexes.update(
            name for name, value in constraints.items()
            if value.get("index") or value.get("unique")
        )
    required = REQUIRED_ERP_REFERENCE_WRITER_INDEXES if writer else REQUIRED_ERP_REFERENCE_READER_INDEXES
    if not required.issubset(present_indexes):
        raise ReadinessError("erp_reference_indexes_incomplete")


def _validate_erp_reference_state(cursor) -> None:
    try:
        validate_erp_reference_runtime_state(cursor)
    except WriterRuntimeGuardError as error:
        raise ReadinessError(error.code) from error
    if connection.vendor == "postgresql":
        cursor.execute("SHOW max_connections")
        if int(cursor.fetchone()[0]) < 80:
            raise ReadinessError("erp_reference_database_capacity_too_low")


def _validate_erp_reference_writer_authority(cursor) -> None:
    cursor.execute(
        "SELECT status,authority_epoch,cutover_id,migration_verify_run_id "
        "FROM erp_reference_write_authority WHERE id=1"
    )
    row = cursor.fetchone()
    if row is None or str(row[0]) != "postgres":
        raise ReadinessError("erp_reference_writer_authority_inactive")
    try:
        epoch = str(uuid.UUID(str(row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("erp_reference_writer_authority_invalid") from error
    if (
        epoch != settings.ERP_WRITE_AUTHORITY_EPOCH
        or str(row[2]) != settings.ERP_WRITE_CUTOVER_ID
        or not re.fullmatch(r"erp-reference-[0-9a-f]{32}", str(row[3] or ""))
    ):
        raise ReadinessError("erp_reference_writer_authority_mismatch")


def _validate_erp_reference_writer_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("erp_reference_writer_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "off":
        raise ReadinessError("erp_reference_writer_database_read_only")
    cursor.execute("SELECT current_schema()")
    application_schema = str(cursor.fetchone()[0])
    cursor.execute(
        "SELECT has_schema_privilege(current_user,current_schema(),'CREATE'),"
        "has_database_privilege(current_user,current_database(),'CREATE')"
    )
    if any(bool(value) for value in cursor.fetchone()):
        raise ReadinessError("erp_reference_writer_database_privilege_excessive")
    for table, privileges in ERP_REFERENCE_WRITER_TABLE_PRIVILEGES.items():
        if table == "sales_order_lines":
            for column in ("product_code", "category", "resolved_category"):
                cursor.execute(
                    "SELECT has_column_privilege(current_user,%s,%s,'SELECT')", [table, column]
                )
                if cursor.fetchone()[0] is not True:
                    raise ReadinessError("erp_reference_writer_database_privilege_missing")
            cursor.execute(
                "SELECT has_column_privilege(current_user,%s,%s,'UPDATE')",
                [table, "resolved_category"],
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("erp_reference_writer_database_privilege_missing")
            continue
        for privilege in privileges:
            cursor.execute(
                "SELECT has_table_privilege(current_user,%s,%s)", [table, privilege]
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("erp_reference_writer_database_privilege_missing")
    cursor.execute(
        "SELECT n.nspname,c.relname,"
        "has_table_privilege(current_user,c.oid,'INSERT'),"
        "has_table_privilege(current_user,c.oid,'UPDATE'),"
        "has_table_privilege(current_user,c.oid,'DELETE'),"
        "has_table_privilege(current_user,c.oid,'TRUNCATE'),"
        "has_any_column_privilege(current_user,c.oid,'INSERT'),"
        "has_any_column_privilege(current_user,c.oid,'UPDATE') "
        "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE c.relkind IN ('r','p','v','m','f') "
        "AND n.nspname<>'information_schema' AND n.nspname NOT LIKE 'pg\\_%' ESCAPE '\\'"
    )
    for row in cursor.fetchall():
        schema_name, table_name = str(row[0]), str(row[1])
        actual = {
            "INSERT": bool(row[2]) or bool(row[6]),
            "UPDATE": bool(row[3]) or bool(row[7]),
            "DELETE": bool(row[4]), "TRUNCATE": bool(row[5]),
        }
        allowed = (
            set(ERP_REFERENCE_WRITER_TABLE_PRIVILEGES.get(table_name, ()))
            if schema_name == application_schema else set()
        )
        if any(granted and privilege not in allowed for privilege, granted in actual.items()):
            raise ReadinessError("erp_reference_writer_database_privilege_excessive")
    for table in ERP_REFERENCE_WRITER_AUTO_ID_TABLES:
        cursor.execute("SELECT pg_get_serial_sequence(%s,'id')", [table])
        sequence = cursor.fetchone()[0]
        if sequence:
            cursor.execute(
                "SELECT has_sequence_privilege(current_user,%s,'USAGE')", [sequence]
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("erp_reference_writer_database_privilege_missing")


def _validate_customer_service_schema(cursor, *, writer: bool) -> None:
    tables = set(connection.introspection.table_names(cursor))
    expected = (
        REQUIRED_CUSTOMER_SERVICE_WRITER_COLUMNS
        if writer else REQUIRED_CUSTOMER_SERVICE_COLUMNS
    )
    for table, expected_columns in expected.items():
        if table not in tables:
            raise ReadinessError(
                "customer_service_writer_schema_missing"
                if writer else "customer_service_reader_schema_missing"
            )
        if not expected_columns.issubset(_column_names(cursor, table)):
            raise ReadinessError(
                "customer_service_writer_schema_incomplete"
                if writer else "customer_service_reader_schema_incomplete"
            )
    present_indexes: set[str] = set()
    for table in expected:
        constraints = connection.introspection.get_constraints(cursor, table)
        present_indexes.update(
            name for name, value in constraints.items()
            if value.get("index") or value.get("unique")
        )
    required_indexes = (
        REQUIRED_CUSTOMER_SERVICE_WRITER_INDEXES
        if writer else REQUIRED_CUSTOMER_SERVICE_READER_INDEXES
    )
    if not required_indexes.issubset(present_indexes):
        raise ReadinessError("customer_service_indexes_incomplete")


def _validate_customer_service_revision(cursor) -> None:
    cursor.execute(
        "SELECT revision, source_digest FROM customer_service_data_revisions "
        "WHERE domain='customer-service'"
    )
    row = cursor.fetchone()
    if row is None or int(row[0]) < 1 or not HEX_64.fullmatch(str(row[1] or "")):
        raise ReadinessError("customer_service_reader_revision_invalid")


def _validate_customer_service_connection_capacity(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("customer_service_database_not_postgresql")
        return
    cursor.execute("SHOW max_connections")
    if int(cursor.fetchone()[0]) < 80:
        raise ReadinessError("customer_service_database_capacity_too_low")


def _validate_customer_service_writer_authority(cursor) -> None:
    cursor.execute(
        "SELECT status, authority_epoch, cutover_id, migration_verify_run_id "
        "FROM customer_service_write_authority WHERE id=1"
    )
    row = cursor.fetchone()
    if row is None or str(row[0]) != "postgres":
        raise ReadinessError("customer_service_writer_authority_inactive")
    try:
        epoch = str(uuid.UUID(str(row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("customer_service_writer_authority_invalid") from error
    if (
        epoch != settings.CUSTOMER_SERVICE_WRITE_AUTHORITY_EPOCH
        or str(row[2]) != settings.CUSTOMER_SERVICE_WRITE_CUTOVER_ID
        or not re.fullmatch(r"customer-service-[0-9a-f]{32}", str(row[3] or ""))
    ):
        raise ReadinessError("customer_service_writer_authority_mismatch")


def _validate_customer_service_writer_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("customer_service_writer_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "off":
        raise ReadinessError("customer_service_writer_database_read_only")
    cursor.execute("SELECT current_schema()")
    application_schema = str(cursor.fetchone()[0])
    cursor.execute(
        "SELECT has_schema_privilege(current_user, current_schema(), 'CREATE'), "
        "has_database_privilege(current_user, current_database(), 'CREATE')"
    )
    if any(bool(value) for value in cursor.fetchone()):
        raise ReadinessError("customer_service_writer_database_privilege_excessive")
    for table, privileges in CUSTOMER_SERVICE_WRITER_TABLE_PRIVILEGES.items():
        for privilege in privileges:
            cursor.execute(
                "SELECT has_table_privilege(current_user, %s, %s)", [table, privilege]
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("customer_service_writer_database_privilege_missing")
    cursor.execute(
        "SELECT n.nspname,c.relname,"
        "has_table_privilege(current_user,c.oid,'INSERT'),"
        "has_table_privilege(current_user,c.oid,'UPDATE'),"
        "has_table_privilege(current_user,c.oid,'DELETE'),"
        "has_table_privilege(current_user,c.oid,'TRUNCATE'),"
        "has_any_column_privilege(current_user,c.oid,'INSERT'),"
        "has_any_column_privilege(current_user,c.oid,'UPDATE') "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE c.relkind IN ('r','p','v','m','f') "
        "AND n.nspname <> 'information_schema' "
        "AND n.nspname NOT LIKE 'pg\\_%' ESCAPE '\\'"
    )
    for row in cursor.fetchall():
        schema_name, table_name = str(row[0]), str(row[1])
        actual = {
            "INSERT": bool(row[2]) or bool(row[6]),
            "UPDATE": bool(row[3]) or bool(row[7]),
            "DELETE": bool(row[4]),
            "TRUNCATE": bool(row[5]),
        }
        allowed = (
            set(CUSTOMER_SERVICE_WRITER_TABLE_PRIVILEGES.get(table_name, ()))
            if schema_name == application_schema else set()
        )
        if any(granted and privilege not in allowed for privilege, granted in actual.items()):
            raise ReadinessError("customer_service_writer_database_privilege_excessive")
    for table in CUSTOMER_SERVICE_WRITER_AUTO_ID_TABLES:
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
        sequence = cursor.fetchone()[0]
        if sequence:
            cursor.execute(
                "SELECT has_sequence_privilege(current_user, %s, 'USAGE')", [sequence]
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("customer_service_writer_database_privilege_missing")


def _validate_writer_authority(cursor) -> str:
    cursor.execute(
        "SELECT status, authority_epoch, cutover_id "
        "FROM sales_write_authority WHERE id = 1"
    )
    row = cursor.fetchone()
    if row is None or str(row[0]) != "active":
        raise ReadinessError("sales_writer_authority_inactive")
    try:
        epoch = str(uuid.UUID(str(row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("sales_writer_authority_invalid") from error
    if (
        epoch != settings.SALES_WRITE_AUTHORITY_EPOCH
        or str(row[2]) != settings.SALES_WRITE_CUTOVER_ID
    ):
        raise ReadinessError("sales_writer_authority_mismatch")
    return str(row[2])


def _validate_writer_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("sales_writer_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "off":
        raise ReadinessError("sales_writer_database_read_only")
    for table, privileges in WRITER_TABLE_PRIVILEGES.items():
        for privilege in privileges:
            cursor.execute(
                "SELECT has_table_privilege(current_user, %s, %s)",
                [table, privilege],
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("sales_writer_database_privilege_missing")
    for table, privileges in WRITER_FORBIDDEN_PROTECTED_TABLE_PRIVILEGES.items():
        for privilege in privileges:
            cursor.execute(
                "SELECT has_table_privilege(current_user, %s, %s)",
                [table, privilege],
            )
            if cursor.fetchone()[0] is not False:
                raise ReadinessError("sales_writer_database_privilege_excessive")
            if privilege in {"INSERT", "UPDATE"}:
                cursor.execute(
                    "SELECT has_any_column_privilege(current_user, %s, %s)",
                    [table, privilege],
                )
                if cursor.fetchone()[0] is not False:
                    raise ReadinessError("sales_writer_database_privilege_excessive")
    for table in WRITER_AUTO_ID_TABLES:
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
        sequence = cursor.fetchone()[0]
        if sequence:
            cursor.execute(
                "SELECT has_sequence_privilege(current_user, %s, 'USAGE')",
                [sequence],
            )
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("sales_writer_database_privilege_missing")


def _validate_reader_state(cursor) -> None:
    try:
        validate_erp_reference_runtime_state(cursor)
    except WriterRuntimeGuardError as error:
        raise ReadinessError(error.code) from error
    cursor.execute(
        "SELECT revision, source_digest FROM sales_data_revisions WHERE domain='sales'"
    )
    row = cursor.fetchone()
    if row is None or int(row[0]) < 1 or not HEX_64.fullmatch(str(row[1] or "")):
        raise ReadinessError("sales_reader_revision_invalid")


# Business-level smoke: the readiness checks above only prove schema, index,
# privilege and authority metadata. They cannot see a broken ORM join, a
# serialization regression, or a resolved-category lookup failure, because
# none of them execute the actual aggregate query a real page issues. This
# probe reruns the same query shape the sales summary endpoint builds — same
# queryset helper, same aggregate expressions, same unrestricted principal
# posture a trusted internal caller holds — over a tiny, fixed, read-only
# scope. It never writes, never takes a data-dependent assertion (no fixed
# totals, since real sales data changes daily), and only asserts the query
# executes and returns the expected shape with non-null integers.
def _validate_sales_business_smoke(cursor) -> None:
    from sales.query import metric_aggregates, sales_queryset

    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    start_date = (today - timedelta(days=1)).isoformat()
    end_exclusive = (today + timedelta(days=1)).isoformat()
    try:
        queryset, scope_mode = sales_queryset(
            start_date=start_date, end_exclusive=end_exclusive, principal=None,
        )
        aggregate = queryset.aggregate(**metric_aggregates())
    except Exception as error:  # ORM/driver detail must stay out of HTTP.
        raise ReadinessError("sales_business_smoke_query_failed") from error
    if scope_mode != "unrestricted":
        raise ReadinessError("sales_business_smoke_scope_invalid")
    required = {
        "gross_sales_cents", "refund_amount_cents",
        "net_sales_excluding_accessories_cents", "cost_amount_cents",
        "gross_profit_cents", "net_quantity", "order_count", "line_count",
    }
    if not required.issubset(aggregate) or any(
        not isinstance(aggregate[key], int) for key in required
    ):
        raise ReadinessError("sales_business_smoke_shape_invalid")


# Same rationale as the sales probe above, scoped to the inventory stock-line
# read path: it exercises a real filtered aggregate against the latest
# published snapshot instead of only confirming the table/columns exist. A
# fresh environment with no completed batch yet is not a failure — there is
# no business data to probe, so the check degrades to a no-op rather than
# blocking an otherwise-healthy fresh deployment.
def _validate_inventory_business_smoke(cursor) -> None:
    from django.db.models import Count, Sum

    from inventory.models import InventoryImportBatch, InventoryStockLine

    try:
        latest_batch = (
            InventoryImportBatch.objects.filter(dataset="stock", status="completed")
            .order_by("-snapshot_date", "-completed_at")
            .values_list("snapshot_date", flat=True)
            .first()
        )
        if latest_batch is None:
            return
        aggregate = InventoryStockLine.objects.filter(
            snapshot_date=latest_batch,
        ).aggregate(
            row_count=Count("id"), available_quantity=Sum("available_quantity"),
        )
    except Exception as error:  # ORM/driver detail must stay out of HTTP.
        raise ReadinessError("inventory_business_smoke_query_failed") from error
    if not isinstance(aggregate.get("row_count"), int):
        raise ReadinessError("inventory_business_smoke_shape_invalid")
    if aggregate["row_count"] > 0 and not isinstance(
        aggregate.get("available_quantity"), int
    ):
        raise ReadinessError("inventory_business_smoke_shape_invalid")


@require_GET
def live(_request):
    return _response({"status": "ok", "service": "teruisi-django"})


# Separate from `ready()` on purpose: these business-level smoke probes run a
# real aggregate query (cold-cache ~1.7-6s, see docs/post-release-business-
# smoke-20261028/REPORT.md) against sales or inventory data. `ready()` is
# polled by the startup script with a 2s HTTP timeout and by the publish
# pipeline with a 15s timeout; either budget can be blown by this probe alone,
# turning a slow-but-healthy database into a startup failure. This endpoint
# carries the same probes without sharing `ready()`'s time budget, and is
# meant to be polled independently and less aggressively.
# Process roles that `ready()` dispatches to a different domain's readiness
# check entirely (ai_reader/ai_writer delegate to ai_assistant.health, and
# every other named *_writer/*_reader role below belongs to a domain that has
# no business-smoke probe of its own). Any role not in this set is the sales
# reader/writer's implicit "else" branch in `ready()`, which is the only
# branch `_validate_sales_business_smoke` ran from.
_NON_SALES_DOMAIN_PROCESS_ROLES = frozenset({
    "ai_reader", "ai_writer",
    "finance_writer", "finance_reader",
    "netshop_writer", "netshop_reader",
    "market_writer", "market_reader",
    "products_writer", "products_reader",
    "workflow_writer", "workflow_reader",
    "erp_reference_writer", "erp_reference_reader",
    "customer_service_writer", "customer_service_reader",
    "bi_reader",
    "access_control_writer", "access_control_reader",
})


@require_GET
def business_smoke(_request):
    role = settings.DJANGO_PROCESS_ROLE
    inventory_writer_process = role == "inventory_writer"
    inventory_reader_process = role == "inventory_reader"
    runs_sales_probe = (
        role not in _NON_SALES_DOMAIN_PROCESS_ROLES
        and not inventory_writer_process
        and not inventory_reader_process
    )
    try:
        with connection.cursor() as cursor:
            if runs_sales_probe:
                _validate_sales_business_smoke(cursor)
            if inventory_writer_process or inventory_reader_process:
                _validate_inventory_business_smoke(cursor)
    except ReadinessError as error:
        logger.warning("business_smoke_failed code=%s", error.code)
        return _response(
            {
                "status": "not_ready",
                "service": "teruisi-django",
                "code": error.code,
            },
            status=503,
        )
    except Exception as error:  # Database/driver details must stay out of HTTP.
        logger.exception(
            "business_smoke_failed code=business_smoke_probe_error type=%s",
            type(error).__name__,
        )
        return _response(
            {
                "status": "not_ready",
                "service": "teruisi-django",
                "code": "business_smoke_probe_error",
            },
            status=503,
        )
    return _response({"status": "ok", "service": "teruisi-django"})


def _validate_access_control_schema(cursor, *, writer: bool) -> None:
    expected = REQUIRED_ACCESS_CONTROL_WRITER_COLUMNS if writer else REQUIRED_ACCESS_CONTROL_COLUMNS
    tables = set(connection.introspection.table_names(cursor))
    for table, columns in expected.items():
        if table not in tables:
            raise ReadinessError("access_control_writer_schema_missing" if writer else "access_control_reader_schema_missing")
        if not columns.issubset(_column_names(cursor, table)):
            raise ReadinessError("access_control_writer_schema_incomplete" if writer else "access_control_reader_schema_incomplete")
    present_indexes: set[str] = set()
    for table in REQUIRED_ACCESS_CONTROL_COLUMNS:
        present_indexes.update(
            name for name, value in connection.introspection.get_constraints(cursor, table).items()
            if value.get("index") or value.get("unique")
        )
    if not REQUIRED_ACCESS_CONTROL_INDEXES.issubset(present_indexes):
        raise ReadinessError("access_control_indexes_incomplete")


def _validate_access_control_state(cursor) -> None:
    cursor.execute(
        "SELECT revision,source_digest FROM access_control_data_revisions "
        "WHERE domain='access-control'"
    )
    row = cursor.fetchone()
    if row is None or int(row[0]) < 1 or not HEX_64.fullmatch(str(row[1] or "")):
        raise ReadinessError("access_control_revision_invalid")
    cursor.execute(
        "SELECT code,rank,permissions FROM access_control_roles ORDER BY rank"
    )
    role_rows = []
    try:
        for code, rank, permissions in cursor.fetchall():
            normalized_permissions = json.loads(permissions) if isinstance(permissions, str) else permissions
            role_rows.append((code, rank, normalized_permissions))
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise ReadinessError("access_control_role_catalog_invalid") from error
    if role_rows != ACCESS_CONTROL_ROLE_CONTRACT:
        raise ReadinessError("access_control_role_catalog_invalid")
    cursor.execute(
        "SELECT role,status,scope FROM access_control_users "
        "WHERE email='dengweizhang321@gmail.com'"
    )
    bootstrap = cursor.fetchone()
    if bootstrap is None or tuple(bootstrap) != ("admin", "active", None):
        raise ReadinessError("access_control_bootstrap_admin_invalid")


def _validate_access_control_writer_authority(cursor) -> None:
    cursor.execute(
        "SELECT status,authority_epoch,cutover_id,migration_verify_run_id "
        "FROM access_control_write_authority WHERE id=1"
    )
    row = cursor.fetchone()
    if row is None or str(row[0]) != "postgres":
        raise ReadinessError("access_control_writer_authority_inactive")
    try:
        epoch = str(uuid.UUID(str(row[1])))
    except (ValueError, TypeError, AttributeError) as error:
        raise ReadinessError("access_control_writer_authority_invalid") from error
    if (
        epoch != settings.ACCESS_CONTROL_WRITE_AUTHORITY_EPOCH
        or str(row[2]) != settings.ACCESS_CONTROL_WRITE_CUTOVER_ID
        or not re.fullmatch(r"access-control-[0-9a-f]{32}", str(row[3] or ""))
    ):
        raise ReadinessError("access_control_writer_authority_mismatch")


def _validate_access_control_runtime_role(cursor) -> str:
    cursor.execute("SELECT current_schema()")
    application_schema = str(cursor.fetchone()[0])
    cursor.execute(
        "SELECT rolsuper,rolinherit,rolcreaterole,rolcreatedb,rolcanlogin,"
        "rolreplication,rolbypassrls FROM pg_catalog.pg_roles WHERE rolname=current_user"
    )
    role = cursor.fetchone()
    if role is None or tuple(bool(value) for value in role) != (False, False, False, False, True, False, False):
        raise ReadinessError("access_control_database_role_attributes_excessive")
    cursor.execute(
        "SELECT has_schema_privilege(current_user,current_schema(),'CREATE'),"
        "has_database_privilege(current_user,current_database(),'CREATE')"
    )
    if any(bool(value) for value in cursor.fetchone()):
        raise ReadinessError("access_control_database_privilege_excessive")
    return application_schema


def _validate_access_control_table_permissions(cursor, expected: dict[str, tuple[str, ...]]) -> None:
    for table, privileges in expected.items():
        for privilege in privileges:
            cursor.execute("SELECT has_table_privilege(current_user,%s,%s)", [table, privilege])
            if cursor.fetchone()[0] is not True:
                raise ReadinessError("access_control_database_privilege_missing")
    application_schema = _validate_access_control_runtime_role(cursor)
    cursor.execute(
        "SELECT n.nspname,c.relname,has_table_privilege(current_user,c.oid,'SELECT'),"
        "has_table_privilege(current_user,c.oid,'INSERT'),"
        "has_table_privilege(current_user,c.oid,'UPDATE'),"
        "has_table_privilege(current_user,c.oid,'DELETE'),"
        "has_table_privilege(current_user,c.oid,'TRUNCATE'),"
        "has_any_column_privilege(current_user,c.oid,'INSERT'),"
        "has_any_column_privilege(current_user,c.oid,'UPDATE') "
        "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "WHERE c.relkind IN ('r','p','v','m','f') AND n.nspname=current_schema()"
    )
    for row in cursor.fetchall():
        schema_name, table_name = str(row[0]), str(row[1])
        actual = {
            "SELECT": bool(row[2]), "INSERT": bool(row[3]) or bool(row[7]),
            "UPDATE": bool(row[4]) or bool(row[8]), "DELETE": bool(row[5]),
            "TRUNCATE": bool(row[6]),
        }
        allowed = set(expected.get(table_name, ())) if schema_name == application_schema else set()
        if any(granted and privilege not in allowed for privilege, granted in actual.items()):
            raise ReadinessError("access_control_database_privilege_excessive")


def _validate_access_control_reader_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("access_control_reader_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "on":
        raise ReadinessError("database_role_not_read_only")
    _validate_access_control_table_permissions(cursor, ACCESS_CONTROL_READER_TABLE_PRIVILEGES)


def _validate_access_control_writer_permissions(cursor) -> None:
    if connection.vendor != "postgresql":
        if settings.DJANGO_ENVIRONMENT == "production":
            raise ReadinessError("access_control_writer_database_not_postgresql")
        return
    cursor.execute("SHOW transaction_read_only")
    if cursor.fetchone()[0] != "off":
        raise ReadinessError("access_control_writer_database_read_only")
    _validate_access_control_table_permissions(cursor, ACCESS_CONTROL_WRITER_TABLE_PRIVILEGES)
    for table, column in ACCESS_CONTROL_WRITER_AUTO_ID_TABLES:
        cursor.execute(
            "SELECT pg_get_serial_sequence(%s,%s)",
            [table, column],
        )
        sequence_name = cursor.fetchone()[0]
        if not sequence_name:
            raise ReadinessError("access_control_writer_sequence_missing")
        cursor.execute(
            "SELECT has_sequence_privilege(current_user,%s,'USAGE')",
            [sequence_name],
        )
        if cursor.fetchone()[0] is not True:
            raise ReadinessError("access_control_writer_database_privilege_missing")


@require_GET
def ready(_request):
    if settings.DJANGO_PROCESS_ROLE in {"ai_reader", "ai_writer"}:
        from ai_assistant.health import ready as ai_ready
        return ai_ready()
    writer_process = settings.DJANGO_PROCESS_ROLE == "sales_writer"
    finance_writer_process = settings.DJANGO_PROCESS_ROLE == "finance_writer"
    finance_reader_process = settings.DJANGO_PROCESS_ROLE == "finance_reader"
    netshop_writer_process = settings.DJANGO_PROCESS_ROLE == "netshop_writer"
    netshop_reader_process = settings.DJANGO_PROCESS_ROLE == "netshop_reader"
    market_writer_process = settings.DJANGO_PROCESS_ROLE == "market_writer"
    market_reader_process = settings.DJANGO_PROCESS_ROLE == "market_reader"
    products_writer_process = settings.DJANGO_PROCESS_ROLE == "products_writer"
    products_reader_process = settings.DJANGO_PROCESS_ROLE == "products_reader"
    inventory_writer_process = settings.DJANGO_PROCESS_ROLE == "inventory_writer"
    inventory_reader_process = settings.DJANGO_PROCESS_ROLE == "inventory_reader"
    workflow_writer_process = settings.DJANGO_PROCESS_ROLE == "workflow_writer"
    workflow_reader_process = settings.DJANGO_PROCESS_ROLE == "workflow_reader"
    erp_reference_writer_process = settings.DJANGO_PROCESS_ROLE == "erp_reference_writer"
    erp_reference_reader_process = settings.DJANGO_PROCESS_ROLE == "erp_reference_reader"
    customer_service_writer_process = settings.DJANGO_PROCESS_ROLE == "customer_service_writer"
    customer_service_reader_process = settings.DJANGO_PROCESS_ROLE == "customer_service_reader"
    bi_reader_process = settings.DJANGO_PROCESS_ROLE == "bi_reader"
    access_control_writer_process = settings.DJANGO_PROCESS_ROLE == "access_control_writer"
    access_control_reader_process = settings.DJANGO_PROCESS_ROLE == "access_control_reader"
    try:
        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                from system_datasets.permissions import validate_reader_columns
                validate_reader_columns(cursor, settings.DJANGO_PROCESS_ROLE)
            if access_control_writer_process:
                _validate_access_control_schema(cursor, writer=True)
                _validate_access_control_state(cursor)
                _validate_access_control_writer_authority(cursor)
                _validate_access_control_writer_permissions(cursor)
            elif access_control_reader_process:
                _validate_access_control_schema(cursor, writer=False)
                _validate_access_control_state(cursor)
                if settings.DJANGO_EXPECT_READ_ONLY:
                    _validate_access_control_reader_permissions(cursor)
            elif bi_reader_process:
                _validate_bi_reader_state(cursor)
                if settings.DJANGO_EXPECT_READ_ONLY:
                    if connection.vendor != "postgresql":
                        raise ReadinessError("database_role_not_read_only")
                    cursor.execute("SHOW transaction_read_only")
                    if cursor.fetchone()[0] != "on":
                        raise ReadinessError("database_role_not_read_only")
            elif erp_reference_writer_process:
                _validate_erp_reference_schema(cursor, writer=True)
                _validate_erp_reference_state(cursor)
                _validate_erp_reference_writer_authority(cursor)
                _validate_erp_reference_writer_permissions(cursor)
            elif erp_reference_reader_process:
                _validate_erp_reference_schema(cursor, writer=False)
                _validate_erp_reference_state(cursor)
                if settings.DJANGO_EXPECT_READ_ONLY:
                    if connection.vendor != "postgresql":
                        raise ReadinessError("database_role_not_read_only")
                    cursor.execute("SHOW transaction_read_only")
                    if cursor.fetchone()[0] != "on":
                        raise ReadinessError("database_role_not_read_only")
            elif customer_service_writer_process:
                _validate_customer_service_schema(cursor, writer=True)
                _validate_customer_service_revision(cursor)
                _validate_customer_service_connection_capacity(cursor)
                _validate_customer_service_writer_authority(cursor)
                _validate_customer_service_writer_permissions(cursor)
            elif customer_service_reader_process:
                _validate_customer_service_schema(cursor, writer=False)
                _validate_customer_service_revision(cursor)
                _validate_customer_service_connection_capacity(cursor)
                if settings.DJANGO_EXPECT_READ_ONLY:
                    if connection.vendor != "postgresql":
                        raise ReadinessError("database_role_not_read_only")
                    cursor.execute("SHOW transaction_read_only")
                    if cursor.fetchone()[0] != "on":
                        raise ReadinessError("database_role_not_read_only")
            elif workflow_writer_process:
                _validate_workflow_schema(cursor, writer=True)
                _validate_workflow_revision(cursor)
                _validate_workflow_writer_authority(cursor)
                _validate_workflow_writer_permissions(cursor)
            elif workflow_reader_process:
                _validate_workflow_schema(cursor, writer=False)
                _validate_workflow_revision(cursor)
                if settings.DJANGO_EXPECT_READ_ONLY:
                    if connection.vendor != "postgresql":
                        raise ReadinessError("database_role_not_read_only")
                    cursor.execute("SHOW transaction_read_only")
                    if cursor.fetchone()[0] != "on":
                        raise ReadinessError("database_role_not_read_only")
            elif inventory_writer_process:
                _validate_inventory_schema(cursor, writer=True)
                _validate_inventory_revision(cursor)
                _validate_inventory_writer_authority(cursor)
                _validate_reader_state(cursor)
                _validate_inventory_writer_permissions(cursor)
            elif inventory_reader_process:
                _validate_inventory_schema(cursor, writer=False)
                _validate_inventory_revision(cursor)
                _validate_reader_state(cursor)
                _validate_inventory_arrival_read()
                if settings.DJANGO_EXPECT_READ_ONLY:
                    if connection.vendor != "postgresql":
                        raise ReadinessError("database_role_not_read_only")
                    cursor.execute("SHOW transaction_read_only")
                    if cursor.fetchone()[0] != "on":
                        raise ReadinessError("database_role_not_read_only")
            elif products_writer_process:
                _validate_products_schema(cursor, writer=True)
                _validate_products_revision(cursor)
                _validate_products_writer_authority(cursor)
                _validate_products_writer_permissions(cursor)
            elif products_reader_process:
                _validate_products_schema(cursor, writer=False)
                _validate_products_revision(cursor)
                _validate_reader_state(cursor)
                if settings.DJANGO_EXPECT_READ_ONLY:
                    if connection.vendor != "postgresql":
                        raise ReadinessError("database_role_not_read_only")
                    cursor.execute("SHOW transaction_read_only")
                    if cursor.fetchone()[0] != "on":
                        raise ReadinessError("database_role_not_read_only")
            elif market_writer_process:
                _validate_market_schema(cursor, writer=True)
                _validate_market_revision(cursor)
                _validate_market_writer_authority(cursor)
                _validate_market_writer_permissions(cursor)
            elif market_reader_process:
                _validate_market_schema(cursor, writer=False)
                _validate_market_revision(cursor)
                if settings.DJANGO_EXPECT_READ_ONLY:
                    if connection.vendor != "postgresql":
                        raise ReadinessError("database_role_not_read_only")
                    cursor.execute("SHOW transaction_read_only")
                    if cursor.fetchone()[0] != "on":
                        raise ReadinessError("database_role_not_read_only")
            elif netshop_writer_process:
                _validate_netshop_schema(cursor, writer=True)
                _validate_netshop_revision(cursor)
                _validate_netshop_writer_authority(cursor)
                _validate_netshop_writer_permissions(cursor)
            elif netshop_reader_process:
                _validate_netshop_schema(cursor, writer=False)
                _validate_netshop_revision(cursor)
                if settings.DJANGO_EXPECT_READ_ONLY:
                    if connection.vendor != "postgresql":
                        raise ReadinessError("database_role_not_read_only")
                    cursor.execute("SHOW transaction_read_only")
                    if cursor.fetchone()[0] != "on":
                        raise ReadinessError("database_role_not_read_only")
            elif finance_writer_process:
                _validate_finance_schema(cursor, writer=True)
                _validate_finance_revision(cursor)
                _validate_finance_writer_authority(cursor)
                _validate_finance_writer_permissions(cursor)
            elif finance_reader_process:
                _validate_finance_schema(cursor, writer=False)
                _validate_finance_revision(cursor)
                _validate_finance_source_reader_permissions(cursor)
                if settings.DJANGO_EXPECT_READ_ONLY:
                    if connection.vendor != "postgresql":
                        raise ReadinessError("database_role_not_read_only")
                    cursor.execute("SHOW transaction_read_only")
                    if cursor.fetchone()[0] != "on":
                        raise ReadinessError("database_role_not_read_only")
            elif writer_process:
                _validate_writer_schema(cursor)
                cutover_id = _validate_writer_authority(cursor)
                _validate_writer_permissions(cursor)
                # Sales imports resolve ERP categories in the same transaction. A
                # writer therefore fails closed unless the independent ERP domain
                # is on its terminal PostgreSQL authority and its exact revision,
                # scopes, batches, and facts agree.
                try:
                    validate_writer_runtime_state(cutover_id=cutover_id, cursor=cursor)
                except WriterRuntimeGuardError as error:
                    raise ReadinessError(error.code) from error
            else:
                _validate_schema(cursor)
                _validate_reader_state(cursor)
                if settings.DJANGO_EXPECT_READ_ONLY:
                    if connection.vendor != "postgresql":
                        raise ReadinessError("database_role_not_read_only")
                    cursor.execute("SHOW transaction_read_only")
                    if cursor.fetchone()[0] != "on":
                        raise ReadinessError("database_role_not_read_only")
    except ReadinessError as error:
        logger.warning("readiness_failed code=%s", error.code)
        return _response(
            {
                "status": "not_ready",
                "service": "teruisi-django",
                "code": (
                    "access_control_writer_unavailable"
                    if access_control_writer_process
                    else "access_control_reader_unavailable"
                    if access_control_reader_process
                    else "bi_reader_unavailable"
                    if bi_reader_process
                    else "erp_reference_writer_unavailable"
                    if erp_reference_writer_process
                    else "erp_reference_reader_unavailable"
                    if erp_reference_reader_process
                    else "customer_service_writer_unavailable"
                    if customer_service_writer_process
                    else "customer_service_reader_unavailable"
                    if customer_service_reader_process
                    else "workflow_writer_unavailable"
                    if workflow_writer_process
                    else "workflow_reader_unavailable"
                    if workflow_reader_process
                    else "inventory_writer_unavailable"
                    if inventory_writer_process
                    else "inventory_reader_unavailable"
                    if inventory_reader_process
                    else "products_writer_unavailable"
                    if products_writer_process
                    else "products_reader_unavailable"
                    if products_reader_process
                    else "market_writer_unavailable"
                    if market_writer_process
                    else "market_reader_unavailable"
                    if market_reader_process
                    else "finance_writer_unavailable"
                    if finance_writer_process
                    else "finance_reader_unavailable"
                    if finance_reader_process
                    else "netshop_writer_unavailable"
                    if netshop_writer_process
                    else "netshop_reader_unavailable"
                    if netshop_reader_process
                    else "sales_writer_unavailable"
                    if writer_process
                    else "sales_reader_unavailable"
                ),
            },
            status=503,
        )
    except Exception as error:  # Database/driver details must stay out of HTTP.
        logger.exception(
            "readiness_failed code=sales_reader_probe_error type=%s",
            type(error).__name__,
        )
        return _response(
            {
                "status": "not_ready",
                "service": "teruisi-django",
                "code": (
                    "access_control_writer_unavailable"
                    if access_control_writer_process
                    else "access_control_reader_unavailable"
                    if access_control_reader_process
                    else "bi_reader_unavailable"
                    if bi_reader_process
                    else "erp_reference_writer_unavailable"
                    if erp_reference_writer_process
                    else "erp_reference_reader_unavailable"
                    if erp_reference_reader_process
                    else "customer_service_writer_unavailable"
                    if customer_service_writer_process
                    else "customer_service_reader_unavailable"
                    if customer_service_reader_process
                    else "workflow_writer_unavailable"
                    if workflow_writer_process
                    else "workflow_reader_unavailable"
                    if workflow_reader_process
                    else "inventory_writer_unavailable"
                    if inventory_writer_process
                    else "inventory_reader_unavailable"
                    if inventory_reader_process
                    else "products_writer_unavailable"
                    if products_writer_process
                    else "products_reader_unavailable"
                    if products_reader_process
                    else "market_writer_unavailable"
                    if market_writer_process
                    else "market_reader_unavailable"
                    if market_reader_process
                    else "finance_writer_unavailable"
                    if finance_writer_process
                    else "finance_reader_unavailable"
                    if finance_reader_process
                    else "netshop_writer_unavailable"
                    if netshop_writer_process
                    else "netshop_reader_unavailable"
                    if netshop_reader_process
                    else "sales_writer_unavailable"
                    if writer_process
                    else "sales_reader_unavailable"
                ),
            },
            status=503,
        )
    payload = {
        "status": "ready",
        "service": "teruisi-django",
        "database": "ready",
    }
    if access_control_writer_process:
        payload["accessControlWriter"] = "ready"
    elif access_control_reader_process:
        payload["accessControlReader"] = "ready"
    elif bi_reader_process:
        payload["biReader"] = "ready"
    elif erp_reference_writer_process:
        payload["erpReferenceWriter"] = "ready"
    elif erp_reference_reader_process:
        payload["erpReferenceReader"] = "ready"
    elif customer_service_writer_process:
        payload["customerServiceWriter"] = "ready"
    elif customer_service_reader_process:
        payload["customerServiceReader"] = "ready"
    elif workflow_writer_process:
        payload["workflowWriter"] = "ready"
    elif workflow_reader_process:
        payload["workflowReader"] = "ready"
    elif inventory_writer_process:
        payload["inventoryWriter"] = "ready"
    elif inventory_reader_process:
        payload["inventoryReader"] = "ready"
    elif products_writer_process:
        payload["productsWriter"] = "ready"
    elif products_reader_process:
        payload["productsReader"] = "ready"
    elif market_writer_process:
        payload["marketWriter"] = "ready"
    elif market_reader_process:
        payload["marketReader"] = "ready"
    elif netshop_writer_process:
        payload["netshopWriter"] = "ready"
    elif netshop_reader_process:
        payload["netshopReader"] = "ready"
    elif finance_writer_process:
        payload["financeWriter"] = "ready"
    elif finance_reader_process:
        payload["financeReader"] = "ready"
    else:
        payload["writer" if writer_process else "reader"] = "ready"
    return _response(payload)
