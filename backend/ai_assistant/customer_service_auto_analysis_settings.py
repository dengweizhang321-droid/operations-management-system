"""Admin on/off switch for the customer-service scheduled auto-analysis.

No row means both lanes are OFF (same as an explicit False); a dedicated
singleton because the production AI writer only has SELECT on ai_system_settings.
"""
from django.utils import timezone
from . import models as m
from .policy import AiError, current_principal, fields, mutation


def _snapshot():
    row = m.AiCustomerServiceAutoAnalysisSettings.objects.filter(pk=1).first()
    if not row:
        return {"autoAnalysisEnabled": False, "backlogEnabled": False, "version": 0,
            "updatedBy": "", "updatedAt": None}
    return {"autoAnalysisEnabled": row.auto_analysis_enabled, "backlogEnabled": row.backlog_enabled,
        "version": row.version, "updatedBy": row.updated_by, "updatedAt": row.updated_at.isoformat()}


def read(principal):
    current_principal(principal, admin=True)
    return {"config": _snapshot()}


def switch_for_background():
    """Internal gate for the signed Worker scheduler and a background analysis-reply.

    Never admin-gated: the scheduler's resolved owner principal may be an
    unscoped operator or admin (see auto-analysis-scheduled.ts), and the
    fixed internal scheduler identity used by the switch-read tick is a
    plain operator (like ai-scheduler@teruisi.internal elsewhere); both must
    be able to observe the switch.
    """
    snapshot = _snapshot()
    return snapshot["autoAnalysisEnabled"], snapshot["backlogEnabled"]


def enabled_for_background():
    return switch_for_background()[0]


def save(body, principal):
    current_principal(principal, admin=True)
    fields(body, {"autoAnalysisEnabled", "backlogEnabled", "expectedVersion"},
           {"autoAnalysisEnabled", "backlogEnabled", "expectedVersion"})
    if type(body["autoAnalysisEnabled"]) is not bool or type(body["backlogEnabled"]) is not bool or type(body["expectedVersion"]) is not int:
        raise AiError("开关或版本无效")
    with mutation(principal):
        row = m.AiCustomerServiceAutoAnalysisSettings.objects.select_for_update().filter(pk=1).first()
        if not row:
            if body["expectedVersion"] != 0:
                raise AiError("配置已被修改，请重新加载后保存", "version_conflict", 409)
            # The model's version default (1) is this row's first saved version; no pre-increment.
            row = m.AiCustomerServiceAutoAnalysisSettings(id=1, version=0)
        elif row.version != body["expectedVersion"]:
            raise AiError("配置已被修改，请重新加载后保存", "version_conflict", 409)
        row.auto_analysis_enabled, row.backlog_enabled = body["autoAnalysisEnabled"], body["backlogEnabled"]
        row.version += 1
        row.updated_by, row.updated_at = principal.email, timezone.now()
        row.save()
    return {"config": _snapshot()}
