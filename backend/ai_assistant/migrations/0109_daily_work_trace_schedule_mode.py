"""定时任务执行模式约束增加 ``daily_work_trace``（每日工作痕迹采集与日志草稿）并追加单聊隐私硬约束。

- 扩展 ``ai_schedule_execution_mode`` CHECK 约束：允许 ``daily_work_trace``，同时在数据库层强制要求
  ``execution_mode <> 'daily_work_trace' OR (target_type = 'person' AND target_id = sender_id)``，
  彻底阻断个人工作痕迹任务配置或投递至群聊/他人账号。
- **回退前置说明**：因 ``teruisi_ai_writer`` 无 ``DELETE`` 权限且 ``AiDingTalkScheduleRun.schedule``
  为 ``PROTECT`` 外键，无法直接删除已有执行记录的任务；执行 ``manage.py migrate ai_assistant 0108``
  回退前，必须先将所有 ``execution_mode='daily_work_trace'`` 的任务改回 ``open_analysis`` 并停用，
  否则旧版 ``0107`` 约束无法加回。
"""
from django.db import migrations

_PREVIOUS = (
    "'open_analysis','guangdong_monitor',"
    "'ops_daily_gap_reconcile','ops_jackyun_link_check','market_benchmark_sentinel',"
    "'daily_sales_report','netshop_weekly_report','cs_weekly_insights',"
    "'finance_drive_poll','inventory_replenishment_summary','jzt_daily_patrol',"
    "'shop_followup'"
)
_CURRENT = _PREVIOUS + ",'daily_work_trace'"


def build_constraint_sql(modes: str, *, enforce_daily_work_trace_dm: bool) -> str:
    dm_gate = (
        "\n                       AND (execution_mode <> 'daily_work_trace' "
        "OR (target_type = 'person' AND target_id = sender_id))"
        if enforce_daily_work_trace_dm
        else ""
    )
    return (
        "ALTER TABLE ai_dingtalk_schedules ADD CONSTRAINT ai_schedule_execution_mode\n"
        f"                CHECK (execution_mode IN ({modes}) AND\n"
        "                       (execution_mode='open_analysis' OR content_type='text') AND\n"
        f"                       octet_length(model_id)<=200 AND (content_type='text' OR model_id=''){dm_gate})"
    )


def _replace(schema_editor, modes: str, *, enforce_daily_work_trace_dm: bool) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("ALTER TABLE ai_dingtalk_schedules DROP CONSTRAINT IF EXISTS ai_schedule_execution_mode")
        cursor.execute(build_constraint_sql(modes, enforce_daily_work_trace_dm=enforce_daily_work_trace_dm))


def _install(apps, schema_editor) -> None:
    _replace(schema_editor, _CURRENT, enforce_daily_work_trace_dm=True)


def _revert(apps, schema_editor) -> None:
    _replace(schema_editor, _PREVIOUS, enforce_daily_work_trace_dm=False)


class Migration(migrations.Migration):

    dependencies = [
        ("ai_assistant", "0108_b2_chat_attachments_and_ephemeral"),
    ]

    operations = [
        migrations.RunPython(_install, _revert),
    ]
