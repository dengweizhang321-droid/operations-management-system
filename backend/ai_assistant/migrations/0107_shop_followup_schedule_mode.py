"""定时任务执行模式约束增加 ``shop_followup``（单店异常跟进）。

只改约束，不建任务。回退 ``manage.py migrate ai_assistant 0106`` 前须先在页面删除或停用并
改掉使用该模式的任务，否则旧约束无法加回。
"""
from django.db import migrations

_PREVIOUS = (
    "'open_analysis','guangdong_monitor',"
    "'ops_daily_gap_reconcile','ops_jackyun_link_check','market_benchmark_sentinel',"
    "'daily_sales_report','netshop_weekly_report','cs_weekly_insights',"
    "'finance_drive_poll','inventory_replenishment_summary','jzt_daily_patrol'"
)
_CURRENT = _PREVIOUS + ",'shop_followup'"


def _replace(schema_editor, modes: str) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("ALTER TABLE ai_dingtalk_schedules DROP CONSTRAINT IF EXISTS ai_schedule_execution_mode")
        cursor.execute(
            f"""ALTER TABLE ai_dingtalk_schedules ADD CONSTRAINT ai_schedule_execution_mode
                CHECK (execution_mode IN ({modes}) AND
                       (execution_mode='open_analysis' OR content_type='text') AND
                       octet_length(model_id)<=200 AND (content_type='text' OR model_id=''))"""
        )


def _install(apps, schema_editor) -> None:
    _replace(schema_editor, _CURRENT)


def _revert(apps, schema_editor) -> None:
    _replace(schema_editor, _PREVIOUS)


class Migration(migrations.Migration):

    dependencies = [
        ("ai_assistant", "0106_browser_action_draft_kind"),
    ]

    operations = [
        migrations.RunPython(_install, _revert),
    ]
