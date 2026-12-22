"""The only place in the market app that reads netshop tables.

The market reader role holds column-level SELECT (see own_sales_permissions), so
no query here may name a column outside that list, default ordering included.
"""
import re

from django.db import connection
from django.db.models import Q

from netshop.models import NetshopDataRevision, NetshopRow

OWN_SALES_SOURCE = "jd_sku_daily"
OWN_SALES_DATASETS = ("sku_daily", "spu_daily")
# These sources list products in our own shops. Keyword and ranking sources must
# not be added: they can name other sellers' products.
OWN_IDENTITY_SOURCES = ("jd_sku_daily", "jd_product_master", "jd_yimei_sku", "jd_promotion", "jackyun_shop_goods")
CODE_CHUNK_SIZE = 500
MAX_NARROWED_CODES = 1_000
HEX_64_RE = re.compile(r"^[a-f0-9]{64}$")


def own_sales_revision() -> str | None:
    # netshop.query.revision_value also selects updated_at, which this role cannot read.
    row = NetshopDataRevision.objects.filter(domain="netshop").values("revision", "source_digest").first()
    if row is None or not HEX_64_RE.fullmatch(row["source_digest"] or ""):
        return None
    return f"{row['revision']}:{row['source_digest'][:12]}"


def _matching_codes(codes, columns) -> set[str]:
    values = sorted({code for code in codes if code})
    sources = ",".join(["%s"] * len(OWN_IDENTITY_SOURCES))
    # One EXISTS per column so that each can use its own index.
    condition = " OR ".join(
        f"EXISTS (SELECT 1 FROM netshop_rows n WHERE n.source IN ({sources}) AND n.{column}=codes.code)"
        for column in columns
    )
    found: set[str] = set()
    with connection.cursor() as cursor:
        for offset in range(0, len(values), CODE_CHUNK_SIZE):
            chunk = values[offset : offset + CODE_CHUNK_SIZE]
            rows = ",".join(["(%s)"] * len(chunk))
            cursor.execute(
                f"WITH codes(code) AS (VALUES {rows}) SELECT code FROM codes WHERE {condition}",
                [*chunk, *(OWN_IDENTITY_SOURCES * len(columns))],
            )
            found.update(row[0] for row in cursor.fetchall())
    return found


def owned_codes(sku_codes, spu_codes) -> set[str]:
    return _matching_codes(sku_codes, ("sku_id", "product_code")) | _matching_codes(spu_codes, ("spu_id",))


def own_daily_amounts(sku_codes, spu_codes, start, end):
    """Yield (dataset, sku_id, spu_id, business_date, transaction_amount_cents)."""
    rows = NetshopRow.objects.filter(
        source=OWN_SALES_SOURCE,
        dataset__in=OWN_SALES_DATASETS,
        business_date__gte=start,
        business_date__lte=end,
    )
    if len(sku_codes) + len(spu_codes) <= MAX_NARROWED_CODES:
        rows = rows.filter(Q(dataset="sku_daily", sku_id__in=sku_codes) | Q(dataset="spu_daily", spu_id__in=spu_codes))
    return rows.order_by().values_list(
        "dataset", "sku_id", "spu_id", "business_date", "transaction_amount_cents"
    ).iterator(chunk_size=2_000)
