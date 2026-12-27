from django.conf import settings
from django.urls import path
from django.views.decorators.http import require_GET

from . import (
    automation_run_views, autoimport_views, import_chain_views, operations_views, views,
    bi_status, jzt_advice_views, pi_business, pi_business_n8n, shop_followup_views,
)


read_patterns = [
    path("bi-status", bi_status.status, name="workflow-bi-status"),
    path("import-chain-status", import_chain_views.today_status, name="workflow-import-chain-status"),
    path("import-chain-success", import_chain_views.success_rates, name="workflow-import-chain-success"),
    path("autoimport/trial-state", autoimport_views.trial_state, name="workflow-autoimport-trial-state"),
    path("automation-runs", automation_run_views.logical_runs, name="workflow-automation-runs"),
    path(
        "automation-runs/<uuid:logical_run_id>/attempts",
        automation_run_views.logical_run_attempts,
        name="workflow-automation-run-attempts",
    ),
    path(
        "automation-runs/<uuid:logical_run_id>/module-results",
        automation_run_views.logical_run_module_results,
        name="workflow-automation-run-module-results",
    ),
    path(
        "automation-exceptions",
        automation_run_views.automation_exception_summary,
        name="workflow-automation-exceptions",
    ),
    path("launch-projects", views.launch_projects, name="workflow-launch-projects"),
    path("launch-projects/<uuid:project_id>", views.launch_project, name="workflow-launch-project"),
    path("new-product-lines", views.new_product_lines, name="workflow-new-product-lines"),
    path("new-product-lines/learn", require_GET(views.new_product_line_learning), name="workflow-new-product-line-preview"),
    path("new-product-lines/<uuid:line_id>/image", views.new_product_line_image, name="workflow-new-product-line-image"),
    path("new-product-weekly-followup", views.new_product_weekly_followup, name="workflow-new-product-weekly-followup"),
    path("new-product-weekly-report-config", views.new_product_weekly_report_config, name="workflow-new-product-weekly-report-config"),
    path("consumers/query", views.consumer_query, name="workflow-consumer-query"),
    path("tasks", operations_views.tasks, name="workflow-tasks"),
    path("tasks/<str:task_id>/collaboration", operations_views.task_collaboration, name="workflow-task-collaboration"),
    path("tasks/<str:task_id>/comments", operations_views.task_comments, name="workflow-task-comments"),
    path("tasks/<str:task_id>/activity", operations_views.task_activity, name="workflow-task-activity"),
    path("tasks/<str:task_id>/reminders", operations_views.task_reminders, name="workflow-task-reminders"),
    path("tasks/<str:task_id>/links", operations_views.task_links, name="workflow-task-links"),
    path("tasks/<str:task_id>/attachments", operations_views.task_attachments, name="workflow-task-attachments"),
    path("tasks/<str:task_id>/attachments/<str:attachment_id>", operations_views.task_attachment, name="workflow-task-attachment"),
    path("templates", operations_views.templates, name="workflow-templates"),
    path("operations-records", operations_views.operation_records, name="workflow-operation-records"),
    path("operations-records/<str:record_id>", operations_views.operation_record, name="workflow-operation-record"),
    path("operations-records/<str:record_id>/activity", operations_views.operation_record_activity, name="workflow-operation-record-activity"),
    path("shop-followup", shop_followup_views.overview, name="workflow-shop-followup"),
    path("jzt-advice", jzt_advice_views.advice, name="workflow-jzt-advice"),
    path("jzt-advice/access", jzt_advice_views.access, name="workflow-jzt-advice-access"),
]
write_patterns = [
    path("autoimport/claim", autoimport_views.claim, name="workflow-autoimport-claim"),
    path("autoimport/heartbeat", autoimport_views.heartbeat, name="workflow-autoimport-heartbeat"),
    path("autoimport/report", autoimport_views.report, name="workflow-autoimport-report"),
    path("autoimport/requeue", autoimport_views.requeue, name="workflow-autoimport-requeue"),
    path("autoimport/pause-trial-today", autoimport_views.pause_trial_today, name="workflow-autoimport-pause-trial-today"),
    path("autoimport/resume-trial-today", autoimport_views.resume_trial_today, name="workflow-autoimport-resume-trial-today"),
    path("ops-checks/gap", autoimport_views.ops_checks_gap, name="workflow-ops-checks-gap"),
    path("ops-checks/jackyun-links", autoimport_views.ops_checks_jackyun_links, name="workflow-ops-checks-jackyun-links"),
    path("reports/daily-sales", autoimport_views.reports_daily_sales, name="workflow-reports-daily-sales"),
    path("pi-business-n8n", pi_business_n8n.endpoint, name="workflow-pi-business-n8n"),
    path("pi-business", pi_business.endpoint, name="workflow-pi-business"),
    path("new-product-lines/learn/operations/<str:operation_id>", views.new_product_learning_operation, name="workflow-new-product-learning-operation"),
    path("launch-projects", views.launch_projects, name="workflow-launch-projects"),
    path("launch-projects/<uuid:project_id>", views.launch_project, name="workflow-launch-project"),
    path("new-product-lines", views.new_product_lines, name="workflow-new-product-lines"),
    path("new-product-lines/<uuid:line_id>", views.new_product_line, name="workflow-new-product-line"),
    path("new-product-lines/learn", views.new_product_line_learning, name="workflow-new-product-line-learning"),
    path("new-product-weekly-report-config", views.new_product_weekly_report_config, name="workflow-new-product-weekly-report-config"),
    path(
        "launch-projects/<uuid:project_id>/stages/<str:stage_key>",
        views.launch_project_stage,
        name="workflow-launch-project-stage",
    ),
    path("tasks", operations_views.tasks, name="workflow-tasks-write"),
    path("tasks/<str:task_id>/comments", operations_views.task_comments, name="workflow-task-comments-write"),
    path("tasks/<str:task_id>/reminders", operations_views.task_reminders, name="workflow-task-reminders-write"),
    path("tasks/<str:task_id>/links", operations_views.task_links, name="workflow-task-links-write"),
    path("tasks/<str:task_id>/attachments", operations_views.task_attachments, name="workflow-task-attachments-write"),
    path("tasks/<str:task_id>/attachments/<str:attachment_id>", operations_views.task_attachment, name="workflow-task-attachment-write"),
    path("attachment-cleanup", operations_views.attachment_cleanup, name="workflow-attachment-cleanup"),
    path("templates", operations_views.templates, name="workflow-templates-write"),
    path("operations-records", operations_views.operation_records, name="workflow-operation-records-write"),
    path("operations-records/<str:record_id>", operations_views.operation_record, name="workflow-operation-record-write"),
    path("inventory-work-items", operations_views.inventory_work_item, name="workflow-inventory-work-items"),
    path("shop-followup/check", shop_followup_views.check, name="workflow-shop-followup-check"),
    path("shop-followup/settle", shop_followup_views.settle, name="workflow-shop-followup-settle"),
    path("shop-followup/issues/<uuid:issue_id>/ignore", shop_followup_views.ignore, name="workflow-shop-followup-ignore"),
    path("shop-followup/issues/<uuid:issue_id>/resume", shop_followup_views.resume, name="workflow-shop-followup-resume"),
    path("shop-followup/issues/<uuid:issue_id>/feedback", shop_followup_views.feedback, name="workflow-shop-followup-feedback"),
]

urlpatterns: list[object] = []
if settings.DJANGO_PROCESS_ROLE == "workflow_reader":
    urlpatterns.extend(read_patterns)
elif settings.DJANGO_PROCESS_ROLE == "workflow_writer":
    urlpatterns.extend(write_patterns)
elif settings.DJANGO_PROCESS_ROLE == "development":
    urlpatterns.extend([pattern for pattern in read_patterns if pattern.name != "workflow-new-product-line-preview"] + write_patterns)
