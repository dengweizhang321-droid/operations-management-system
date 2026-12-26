"""Pages that may be granted to a store-bound account.

Granting a page here opens nothing by itself: a page is reachable only after its
endpoints declare it (``verify_principal(request, store_page=...)`` and
``requireAppPrincipal(roles, { storeScoped: { page } })``).
Keep in step with ``lib/auth/page-catalog.ts``.
"""

from __future__ import annotations


STORE_PAGES = ("store-panorama", "cs-manager", "product-performance", "promotion", "sales-category")
JOB_LABELS = ("店长", "推广", "客服")
# These jobs never see cost or margin, however the request is put together.
NO_COST_JOBS = ("推广", "客服")
