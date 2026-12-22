"""Column-only netshop reads behind the market page's own-shop sales."""
from psycopg import sql

NETSHOP_ROW_COLUMNS = ("source", "dataset", "business_date", "sku_id", "spu_id", "product_code",
                       "transaction_amount_cents")
NETSHOP_REVISION_COLUMNS = ("domain", "revision", "source_digest")
_TABLES = (("netshop_rows", NETSHOP_ROW_COLUMNS), ("netshop_data_revisions", NETSHOP_REVISION_COLUMNS))


def grant_own_sales_read(cursor, role="teruisi_market_reader"):
    for table, columns in _TABLES:
        cursor.execute(sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
            sql.SQL(",").join(map(sql.Identifier, columns)), sql.Identifier(table), sql.Identifier(role)))


def revoke_own_sales_read(cursor, role="teruisi_market_reader"):
    for table, columns in _TABLES:
        cursor.execute(sql.SQL("REVOKE SELECT ({}) ON {} FROM {}").format(
            sql.SQL(",").join(map(sql.Identifier, columns)), sql.Identifier(table), sql.Identifier(role)))


def validate_own_sales_read(cursor):
    for table, columns in _TABLES:
        for column in columns:
            cursor.execute("SELECT has_column_privilege(current_user,%s,%s,'SELECT')", [table, column])
            if cursor.fetchone()[0] is not True:
                raise ValueError("market_reader_own_sales_columns_missing")
