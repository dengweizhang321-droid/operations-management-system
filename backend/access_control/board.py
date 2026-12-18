"""Admin-only development progress. Request inputs never select a file, ref or command."""
from __future__ import annotations

import os
from pathlib import Path

from django.conf import settings
from django.views.decorators.http import require_http_methods

from .board_source import BoardSource
from .models import DevelopmentAcceptance
from .service import AccessControlError, revision_header
from .views import _admin, _body, _error, _json, _positive, _replay_fenced_write

DELIVERED = {"published", "accepted", "done"}
STATES = DELIVERED | {"draft", "todo", "doing", "blocked", "ready", "merged"}
SIZE = 8


def source():
    if settings.MAC_DEPLOYED:
        # The deployed copy's own .git is stale. Use the same source as mac_publish.
        app = settings.BASE_DIR.parent
        repo = Path(os.environ.get("TERUISI_DEV_BOARD_REPO", str(app.parents[2])))
        if not repo.is_absolute() or repo.resolve() == app.resolve():
            raise ValueError("看板仓库配置错误")
        return BoardSource(repo, settings.MAC_RUNTIME / "MAC-PUBLISHED.json")
    if settings.DJANGO_PROCESS_ROLE == "development":
        return BoardSource(settings.BASE_DIR.parent, None)
    raise AccessControlError("看板需要受管 Mac 环境", status=503)


def overview(snapshot, query):
    if set(query) - {"view", "state", "plan", "page", "q"} or any(len(query.getlist(key)) != 1 for key in query):
        raise AccessControlError("筛选条件无效")
    view = query.get("view", "plans")
    state = query.get("state", "")
    key = query.get("plan", "")
    search = query.get("q", "").strip().casefold()
    page = _positive(query.get("page"), 1, 10000)
    if view not in ("plans", "board", "issues", "releases") or (state and state not in STATES) or len(search) > 120:
        raise AccessControlError("筛选条件无效")
    plans = snapshot.pop("plans")
    published = [c for p in plans for c in p["cards"] if c["state"] == "published"]
    versions = [c["version"] for c in published]
    accepted = {}
    for i in range(0, len(versions), 400):
        accepted.update(DevelopmentAcceptance.objects.filter(version__in=versions[i:i+400])
                        .values_list("version", "accepted_at"))
    for c in published:
        if c["version"] in accepted:
            c.update(state="accepted", acceptedAt=accepted[c["version"]].isoformat())

    counts = {s: 0 for s in STATES}
    rows = []
    for plan in plans:
        cards = plan["cards"]
        for item in cards:
            counts[item["state"]] += 1
        plan["completed"] = sum(c["state"] in DELIVERED for c in cards)
        plan["total"] = len(cards)
        plan["updated"] = max((c.get("updated", "") for c in cards), default="")
        if key:
            if plan["id"] == key:
                rows.append(plan)
            continue
        del plan["body"]
        matches = []
        for c in cards:
            if state and c["state"] != state:
                continue
            if view == "issues" and not (c.get("parent") or c["state"] == "blocked"):
                continue
            if view == "releases" and c["state"] not in DELIVERED | {"merged"}:
                continue
            if search and search not in " ".join((plan["id"], plan["title"], c["title"], c.get("owner", ""),
                                                   c.get("branch", ""), c.get("reason", ""))).casefold():
                continue
            matches.append(c)
        if matches:
            if view == "plans":
                rows.append(plan)
            else:
                for c in matches:
                    rows.append({**plan, "cards": [c], "updated": c.get("updated", "")})
    rows.sort(key=lambda p: (p["updated"], p["id"]), reverse=True)
    size = 1 if key else SIZE if view == "plans" else 24
    start = (page - 1) * size
    selected = rows[start:start + size]
    return {**snapshot, "counts": counts, "planCount": len(plans) - counts["draft"],
            "items": selected, "total": len(rows), "page": page, "size": size,
            "returned": len(selected), "truncated": start + len(selected) < len(rows)}


@require_http_methods(["GET", "POST"])
def development_board(request):
    try:
        write = request.method == "POST"
        role = "access_control_writer" if write else "access_control_reader"
        if settings.DJANGO_PROCESS_ROLE not in ("development", role):
            raise AccessControlError("服务角色不匹配", code="access_denied", status=403)
        principal = _admin(request)
        if not write:
            return _json(overview(source().read(), request.GET), revision=revision_header())
        body = _body(request)
        if request.GET or set(body) != {"plan", "task", "version"} or not all(
            isinstance(v, str) and 0 < len(v) <= 66 for v in body.values()
        ):
            raise AccessControlError("验收参数无效")
        snapshot = source().read()
        card = next((c for p in snapshot["plans"] if p["id"] == body["plan"]
                     for c in p["cards"] if c["id"] == body["task"]), None)
        if not card or card.get("version") != body["version"] or card["state"] != "published":
            raise AccessControlError("上线版本已变化，请刷新后重新核对", code="version_conflict", status=409)

        def confirm(_request_id):
            row, _ = DevelopmentAcceptance.objects.get_or_create(
                version=body["version"],
                defaults={"plan": body["plan"], "task": body["task"], "commit": card["commit"],
                          "release": snapshot["release"]["commit"], "actor_email": principal.email},
            )
            return {"acceptedAt": row.accepted_at.isoformat()}, 200

        return _replay_fenced_write(request, principal, confirm)
    except Exception as error:
        return _error(error, "开发看板暂时不可用，请检查主线引用、工作树和看板文件")
