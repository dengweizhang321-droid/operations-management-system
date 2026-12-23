from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ai_assistant", "0103_dingtalk_full_integration"),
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
                    )
                ),
                name="ai_act_draft_kind_ck",
            ),
        ),
    ]
