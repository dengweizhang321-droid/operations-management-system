from django.db import migrations, models


_EXECUTION_MODES_SQL = (
    "'open_analysis','guangdong_monitor',"
    "'ops_daily_gap_reconcile','ops_jackyun_link_check','market_benchmark_sentinel',"
    "'daily_sales_report','netshop_weekly_report','cs_weekly_insights',"
    "'finance_drive_poll','inventory_replenishment_summary','jzt_daily_patrol'"
)


def _install_execution_modes(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("ALTER TABLE ai_dingtalk_schedules DROP CONSTRAINT IF EXISTS ai_schedule_execution_mode")
        cursor.execute(
            f"""ALTER TABLE ai_dingtalk_schedules ADD CONSTRAINT ai_schedule_execution_mode
                CHECK (execution_mode IN ({_EXECUTION_MODES_SQL}) AND
                       (execution_mode='open_analysis' OR content_type='text') AND
                       octet_length(model_id)<=200 AND (content_type='text' OR model_id=''))"""
        )


def _revert_execution_modes(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("ALTER TABLE ai_dingtalk_schedules DROP CONSTRAINT IF EXISTS ai_schedule_execution_mode")
        cursor.execute(
            """ALTER TABLE ai_dingtalk_schedules ADD CONSTRAINT ai_schedule_execution_mode
                CHECK (execution_mode IN ('open_analysis','guangdong_monitor') AND
                       (execution_mode='open_analysis' OR content_type='text') AND
                       octet_length(model_id)<=200 AND (content_type='text' OR model_id=''))"""
        )


class Migration(migrations.Migration):

    dependencies = [
        ("ai_assistant", "0104_full_auto_action_draft_kinds"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="aiconfirmedactiondraft",
            name="ai_act_draft_kind_ck",
        ),
        migrations.AddConstraint(
            model_name="aiconfirmedactiondraft",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    action_kind__in=(
                        "dingtalk_calendar_draft",
                        "dingtalk_calendar_reschedule_draft",
                        "dingtalk_calendar_cancel_draft",
                        "dingtalk_todo_draft",
                        "dingtalk_todo_complete_draft",
                        "dingtalk_doc_draft",
                        "dingtalk_sheet_draft",
                        "dingtalk_aitable_upsert_draft",
                        "dingtalk_drive_archive_draft",
                        "dingtalk_reminder_draft",
                        "dingtalk_oa_approve_draft",
                        "dingtalk_oa_reject_draft",
                        "dingtalk_mail_draft",
                        "dingtalk_bot_notify_draft",
                        "system_autoimport_trigger_draft",
                        "system_space_image_draft",
                        "system_knowledge_ingest_draft",
                        "system_config_update_draft",
                        "inventory_plan_action",
                        "workflow_operation_action",
                        "auxiliary_config_action",
                        "jd_promotion_adjustment_draft",
                        "replenishment_draft",
                        "finance_workbook_import_draft",
                        "replenishment_dispatch_draft",
                        "netshop_exclusion_draft",
                        "jzt_negative_keyword_draft",
                    )
                ),
                name="ai_act_draft_kind_ck",
            ),
        ),
        migrations.RunPython(_install_execution_modes, _revert_execution_modes),
    ]
