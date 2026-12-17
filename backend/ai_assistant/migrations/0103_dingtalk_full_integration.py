from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ai_assistant", "0102_dingtalk_calendar_draft_kind"),
    ]

    operations = [
        migrations.AddField(
            model_name="aiconfirmedactiondraft",
            name="confirm_code",
            field=models.TextField(db_index=True, default=""),
        ),
        migrations.AddField(
            model_name="aiconfirmedactiondraft",
            name="source_channel",
            field=models.TextField(default="web"),
        ),
        migrations.AddField(
            model_name="aiconfirmedactiondraft",
            name="expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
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
                        "jd_promotion_adjustment_draft",
                        "replenishment_draft",
                    )
                ),
                name="ai_act_draft_kind_ck",
            ),
        ),
        migrations.AddField(
            model_name="aidingtalksettings",
            name="allow_all_colleagues",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="aidingtalkreceipt",
            name="attachments_json",
            field=models.TextField(default="[]"),
        ),
        migrations.AddField(
            model_name="aidingtalkreceipt",
            name="deliveries_json",
            field=models.TextField(default="[]"),
        ),
    ]
