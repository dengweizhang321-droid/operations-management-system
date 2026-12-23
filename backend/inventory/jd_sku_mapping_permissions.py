"""Column-only netshop reads behind the JD SKU to ERP code lookup."""
from psycopg import sql

NETSHOP_ROW_COLUMNS = ("source", "dataset", "last_import_batch_id", "warehouse_type", "sku_id", "spu_id",
                       "product_code")
NETSHOP_BATCH_COLUMNS = ("id", "source", "dataset", "status", "row_count", "snapshot_date", "completed_at",
                         "created_at")
_TABLES = (("netshop_rows", NETSHOP_ROW_COLUMNS), ("netshop_import_batches", NETSHOP_BATCH_COLUMNS))


def grant_jd_sku_mapping_read(cursor, role="teruisi_inventory_reader"):
    for table, columns in _TABLES:
        cursor.execute(sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
            sql.SQL(",").join(map(sql.Identifier, columns)), sql.Identifier(table), sql.Identifier(role)))


def validate_jd_sku_mapping_read(cursor):
    for table, columns in _TABLES:
        for column in columns:
            cursor.execute("SELECT has_column_privilege(current_user,%s,%s,'SELECT')", [table, column])
            if cursor.fetchone()[0] is not True:
                raise ValueError("inventory_reader_jd_sku_mapping_columns_missing")
