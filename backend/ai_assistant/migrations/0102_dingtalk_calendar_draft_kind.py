from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ai_assistant", "0101_ai_space_reference_payloads"),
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
                        "dingtalk_todo_draft",
                        "dingtalk_doc_draft",
                        "dingtalk_reminder_draft",
                        "jd_promotion_adjustment_draft",
                        "replenishment_draft",
                    )
                ),
                name="ai_act_draft_kind_ck",
            ),
        ),
    ]
