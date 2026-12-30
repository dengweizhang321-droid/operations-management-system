from django.conf import settings
from django.urls import path
from django.views.decorators.http import require_GET, require_POST

from . import views
from .analysis_continuation import continuation
from . import bi_flow
from . import jzt_advice_facts
from . import shop_followup_facts


read_patterns = [
    path("imports", require_GET(views.imports), name="netshop-imports"),
    path("bi-flow", bi_flow.view, name="netshop-bi-flow"),
    path("analysis-records", views.analysis_records, name="netshop-analysis-records"),
    path("analysis-records/continuation", continuation, name="netshop-analysis-continuation"),
    path("analysis-options", views.analysis_options, name="netshop-analysis-options"),
    path("store-overview", views.store_overview, name="netshop-store-overview"),
    path("insights-context", views.insights_context, name="netshop-insights-context"),
    path("promotion-insights", views.promotion_insights, name="netshop-promotion-insights"),
    path("promotion-insights/detail", views.promotion_insights_detail, name="netshop-promotion-insights-detail"),
    path("product-insights", views.product_insights, name="netshop-product-insights"),
    path("product-insights/detail", views.product_insights_detail, name="netshop-product-insights-detail"),
    path("jd-sku-erp-lookup", views.jd_sku_erp_lookup, name="netshop-jd-sku-erp-lookup"),
    path("sku-attributes", views.sku_attributes, name="netshop-sku-attributes"),
    path("comparison-insights", views.comparison_insights, name="netshop-comparison-insights"),
    path("store-panorama", views.store_panorama, name="netshop-store-panorama"),
    path("cs-manager", views.cs_manager, name="netshop-cs-manager"),
    path("hot-keywords", views.hot_keywords, name="netshop-hot-keywords"),
    path("keyword-ranks", views.sku_keyword_ranks, name="netshop-keyword-ranks"),
    path("b2b-summary", views.b2b_summary, name="netshop-b2b-summary"),
    path("freshness", views.netshop_freshness, name="netshop-freshness"),
    path("overview", views.overview, name="netshop-overview"),
    path("products", views.products, name="netshop-products"),
    path("product-performance", views.product_performance, name="netshop-product-performance"),
    path("promotion-performance", views.promotion_performance, name="netshop-promotion-performance"),
    path("promotion-performance/overview", views.promotion_overview, name="netshop-promotion-overview"),
    path("promotion-diagnostic", views.promotion_diagnostic, name="netshop-promotion-diagnostic"),
    path("promotion-performance/items", views.promotion_items, name="netshop-promotion-items"),
    path("product-images/verify-jd-reference", views.verify_jd_product_image_reference, name="netshop-verify-jd-product-image"),
    path("product-images/<str:content_hash>/metadata", views.product_image, name="netshop-product-image"),
    path("consumers/query", require_POST(views.consumers), name="netshop-consumers"),
    path("exclusions", views.exclusions, name="netshop-exclusions"),
    path("jzt/status", views.jzt_status, name="netshop-jzt-status"),
    path("shop-followup-facts", shop_followup_facts.view, name="netshop-shop-followup-facts"),
    path("jzt-advice-facts", jzt_advice_facts.view, name="netshop-jzt-advice-facts"),
]
write_patterns = [
    path("imports", require_POST(views.imports), name="netshop-imports"),
    path("asset-uploads", views.asset_uploads, name="netshop-asset-uploads"),
    path("exclusions/propose", views.exclusions_propose, name="netshop-exclusions-propose"),
    path("exclusions/scan", views.exclusions_scan, name="netshop-exclusions-scan"),
    path("exclusions/confirm", views.exclusions_confirm, name="netshop-exclusions-confirm"),
    path("jzt/config", views.jzt_config, name="netshop-jzt-config"),
    path("jzt/confirm", views.jzt_confirm, name="netshop-jzt-confirm"),
    path("jzt/patrol", views.jzt_patrol, name="netshop-jzt-patrol"),
    path("weekly-report/archive", views.weekly_report_archive, name="netshop-weekly-report-archive"),
]

urlpatterns = []
if settings.DJANGO_PROCESS_ROLE == "netshop_reader":
    urlpatterns.extend(read_patterns)
elif settings.DJANGO_PROCESS_ROLE == "netshop_writer":
    urlpatterns.extend(write_patterns)
elif settings.DJANGO_PROCESS_ROLE == "development":
    urlpatterns.append(path("imports", views.imports, name="netshop-imports"))
    urlpatterns.extend(read_patterns[1:])
    urlpatterns.extend(write_patterns[1:])
