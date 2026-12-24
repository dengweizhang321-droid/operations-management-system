"""Column-only ERP reference reads behind JD SKU -> ERP lookup & SKU attributes."""
from psycopg import sql

ERP_REVISION_COLUMNS = ("domain", "revision", "source_digest")
ERP_PRODUCT_COLUMNS = (
    "product_code",
    "product_name",
    "specification",
    "barcode",
    "last_import_batch_id",
)
ERP_COMBO_COLUMNS = (
    "id",
    "parent_code",
    "parent_name",
    "child_code",
    "child_name",
    "child_quantity_milli",
    "last_import_batch_id",
)
ERP_BATCH_COLUMNS = ("id", "completed_at", "created_at")

_TABLES = (
    ("sales_data_revisions", ERP_REVISION_COLUMNS),
    ("erp_product_master", ERP_PRODUCT_COLUMNS),
    ("erp_combo_items", ERP_COMBO_COLUMNS),
    ("erp_reference_import_batches_pg", ERP_BATCH_COLUMNS),
)


def grant_jd_sku_erp_lookup_read(cursor, role="teruisi_netshop_reader"):
    for table, columns in _TABLES:
        cursor.execute(
            sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
                sql.SQL(",").join(map(sql.Identifier, columns)),
                sql.Identifier(table),
                sql.Identifier(role),
            )
        )


def validate_jd_sku_erp_lookup_read(cursor):
    for table, columns in _TABLES:
        for column in columns:
            cursor.execute(
                "SELECT has_column_privilege(current_user,%s,%s,'SELECT')",
                [table, column],
            )
            if cursor.fetchone()[0] is not True:
                raise ValueError("netshop_reader_jd_sku_erp_lookup_columns_missing")
