"""定时任务扩展支持 AI 对话投递渠道（``delivery_channel`` / ``conversation_id``）与
``dingtalk_mention_archive``（钉钉 ``@我`` 事项自动归档至运营事务）执行模式。

- ``AiDingTalkSchedule`` 新增 ``delivery_channel``（默认值 ``"dingtalk"``，零锁表向后兼容）；
- ``AiDingTalkScheduleRun`` 新增 ``conversation_id``（默认值 ``""``，记录原生网页 AI 对话 ID）；
- 扩展 ``ai_schedule_execution_mode`` CHECK 约束：允许 ``dingtalk_mention_archive``，同时强制
  ``execution_mode NOT IN ('daily_work_trace', 'dingtalk_mention_archive') OR (target_type = 'person' AND target_id = sender_id)``；
- 新增 ``ai_schedule_delivery_channel`` CHECK 约束：
  ``delivery_channel IN ('dingtalk', 'ai_chat', 'both') AND (content_type = 'text' OR delivery_channel = 'dingtalk')``；
- **回退前置说明**：因 ``teruisi_ai_writer`` 无 ``DELETE`` 权限且 ``AiDingTalkScheduleRun.schedule``
  为 ``PROTECT`` 外键，执行 ``manage.py migrate ai_assistant 0109`` 回退前，必须先将所有
  ``execution_mode='dingtalk_mention_archive'`` 的任务改为 ``open_analysis`` 并停用，
  否则旧版 ``0109`` 约束无法安全加回。
"""
from django.db import migrations, models

_DETERMINISTIC = (
    "'ops_daily_gap_reconcile','ops_jackyun_link_check','market_benchmark_sentinel',"
    "'daily_sales_report','netshop_weekly_report','cs_weekly_insights',"
    "'finance_drive_poll','inventory_replenishment_summary','jzt_daily_patrol',"
    "'shop_followup'"
)
_PREVIOUS = (
    "'open_analysis','guangdong_monitor',"
    + _DETERMINISTIC
    + ",'daily_work_trace'"
)
_CURRENT = _PREVIOUS + ",'dingtalk_mention_archive'"


def build_execution_mode_constraint_sql(modes: str, *, include_mention_archive_dm: bool) -> str:
    if include_mention_archive_dm:
        dm_gate = (
            "\n                       AND (execution_mode NOT IN ('daily_work_trace', 'dingtalk_mention_archive') "
            "OR (target_type = 'person' AND target_id = sender_id))"
        )
    else:
        dm_gate = (
            "\n                       AND (execution_mode <> 'daily_work_trace' "
            "OR (target_type = 'person' AND target_id = sender_id))"
        )
    return (
        "ALTER TABLE ai_dingtalk_schedules ADD CONSTRAINT ai_schedule_execution_mode\n"
        f"                CHECK (execution_mode IN ({modes}) AND\n"
        "                       (execution_mode='open_analysis' OR content_type='text') AND\n"
        f"                       octet_length(model_id)<=200 AND (content_type='text' OR model_id=''){dm_gate})"
    )


def build_delivery_channel_constraint_sql() -> str:
    return (
        "ALTER TABLE ai_dingtalk_schedules ADD CONSTRAINT ai_schedule_delivery_channel\n"
        "                CHECK (delivery_channel IN ('dingtalk', 'ai_chat', 'both') AND\n"
        "                       (content_type = 'text' OR delivery_channel = 'dingtalk') AND\n"
        f"                       (execution_mode NOT IN ({_DETERMINISTIC}) OR delivery_channel = 'dingtalk'))"
    )


def _install(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("ALTER TABLE ai_dingtalk_schedules DROP CONSTRAINT IF EXISTS ai_schedule_execution_mode")
        cursor.execute(build_execution_mode_constraint_sql(_CURRENT, include_mention_archive_dm=True))
        cursor.execute("ALTER TABLE ai_dingtalk_schedules DROP CONSTRAINT IF EXISTS ai_schedule_delivery_channel")
        cursor.execute(build_delivery_channel_constraint_sql())


def _revert(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("ALTER TABLE ai_dingtalk_schedules DROP CONSTRAINT IF EXISTS ai_schedule_delivery_channel")
        cursor.execute("ALTER TABLE ai_dingtalk_schedules DROP CONSTRAINT IF EXISTS ai_schedule_execution_mode")
        cursor.execute(build_execution_mode_constraint_sql(_PREVIOUS, include_mention_archive_dm=False))


class Migration(migrations.Migration):

    dependencies = [
        ("ai_assistant", "0109_daily_work_trace_schedule_mode"),
    ]

    operations = [
        migrations.AddField(
            model_name="aidingtalkschedule",
            name="delivery_channel",
            field=models.CharField(default="dingtalk", max_length=16),
        ),
        migrations.AddField(
            model_name="aidingtalkschedulerun",
            name="conversation_id",
            field=models.CharField(default="", max_length=64),
        ),
        migrations.RunPython(_install, _revert),
    ]
