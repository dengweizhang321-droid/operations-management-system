from django.conf import settings
from django.urls import path

from . import views
from . import arrival_views
from . import guangdong_views as gd
from . import bi_projection
from . import jd_logistics_views
from . import jd_self_operated_views
from . import tmall_warehouse_views
from . import pi_business

read_patterns = [
    path("tmall-warehouse", tmall_warehouse_views.endpoint, name="inventory-tmall-warehouse"),
    path("jd-logistics", jd_logistics_views.endpoint, name="inventory-jd-logistics"),
    path("jd-self-operated", jd_self_operated_views.endpoint, name="inventory-jd-self-operated"),
    path("bi-cockpit", bi_projection.cockpit, name="inventory-bi-cockpit"),
    path("guangdong-monitor", gd.monitor),
    path("guangdong-monitor/watchlist", gd.watchlist),
    path("guangdong-monitor/products", gd.products),
    path("guangdong-monitor/preview", gd.preview),
    path("guangdong-monitor/suppliers", gd.suppliers),
    path("guangdong-monitor/category-rules", gd.category_rules),
    path("guangdong-monitor/export", gd.export),
    path("overview", views.overview, name="inventory-overview"),
    path("age-analysis", views.age_analysis, name="inventory-age-analysis"),
    path("inbound-monitor", views.inbound_monitor, name="inventory-inbound-monitor"),
    path("imports", views.imports, name="inventory-imports"),
    path("replenishment", views.replenishment, name="inventory-replenishment"),
    path("replenishment/summary", views.replenishment_summary_view, name="inventory-replenishment-summary"),
    path("replenishment/arrivals", arrival_views.endpoint, name="inventory-replenishment-arrivals"),
    path("replenishment/approval-settings", views.replenishment_approval_settings, name="inventory-replenishment-approval-settings"),
    path("purchase-sheet", views.purchase_sheet_view, name="inventory-purchase-sheet"),
    path("bulk-holds", views.bulk_holds, name="inventory-bulk-holds"),
    path("settings", views.settings_view, name="inventory-settings"),
    path("warehouse-mappings", views.warehouse_mappings, name="inventory-warehouse-mappings"),
    path("consumers/query", views.consumer_query, name="inventory-consumer-query"),
]
write_patterns = [
    path("pi-business", pi_business.endpoint, name="inventory-pi-business"),
    path("tmall-warehouse", tmall_warehouse_views.endpoint, name="inventory-tmall-warehouse-write"),
    path("jd-logistics", jd_logistics_views.endpoint, name="inventory-jd-logistics-write"),
    path("jd-self-operated", jd_self_operated_views.endpoint, name="inventory-jd-self-operated-write"),
    path("imports/recovery", views.import_recovery, name="inventory-import-recovery"),
    path("guangdong-monitor/import", gd.imports),
    path("guangdong-monitor/items", gd.items),
    path("guangdong-monitor/suppliers", gd.suppliers),
    path("guangdong-monitor/category-rules", gd.category_rules),
    path("imports", views.imports, name="inventory-imports"),
    path("uploads", views.uploads, name="inventory-uploads"),
    path("uploads/chunk", views.upload_chunk, name="inventory-upload-chunk"),
    path("replenishment", views.replenishment, name="inventory-replenishment"),
    path("replenishment/summary", views.replenishment_summary_view, name="inventory-replenishment-summary-write"),
    path("replenishment/arrivals", arrival_views.endpoint, name="inventory-replenishment-arrivals-write"),
    path("replenishment/dispatch-confirm", views.replenishment_dispatch_confirm, name="inventory-replenishment-dispatch-confirm"),
    path("replenishment/write-receipt", views.replenishment_write_receipt, name="inventory-replenishment-write-receipt"),
    path("replenishment/import", views.replenishment_import, name="inventory-replenishment-import"),
    path("replenishment/dingtalk", views.replenishment_dingtalk, name="inventory-replenishment-dingtalk"),
    path("replenishment/dingtalk/group", views.replenishment_dingtalk_group, name="inventory-replenishment-dingtalk-group"),
    path("replenishment/submissions", views.replenishment_submissions, name="inventory-replenishment-submissions"),
    path("replenishment/approval-settings", views.replenishment_approval_settings, name="inventory-replenishment-approval-settings-write"),
    path("bulk-holds", views.bulk_holds, name="inventory-bulk-holds-write"),
    path("bulk-holds/age-lock", views.bulk_hold_age_lock, name="inventory-bulk-hold-age-lock"),
    path("settings", views.settings_view, name="inventory-settings"),
    path("warehouse-mappings", views.warehouse_mappings, name="inventory-warehouse-mappings"),
]

urlpatterns: list[object] = []
if settings.DJANGO_PROCESS_ROLE == "inventory_reader":
    urlpatterns.extend(read_patterns)
elif settings.DJANGO_PROCESS_ROLE == "inventory_writer":
    urlpatterns.extend(write_patterns)
elif settings.DJANGO_PROCESS_ROLE == "development":
    urlpatterns.extend(read_patterns + write_patterns)
