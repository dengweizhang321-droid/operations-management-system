from django.conf import settings
from django.urls import path

from . import views


read_patterns = [
    path("imports", views.imports, name="erp-imports"),
    path("consumers/query", views.consumer_query, name="erp-consumer-query"),
    path("cost-history", views.cost_history_lookup, name="erp-cost-history"),
    path("cost-history/lookup", views.cost_history_lookup, name="erp-cost-history-lookup"),
]
write_patterns = [
    path("imports/recovery", views.import_recovery, name="erp-import-recovery"),
    path("imports", views.imports, name="erp-imports"),
    path("uploads", views.uploads, name="erp-uploads"),
    path("uploads/chunk", views.upload_chunk, name="erp-upload-chunk"),
    path("cost-history", views.cost_history_upsert, name="erp-cost-history-upsert"),
]

urlpatterns: list[object] = []
if settings.DJANGO_PROCESS_ROLE == "erp_reference_reader":
    urlpatterns.extend(read_patterns)
elif settings.DJANGO_PROCESS_ROLE == "erp_reference_writer":
    urlpatterns.extend(write_patterns)
elif settings.DJANGO_PROCESS_ROLE == "development":
    urlpatterns.extend(
        [p for p in read_patterns if p.name != "erp-cost-history"]
        + [p for p in write_patterns if p.name != "erp-cost-history-upsert"]
        + [path("cost-history", views.cost_history, name="erp-cost-history")]
    )
