from django.conf import settings
from django.urls import path
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from . import views, erp_target_views


read_patterns = [
    path("erp-targets", require_GET(erp_target_views.targets), name="finance-erp-targets-read"),
    path("analysis", require_GET(views.analysis), name="finance-analysis"),
    path("imports", require_GET(views.imports), name="finance-imports"),
    path("targets", require_GET(views.targets), name="finance-targets"),
    path("targets/monthly", require_GET(views.target_monthly), name="finance-targets-monthly-read"),
    path("consumers/query", require_POST(views.consumer_query), name="finance-consumer-query"),
    path("business-evidence/page", require_POST(views.business_evidence_page), name="finance-business-evidence-page"),
]
write_patterns = [
    path("erp-targets", require_POST(erp_target_views.targets), name="finance-erp-targets-write"),
    path("imports", require_POST(views.imports), name="finance-imports"),
    path("imports/raw-attest", require_POST(views.raw_workbook_attest),
         name="finance-raw-workbook-attest"),
    path("targets/import", require_POST(views.target_import), name="finance-target-import"),
    path("targets/batch", require_POST(views.target_batch), name="finance-target-batch"),
    path("targets", require_http_methods(["POST", "DELETE"])(views.targets), name="finance-targets"),
    path("drive-ingest/poll", require_POST(views.drive_ingest_poll), name="finance-drive-ingest-poll"),
    path("drive-ingest/confirm", require_POST(views.drive_ingest_confirm), name="finance-drive-ingest-confirm"),
]
development_patterns = [
    path("erp-targets", erp_target_views.targets, name="finance-erp-targets-development"),
    path("analysis", views.analysis, name="finance-analysis"),
    path("imports", views.imports, name="finance-imports"),
    path("imports/raw-attest", views.raw_workbook_attest,
         name="finance-raw-workbook-attest"),
    path("targets/import", views.target_import, name="finance-target-import"),
    path("targets/batch", views.target_batch, name="finance-target-batch"),
    path("targets", views.targets, name="finance-targets"),
    path("targets/monthly", views.target_monthly, name="finance-targets-monthly"),
    path("consumers/query", views.consumer_query, name="finance-consumer-query"),
    path("business-evidence/page", views.business_evidence_page, name="finance-business-evidence-page"),
    path("drive-ingest/poll", views.drive_ingest_poll, name="finance-drive-ingest-poll"),
    path("drive-ingest/confirm", views.drive_ingest_confirm, name="finance-drive-ingest-confirm"),
]

urlpatterns = []
if settings.DJANGO_PROCESS_ROLE == "finance_reader":
    urlpatterns.extend(read_patterns)
elif settings.DJANGO_PROCESS_ROLE == "finance_writer":
    urlpatterns.extend(write_patterns)
elif settings.DJANGO_PROCESS_ROLE == "development":
    urlpatterns.extend(development_patterns)
