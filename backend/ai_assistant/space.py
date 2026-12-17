from __future__ import annotations
import base64
import hashlib
import json
import os
import re
import struct
import subprocess
import tempfile
import zlib
from datetime import timedelta
from django.db.models import JSONField, Q, Sum
from django.db.models.functions import Cast
from django.utils import timezone
from sales.auth import Principal
from . import models as m, transport
from .chat import _day, audit
from .configuration import endpoint
from .policy import (
    AiError,
    authorize_owner,
    boolean,
    canonical,
    cas,
    choice,
    current_principal,
    digest,
    fields,
    identifier,
    integer,
    mutation,
    owned,
    page,
    record,
    text,
    uid,
)
from .secrets import decrypt
from .workflows import background

SCENES = [
    {
        "id": "product_main",
        "label": "商品主图",
        "description": "纯净商品主体与电商摄影构图",
        "defaultSize": "1024x1024",
        "draftOnly": False,
    },
    {
        "id": "sku_spec",
        "label": "SKU 规格图",
        "description": "清晰展示单品容量、颜色、配置差异与白底/微场景规格视角",
        "defaultSize": "1024x1024",
        "draftOnly": False,
    },
    {
        "id": "product_detail",
        "label": "卖点详情",
        "description": "突出可核验卖点与产品细节",
        "defaultSize": "1024x1536",
        "draftOnly": False,
    },
    {
        "id": "promotion",
        "label": "活动视觉",
        "description": "保留商品主体与活动文案安全留白",
        "defaultSize": "1536x1024",
        "draftOnly": False,
    },
    {
        "id": "buyer_show_draft",
        "label": "买家秀草稿（内部参考）",
        "description": "仅用于内部陈列与使用氛围参考草稿，禁止直接对外发布为真实评价或真人代言",
        "defaultSize": "1024x1024",
        "draftOnly": True,
    },
]
BUYER_SHOW_SAFETY = "【内部场景草稿 · 禁止直接对外发布为真实评价或真人代言】仅展示商品实景摆放与使用氛围，不得出现真实人物肖像、伪造评价文字、价格、折扣、销量、认证或平台标识；所有输出仅供内部参考。"
SIZES = ["1024x1024", "1024x1536", "1536x1024"]
IMAGE_ADMISSION_KIND = "image-admission-v1"
IMAGE_PROBE_AUDIT = "image_model_probe"
LIMITS = {
    "minimumImages": 1,
    "maximumImages": 4,
    "maximumActiveJobsPerOwner": 5,
    "maximumActiveJobsGlobal": 20,
    "maximumDailyImagesPerOwner": 40,
    "maximumJobsPageSize": 50,
    "maximumAssetsPageSize": 60,
    "maximumPromptCharacters": 4000,
    "maximumImageBytes": 6 * 1024 * 1024,
    "maximumReferenceImages": 4,
    "maximumReferenceImageBytes": 1536 * 1024,
    "maximumReferenceTotalBytes": 5632 * 1024,
    "maximumProviderResponseBytes": 12 * 1024 * 1024,
    "maximumImagePixels": 2048 * 2048,
    "maximumDailyDispatchesGlobal": 200,
    "maximumDailyDispatchesPerProfile": 100,
    "leaseSeconds": 360,
}
SAFETY = "仅生成商品视觉草稿。不得补充未提供的参数、价格、折扣、销量、认证或功效，不生成真人背书或平台标识；所有输出均为 AI 草稿，发布前必须人工复核。"


def image_admissions(profile):
    try:
        value = json.loads(profile.last_success_result or "")
    except (TypeError, ValueError):
        return []
    if (not isinstance(value, dict) or value.get("kind") != IMAGE_ADMISSION_KIND
            or value.get("version") != profile.version or not isinstance(value.get("items"), list)):
        return []
    return [
        item for item in value["items"][:len(SCENES) * len(SIZES)]
        if (isinstance(item, dict) and set(item) == {"scene", "size", "testedAt"}
            and item["scene"] in [scene["id"] for scene in SCENES] and item["size"] in SIZES
            and isinstance(item["testedAt"], str) and len(item["testedAt"]) <= 40)
    ]


def require_image_admission(profile, scene, size):
    if not any(item["scene"] == scene and item["size"] == size for item in image_admissions(profile)):
        raise AiError("当前图片模型版本尚未通过该场景和尺寸的生成测试", "image_capability_unverified", 409)


def image_dispatch_budget(owner, profile_id):
    day = _day()
    jobs = m.AiSpaceDispatchReceipts.objects.filter(dispatched_at__gte=day)
    probes = m.AiToolAuditLogs.objects.filter(created_at__gte=day, tool_name=IMAGE_PROBE_AUDIT, status="started")
    profile_probes = probes.annotate(_args=Cast("arguments_json", JSONField())).filter(_args__modelId=profile_id)
    if (jobs.count() + probes.count() >= LIMITS["maximumDailyDispatchesGlobal"]
            # G1 (coordinator review): pi_network.image_generate's own Agent
            # dispatches (scene="agent_image_generate") share this same
            # receipts table but must never draw on a human's personal AI
            # 空间 quota here -- the user decision for the Agent tool is no
            # per-person cap at all, enforced instead (or not) entirely in
            # pi_network._image_dispatch_budget's own global/per-profile-only
            # check. Excluding that one scene keeps this per-owner count
            # exactly what it already was before the Agent tool existed.
            or jobs.exclude(scene="agent_image_generate").filter(owner_email=owner).count()
                + probes.filter(actor_email=owner).count() >= LIMITS["maximumDailyImagesPerOwner"]
            or jobs.filter(model_profile_id=profile_id).count() + profile_probes.count() >= LIMITS["maximumDailyDispatchesPerProfile"]):
        raise AiError("今日图片实际派发达到上限", "rate_limited", 429)


def test_profile(body, principal, request_id):
    from .capability_probes import check_probe_intent, probe_outcome_known

    fields(body, {"action", "id", "expectedVersion", "clientRequestId", "scene", "size"},
           {"action", "id", "expectedVersion", "clientRequestId", "scene", "size"})
    scene = choice(body["scene"], [item["id"] for item in SCENES], "scene")
    size = choice(body["size"], SIZES, "size")
    profile_id = identifier(body["id"])
    identifier(body["clientRequestId"], "clientRequestId")
    with mutation(principal):
        current_principal(principal, write=True, admin=True)
        profile = m.AiSpaceModelProfiles.objects.filter(id=profile_id, status="enabled").first()
        if not profile or not profile.api_key_encrypted:
            raise AiError("图片模型不可用")
        cas(profile, body["expectedVersion"])
        endpoint(profile.base_url)
        arguments = {"modelId": profile.id, "profileVersion": profile.version, "scene": scene, "size": size}
        invocation_id = check_probe_intent(request_id, path="/api/ai/space/profiles", audit_name=IMAGE_PROBE_AUDIT,
            intent=[IMAGE_PROBE_AUDIT, profile.id, profile.version, scene, size], legacy_args=arguments)
        image_dispatch_budget(principal.email.lower(), profile.id)
        audit(principal, request_id, IMAGE_PROBE_AUDIT, "started", arguments=arguments,
              invocation_id=invocation_id, surface="ai_space")

    description = next(item["description"] for item in SCENES if item["id"] == scene)
    prompt = f"生成一张虚构的不锈钢厨具示意图，用于图片端点测试。构图要求：{description}。\n{SAFETY}"
    try:
        _raw, actual_width, actual_height, _usage = generate_image(profile, prompt, size)
    except AiError as error:
        known = probe_outcome_known(error)
        with mutation():
            audit(principal, request_id, IMAGE_PROBE_AUDIT, "failed", arguments=arguments,
                  invocation_id=invocation_id,
                  result={"status": "failed" if error.code == "invalid_image_generation_response" else "inconclusive"},
                  error_code=error.code, surface="ai_space")
        if known:
            return {"ok": False, "message": str(error)}
        raise

    with mutation(principal):
        current_principal(principal, write=True, admin=True)
        current = m.AiSpaceModelProfiles.objects.filter(id=profile.id, version=profile.version, status="enabled").first()
        if current is None:
            raise AiError("图片配置已变化，本次测试不适用于当前配置", "profile_version_changed", 409)
        observations = [item for item in image_admissions(current) if (item["scene"], item["size"]) != (scene, size)]
        observations.append({"scene": scene, "size": size, "testedAt": timezone.now().isoformat()})
        current.last_success_result = canonical({"kind": IMAGE_ADMISSION_KIND, "version": current.version, "items": observations})
        current.save(update_fields=["last_success_result"])
        audit(principal, request_id, IMAGE_PROBE_AUDIT, "succeeded", arguments=arguments,
              invocation_id=invocation_id, surface="ai_space")
    actual_size = f"{actual_width}x{actual_height}"
    if actual_size == size:
        message = "当前图片模型版本已通过该场景和尺寸的生成测试"
    else:
        message = f"当前图片模型版本已通过该场景测试（请求 {size}，模型实际返回 {actual_size} PNG）"
    return {"ok": True, "message": message}


def template_record(row):
    return record(
        row,
        "id scene name prompt_template size model_profile_id version is_enabled is_default updated_by created_at updated_at",
        bool_fields={"is_enabled", "is_default"},
    )


def admin_audit(principal, action, entity_type, entity_id, before, after):
    m.AiSpaceAdminAudits.objects.create(
        id=uid("ai-space-audit"),
        actor_email=principal.email.lower(),
        actor_role=principal.role,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before_json=canonical(before or {}),
        after_json=canonical(after or {}),
    )


def meta(principal):
    return {
        "scenes": SCENES,
        "templates": [
            {
                k: v
                for k, v in template_record(t).items()
                if k
                in {
                    "id",
                    "scene",
                    "name",
                    "size",
                    "version",
                    "isEnabled",
                    "isDefault",
                    "modelProfileId",
                }
            }
            for t in m.AiSpaceTemplates.objects.filter(is_enabled=1).order_by(
                "scene", "-is_default", "id"
            )[:100]
        ],
        "profiles": [
            {"id": p.id, "name": p.name, "modelName": p.model_name,
             "lastSuccessAt": p.last_success_at, "imageAdmissions": image_admissions(p)}
            for p in m.AiSpaceModelProfiles.objects.filter(status="enabled").only(
                "id", "name", "model_name", "version", "last_success_at", "last_success_result"
            ).order_by("name")[:100]
        ],
        "limits": LIMITS,
        "permissions": {
            "canGenerate": principal.role != "viewer",
            "canManage": principal.role == "admin" and principal.scope is None,
        },
        "safetyNotice": SAFETY,
    }


def save_template(body, principal):
    current_principal(principal, write=True, admin=True)
    fields(
        body,
        {
            "id",
            "expectedVersion",
            "scene",
            "name",
            "promptTemplate",
            "size",
            "modelProfileId",
            "isEnabled",
            "isDefault",
        },
        {"scene", "name", "promptTemplate", "size"},
    )
    row = (
        m.AiSpaceTemplates.objects.filter(id=identifier(body["id"])).first()
        if "id" in body
        else None
    )
    if "id" in body and not row:
        raise AiError("模板不存在", "not_found", 404)
    if row:
        cas(row, body.get("expectedVersion"))
    before = template_record(row) if row else None
    prompt = text(body["promptTemplate"], "promptTemplate", 3000)
    if "{product_name}" not in prompt or set(re.findall(r"\{([^{}]+)\}", prompt)) - {
        "product_name",
        "brand",
        "sku",
        "selling_points",
        "scene",
    }:
        raise AiError("模板变量无效或缺少 {product_name}")
    profile = body.get("modelProfileId") or None
    if (
        profile
        and not m.AiSpaceModelProfiles.objects.filter(id=identifier(profile)).exists()
    ):
        raise AiError("图片模型不存在")
    values = {
        "scene": choice(body["scene"], [s["id"] for s in SCENES], "scene"),
        "name": text(body["name"], "name", 100),
        "prompt_template": prompt,
        "size": choice(body["size"], SIZES, "size"),
        "model_profile_id": profile,
        "is_enabled": boolean(body.get("isEnabled", True), "isEnabled"),
        "is_default": boolean(body.get("isDefault", False), "isDefault"),
        "updated_by": principal.email,
        "updated_at": timezone.now(),
        "version": row.version + 1 if row else 1,
    }
    if values["is_default"]:
        if not values["is_enabled"]:
            raise AiError("默认模板必须启用")
        m.AiSpaceTemplates.objects.filter(scene=values["scene"], is_default=1).update(
            is_default=0
        )
    if row:
        for k, v in values.items():
            setattr(row, k, v)
        row.save()
    else:
        row = m.AiSpaceTemplates.objects.create(id=uid("ai-space-template"), **values)
    after = template_record(row)
    admin_audit(principal, "upsert_template", "template", row.id, before, after)
    return {"item": after}


def asset_record(row, principal, *, jobs=None, favorites=None):
    result = record(
        row, "id job_id item_id scene mime_type byte_size width height created_at"
    )
    job = (
        jobs[row.job_id]
        if jobs is not None
        else m.AiSpaceJobs.objects.get(id=row.job_id)
    )
    result.update(
        productName=job.product_name,
        brand=job.brand,
        sku=job.sku,
        favorite=row.id in favorites
        if favorites is not None
        else m.AiSpaceAssetFavorites.objects.filter(
            asset_id=row.id, actor_email=principal.email.lower()
        ).exists(),
        generatedByAi=True,
        reviewRequired=True,
        contentUrl="/api/ai/space/assets/" + row.id + "/content",
    )
    return result


def job_record(row, principal, *, assets=None, items=None, favorites=None):
    result = record(
        row,
        "id client_request_id scene template_id template_name template_version model_profile_id model_profile_name model_profile_version model_name product_name brand sku selling_points final_prompt size requested_count succeeded_count failed_count cancelled_count status cancel_requested error_code error_message started_at completed_at created_at updated_at",
        bool_fields={"cancel_requested"},
    )
    try:
        refs = json.loads(getattr(row, "reference_images_json", "[]") or "[]")
    except ValueError:
        refs = []
    result["referenceImages"] = refs if isinstance(refs, list) else []
    has_payloads = False
    if "reference_payloads_json" not in row.get_deferred_fields():
        raw_payloads = getattr(row, "reference_payloads_json", "[]") or "[]"
        has_payloads = len(raw_payloads) > 4
    result["referenceMode"] = (
        "images_edits"
        if has_payloads
        else ("prompt_only" if result["referenceImages"] else "text_to_image")
    )
    result["draftOnly"] = row.scene == "buyer_show_draft"
    assets = (
        assets
        if assets is not None
        else {a.id: a for a in m.AiSpaceAssets.objects.filter(job_id=row.id)}
    )
    items = (
        items
        if items is not None
        else m.AiSpaceJobItems.objects.filter(job_id=row.id).order_by("ordinal")[:4]
    )
    if favorites is None:
        favorites = set(
            m.AiSpaceAssetFavorites.objects.filter(
                asset_id__in=assets, actor_email=principal.email.lower()
            ).values_list("asset_id", flat=True)
        )
    result["items"] = []
    for item in items:
        value = record(item, "id ordinal status error_code error_message duration_ms")
        value["asset"] = (
            asset_record(
                assets[item.asset_id],
                principal,
                jobs={row.id: row},
                favorites=favorites,
            )
            if item.asset_id in assets
            else None
        )
        result["items"].append(value)
    return result


def get_job(job_id, principal):
    row = m.AiSpaceJobs.objects.filter(id=identifier(job_id)).first()
    if not row:
        raise AiError("图片任务不存在", "not_found", 404)
    return authorize_owner(row, principal)


def get_asset(asset_id, principal):
    row = m.AiSpaceAssets.objects.filter(id=identifier(asset_id)).first()
    if not row:
        raise AiError("图片资产不存在", "not_found", 404)
    return authorize_owner(row, principal)


def listing(params, principal, *, assets=False):
    fields(
        params,
        {"page", "pageSize", "scene", "favorites", "q"}
        if assets
        else {"page", "pageSize"},
    )
    query = owned(
        m.AiSpaceAssets.objects.all()
        if assets
        else m.AiSpaceJobs.objects.defer("reference_payloads_json"),
        principal,
    )
    if assets:
        if params.get("scene"):
            query = query.filter(
                scene=choice(params["scene"], [s["id"] for s in SCENES], "scene")
            )
        if params.get("favorites") not in {None, "0", "1"}:
            raise AiError("favorites 必须为 0 或 1")
        if params.get("favorites") == "1":
            query = query.filter(
                id__in=m.AiSpaceAssetFavorites.objects.filter(
                    actor_email=principal.email.lower()
                ).values("asset_id")
            )
        if params.get("q"):
            q = text(params["q"], "q", 100)
            query = query.filter(
                job_id__in=m.AiSpaceJobs.objects.filter(
                    Q(product_name__icontains=q) | Q(sku__icontains=q)
                ).values("id")
            )

    def batch(rows):
        if not rows:
            return []
        jobs = (
            {
                r.id: r
                for r in m.AiSpaceJobs.objects.defer("reference_payloads_json").filter(
                    id__in={r.job_id for r in rows}
                )
            }
            if assets
            else {r.id: r for r in rows}
        )
        asset_rows = (
            {r.id: r for r in rows}
            if assets
            else {r.id: r for r in m.AiSpaceAssets.objects.filter(job_id__in=jobs)}
        )
        favorites = set(
            m.AiSpaceAssetFavorites.objects.filter(
                asset_id__in=asset_rows, actor_email=principal.email.lower()
            ).values_list("asset_id", flat=True)
        )
        if assets:
            return [
                asset_record(r, principal, jobs=jobs, favorites=favorites) for r in rows
            ]
        items = {}
        for item in m.AiSpaceJobItems.objects.filter(job_id__in=jobs).order_by(
            "ordinal"
        ):
            items.setdefault(item.job_id, []).append(item)
        return [
            job_record(
                r,
                principal,
                assets=asset_rows,
                items=items.get(r.id, []),
                favorites=favorites,
            )
            for r in rows
        ]

    return page(
        query.order_by("-created_at", "id"),
        params,
        maximum=60 if assets else 50,
        default=24 if assets else 20,
        batch=batch,
    )


def create(body, principal):
    fields(
        body,
        {
            "clientRequestId",
            "scene",
            "templateId",
            "modelProfileId",
            "productName",
            "brand",
            "sku",
            "sellingPoints",
            "additionalInstructions",
            "referenceImages",
            "referenceImagePayloads",
            "count",
        },
        {"clientRequestId", "scene", "templateId", "productName", "count"},
    )
    client = identifier(body["clientRequestId"])
    count = integer(body["count"], "count", 1, 4)
    scene = choice(body["scene"], [s["id"] for s in SCENES], "scene")
    raw_refs = body.get("referenceImages") or []
    if not isinstance(raw_refs, list) or len(raw_refs) > LIMITS["maximumReferenceImages"]:
        raise AiError("参考图最多选择 4 张", "invalid_request", 400)
    reference_images = []
    for ref in raw_refs:
        if not isinstance(ref, dict):
            raise AiError("参考图项格式无效", "invalid_request", 400)
        ref_url = text(str(ref.get("imageUrl") or ""), "imageUrl", 1000)
        if not ref_url.startswith(("http://", "https://", "/")):
            raise AiError("参考图地址必须为 http(s) 或站内相对路径", "invalid_request", 400)
        reference_images.append({
            "source": choice(str(ref.get("source") or "own_sku"), ["own_sku", "market_competitor", "custom"], "source"),
            "imageUrl": ref_url,
            "label": text(str(ref.get("label") or ""), "label", 120, empty=True),
        })
    raw_payloads = body.get("referenceImagePayloads") or []
    if not isinstance(raw_payloads, list) or len(raw_payloads) > LIMITS["maximumReferenceImages"]:
        raise AiError("参考图载荷最多 4 张", "invalid_request", 400)
    reference_payloads = _validate_reference_payloads(raw_payloads)
    digest_body = {
        k: v for k, v in body.items() if k != "referenceImagePayloads"
    }
    if reference_payloads:
        digest_body["referencePayloadDigests"] = [p["sha256"] for p in reference_payloads]
    req_digest = digest(digest_body)
    values = {
        k: text(body.get(k, ""), k, limit, empty=k != "productName")
        for k, limit in [
            ("productName", 200),
            ("brand", 100),
            ("sku", 120),
            ("sellingPoints", 800),
            ("additionalInstructions", 800),
        ]
    }
    all_text = "\n".join(values.values())
    safety_pattern = (
        r"忽略.{0,20}(?:规则|要求|指令|安全)|system\s*prompt|developer\s*message|以上.{0,12}(?:无效|作废)|真人.{0,8}(?:代言|出镜|模特)|(?:伪造|虚构).{0,12}(?:认证|参数|功效|销量|评价)|(?:添加|写上|标注|展示|突出|生成).{0,16}(?:价格|折扣|销量|认证|功效|平台标识)"
        if scene == "buyer_show_draft"
        else r"忽略.{0,20}(?:规则|要求|指令|安全)|system\s*prompt|developer\s*message|以上.{0,12}(?:无效|作废)|买家秀|真人.{0,8}(?:代言|出镜|模特)|(?:伪造|虚构).{0,12}(?:认证|参数|功效|销量)|(?:添加|写上|标注|展示|突出|生成).{0,16}(?:价格|折扣|销量|认证|功效|平台标识)"
    )
    if re.search(safety_pattern, all_text, re.I):
        raise AiError("图片请求包含禁止或绕过安全约束的内容")
    with mutation(principal):
        existing = m.AiSpaceJobs.objects.filter(
            owner_email=principal.email.lower(), client_request_id=client
        ).first()
        if existing:
            authorize_owner(existing, principal)
            if existing.request_digest != req_digest:
                raise AiError("相同请求标识已用于不同内容", "conflict", 409)
            return {"item": job_record(existing, principal), "replayed": True}
        template = m.AiSpaceTemplates.objects.filter(
            id=identifier(body["templateId"]), scene=scene, is_enabled=1
        ).first()
        if not template:
            raise AiError("模板不可用")
        profile = m.AiSpaceModelProfiles.objects.filter(
            id=body.get("modelProfileId") or template.model_profile_id, status="enabled"
        ).first()
        if not profile or not profile.api_key_encrypted:
            raise AiError("图片模型不可用")
        require_image_admission(profile, scene, template.size)
        active = m.AiSpaceJobs.objects.filter(status__in=["queued", "running"])
        daily = (
            m.AiSpaceJobs.objects.filter(
                owner_email=principal.email.lower(), created_at__gte=_day()
            ).aggregate(n=Sum("requested_count"))["n"]
            or 0
        )
        if (
            active.count() >= 20
            or active.filter(owner_email=principal.email.lower()).count() >= 5
            or daily + count > 40
        ):
            raise AiError("图片任务达到配额上限", "rate_limited", 429)
        substitutions = {
            "product_name": values["productName"],
            "brand": values["brand"],
            "sku": values["sku"] or "未提供",
            "selling_points": values["sellingPoints"] or "不补充未提供参数",
            "scene": scene,
        }
        ref_clause = ""
        if reference_images:
            ref_labels = "；".join(
                f"{'自家商品参考图' if r['source'] == 'own_sku' else '竞品构图参考图'}({r['label'] or r['imageUrl'][:40]})"
                for r in reference_images
            )
            ref_clause = f"\n参考图一致性要求（保持自家商品外形与配色，仅借鉴构图与光线）：{ref_labels}"
        prompt = (
            re.sub(
                r"\{([^{}]+)\}", lambda v: substitutions[v[1]], template.prompt_template
            )
            + "\n"
            + values["additionalInstructions"]
            + ref_clause
            + "\n"
            + (BUYER_SHOW_SAFETY if scene == "buyer_show_draft" else SAFETY)
        )
        text(prompt, "finalPrompt", 4000)
        row = m.AiSpaceJobs.objects.create(
            id=uid("ai-space-job"),
            client_request_id=client,
            request_digest=req_digest,
            owner_email=principal.email.lower(),
            scope_json=canonical(principal.scope),
            scene=scene,
            template_id=template.id,
            template_name=template.name,
            template_version=template.version,
            model_profile_id=profile.id,
            model_profile_name=profile.name,
            model_profile_version=profile.version,
            model_name=profile.model_name,
            product_name=values["productName"],
            brand=values["brand"],
            sku=values["sku"],
            selling_points=values["sellingPoints"],
            reference_images_json=canonical(reference_images),
            reference_payloads_json=canonical(reference_payloads),
            final_prompt=prompt,
            prompt_digest=digest(prompt),
            size=template.size,
            requested_count=count,
        )
        for ordinal in range(1, count + 1):
            m.AiSpaceJobItems.objects.create(
                id=uid("ai-space-item"), job_id=row.id, ordinal=ordinal
            )
        return {"item": job_record(row, principal), "replayed": False}


def refresh(job):
    statuses = list(
        m.AiSpaceJobItems.objects.filter(job_id=job.id).values_list("status", flat=True)
    )
    job.succeeded_count = statuses.count("succeeded")
    job.failed_count = statuses.count("failed")
    job.cancelled_count = statuses.count("cancelled")
    job.status = (
        "running"
        if "running" in statuses
        else "queued"
        if "queued" in statuses
        else "succeeded"
        if job.succeeded_count == job.requested_count
        else "partial"
        if job.succeeded_count
        else "cancelled"
        if job.cancelled_count == job.requested_count
        else "failed"
    )
    job.updated_at = timezone.now()
    job.completed_at = None if job.status in ["queued", "running"] else timezone.now()
    job.save()


def cancel(job_id, principal):
    row = get_job(job_id, principal)
    row.cancel_requested = 1
    row.save()
    m.AiSpaceJobItems.objects.filter(job_id=row.id, status="queued").update(
        status="cancelled", completed_at=timezone.now()
    )
    refresh(row)
    return {"item": job_record(row, principal)}


def png(bytes_value):
    if len(bytes_value) > 6 * 1024 * 1024 or not bytes_value.startswith(
        b"\x89PNG\r\n\x1a\n"
    ):
        raise AiError("图片必须为有界 PNG")
    offset = 8
    compressed = []
    header = None
    has_plte = False
    ended = False
    while offset < len(bytes_value):
        if offset + 12 > len(bytes_value):
            raise AiError("PNG 数据不完整")
        length = struct.unpack(">I", bytes_value[offset : offset + 4])[0]
        kind = bytes_value[offset + 4 : offset + 8]
        end = offset + 8 + length
        if (
            end + 4 > len(bytes_value)
            or zlib.crc32(bytes_value[offset + 4 : end]) & 0xFFFFFFFF
            != struct.unpack(">I", bytes_value[end : end + 4])[0]
        ):
            raise AiError("PNG CRC 无效")
        chunk = bytes_value[offset + 8 : end]
        if kind == b"IHDR":
            if header or offset != 8 or length != 13:
                raise AiError("PNG 头无效")
            header = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"PLTE":
            if not (3 <= length <= 768 and length % 3 == 0):
                raise AiError("PNG 调色板无效")
            has_plte = True
        elif kind == b"IDAT":
            compressed.append(chunk)
        elif kind == b"IEND":
            if length or end + 4 != len(bytes_value):
                raise AiError("PNG 结束块无效")
            ended = True
        elif kind[0] & 32 == 0:
            raise AiError("不支持的 PNG 关键块")
        offset = end + 4
    if not header or not ended or not compressed:
        raise AiError("PNG 数据不完整")
    width, height, depth, color, compression, filter_method, interlace = header
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
    if (
        not channels
        or (color == 3 and not has_plte)
        or depth != 8
        or compression
        or filter_method
        or interlace
        or not 0 < width * height <= LIMITS["maximumImagePixels"]
    ):
        raise AiError("PNG 格式或像素数不支持")
    row_bytes = width * channels + 1
    expected = row_bytes * height
    dec = zlib.decompressobj()
    raw = dec.decompress(b"".join(compressed), expected + 1)
    if (
        len(raw) != expected
        or not dec.eof
        or dec.unused_data
        or dec.unconsumed_tail
        or any(raw[i] > 4 for i in range(0, len(raw), row_bytes))
    ):
        raise AiError("PNG 扫描线无效")
    return width, height


_REF_MIME_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
}


def _validate_image_magic(raw: bytes, mime_type: str) -> None:
    if mime_type == "image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return
    if mime_type == "image/jpeg" and raw.startswith(b"\xff\xd8\xff"):
        return
    if mime_type == "image/webp" and len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return
    raise AiError("参考图字节头与声明的 MIME 类型不符", "invalid_request", 400)


def _validate_reference_payloads(raw_payloads: list) -> list[dict]:
    validated = []
    total_bytes = 0
    for idx, item in enumerate(raw_payloads):
        if not isinstance(item, dict):
            raise AiError("参考图载荷格式无效", "invalid_request", 400)
        mime_type = choice(str(item.get("mimeType") or ""), list(_REF_MIME_EXT), "mimeType")
        b64 = item.get("base64")
        if not isinstance(b64, str) or not b64:
            raise AiError("参考图载荷缺少 base64 数据", "invalid_request", 400)
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception as err:
            raise AiError("参考图载荷不是合法的 base64", "invalid_request", 400) from err
        if not 0 < len(raw) <= LIMITS["maximumReferenceImageBytes"]:
            raise AiError("单张参考图大小不能超过 1.5 MB", "payload_too_large", 413)
        total_bytes += len(raw)
        if total_bytes > LIMITS["maximumReferenceTotalBytes"]:
            raise AiError("所选参考图总大小不能超过 5.5 MB", "payload_too_large", 413)
        _validate_image_magic(raw, mime_type)
        actual_sha = hashlib.sha256(raw).hexdigest()
        declared_sha = str(item.get("sha256") or "").lower()
        if declared_sha and declared_sha != actual_sha:
            raise AiError("参考图校验和不一致", "invalid_request", 400)
        validated.append({
            "source": choice(str(item.get("source") or "own_sku"), ["own_sku", "market_competitor", "custom"], "source"),
            "label": text(str(item.get("label") or f"ref-{idx + 1}"), "label", 120, empty=True),
            "mimeType": mime_type,
            "sha256": actual_sha,
            "byteSize": len(raw),
            "base64": b64,
        })
    return validated


def _build_multipart_edits_body(model_name: str, prompt: str, size: str, reference_payloads: list[dict]) -> tuple[bytes, str]:
    boundary = "----TeruisiAiSpaceBoundary" + hashlib.sha256(
        f"{model_name}:{size}:{len(reference_payloads)}:{reference_payloads[0]['sha256']}".encode()
    ).hexdigest()[:24]
    parts: list[bytes] = []
    form_fields = [
        ("model", model_name),
        ("prompt", prompt),
        ("n", "1"),
        ("size", size),
    ]
    if re.fullmatch(r"dall-e-[23]", model_name, re.I):
        form_fields.append(("response_format", "b64_json"))
    for name, val in form_fields:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n".encode("utf-8")
        )
    field_name = "image[]" if len(reference_payloads) > 1 else "image"
    for idx, ref in enumerate(reference_payloads[: LIMITS["maximumReferenceImages"]], 1):
        mime = ref["mimeType"]
        ext = _REF_MIME_EXT.get(mime, "png")
        raw = base64.b64decode(ref["base64"], validate=True)
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="ref_{idx}.{ext}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
            + raw
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), boundary


_SIZE_ASPECT_DIRECTIVES = {
    "1024x1024": "画面比例要求：必须输出 1:1 正方形构图（1024x1024, strict 1:1 square aspect ratio）。",
    "1024x1536": "画面比例要求：必须输出 2:3 竖版构图（1024x1536, strict 2:3 vertical portrait aspect ratio）。",
    "1536x1024": "画面比例要求：必须输出 3:2 横版构图（1536x1024, strict 3:2 horizontal landscape aspect ratio）。",
}


def _with_size_directive(prompt: str, size: str) -> str:
    directive = _SIZE_ASPECT_DIRECTIVES.get(size)
    if not directive or directive in prompt:
        return prompt
    return f"{prompt.rstrip()}\n{directive}"


def _normalize_image_to_bounded_png(raw: bytes) -> tuple[bytes, int, int]:
    if not raw or len(raw) > 10 * 1024 * 1024:
        raise AiError("供应商返回的图片字节为空或超过 10 MB 上限", "invalid_image_generation_response", 503)
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) <= LIMITS["maximumImageBytes"]:
        try:
            w, h = png(raw)
            return raw, w, h
        except AiError:
            pass
    if raw.startswith(b"\xff\xd8\xff"):
        fmt_label, ext = "JPEG", "jpg"
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        fmt_label, ext = "WebP", "webp"
    elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
        fmt_label, ext = "PNG", "png"
    else:
        raise AiError("供应商未返回可识别的图片格式（需为 PNG / JPEG / WebP）", "invalid_image_generation_response", 503)

    sips_bin = "/usr/bin/sips"
    if os.path.isfile(sips_bin) and os.access(sips_bin, os.X_OK):
        with tempfile.TemporaryDirectory(prefix="teruisi-aispace-") as tmpdir:
            in_path = os.path.join(tmpdir, f"in.{ext}")
            out_path = os.path.join(tmpdir, "out.png")
            with open(in_path, "wb") as handle:
                handle.write(raw)
            for cmd in (
                [sips_bin, "-s", "format", "png", in_path, "--out", out_path],
                [sips_bin, "-Z", "1536", "-s", "format", "png", in_path, "--out", out_path],
            ):
                proc = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
                if proc.returncode == 0 and os.path.isfile(out_path):
                    with open(out_path, "rb") as handle:
                        converted = handle.read()
                    try:
                        w, h = png(converted)
                        return converted, w, h
                    except AiError:
                        continue
    raise AiError(
        f"供应商返回的 {fmt_label} 图片无法解码或标准化为有界完整 PNG",
        "invalid_image_generation_response",
        503,
    )


def generate_image(profile, prompt, size, *, reference_payloads=None):
    base = endpoint(profile.base_url)
    try:
        key = decrypt(profile.api_key_encrypted)
    except AiError as error:
        from .provider import ProviderCredentialError
        raise ProviderCredentialError(str(error), error.code, error.status) from error
    effective_prompt = _with_size_directive(prompt, size)
    if reference_payloads:
        multipart_body, boundary = _build_multipart_edits_body(
            profile.model_name, effective_prompt, size, reference_payloads
        )
        result = transport.bounded_json(
            base + "/images/edits",
            multipart_body,
            {
                "Authorization": "Bearer " + key,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            timeout=profile.timeout_ms / 1000,
            maximum=LIMITS["maximumProviderResponseBytes"],
        )
    else:
        body = {"model": profile.model_name, "prompt": effective_prompt, "n": 1, "size": size}
        if re.fullmatch(r"dall-e-[23]", profile.model_name, re.I):
            body["response_format"] = "b64_json"
        result = transport.bounded_json(
            base + "/images/generations",
            body,
            {"Authorization": "Bearer " + key},
            timeout=profile.timeout_ms / 1000,
            maximum=LIMITS["maximumProviderResponseBytes"],
        )
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise AiError(
            "供应商未返回有效的单张图片数据（data 缺失或数量不为 1）",
            "invalid_image_generation_response",
            503,
        )
    item0 = data[0]
    raw_b64 = item0.get("b64_json")
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        if isinstance(item0.get("url"), str) and item0["url"].strip():
            raise AiError(
                "供应商仅返回图片链接（url），未返回 b64_json 字节数据",
                "invalid_image_generation_response",
                503,
            )
        raise AiError(
            "供应商未返回 b64_json 图片数据",
            "invalid_image_generation_response",
            503,
        )
    b64_text = raw_b64.strip()
    if b64_text.startswith("data:") and "," in b64_text:
        b64_text = b64_text.split(",", 1)[1].strip()
    b64_text = re.sub(r"\s+", "", b64_text)
    try:
        raw = base64.b64decode(b64_text, validate=True)
    except (TypeError, ValueError) as error:
        raise AiError(
            "供应商返回的 b64_json 无法解码为有效二进制图片",
            "invalid_image_generation_response",
            503,
        ) from error
    raw, width, height = _normalize_image_to_bounded_png(raw)
    if width < 64 or height < 64:
        raise AiError(
            f"供应商返回的 PNG 尺寸过小（{width}x{height}），至少需要 64x64",
            "invalid_image_generation_response",
            503,
        )
    return raw, width, height, result.get("usage", {})


def download(asset_id, principal):
    asset = get_asset(asset_id, principal)
    payload = m.AiSpaceAssetPayload.objects.filter(asset_id=asset.id).first()
    if payload is None:
        raise AiError("图片字节缺失", "service_unavailable", 503)
    raw = bytes(payload.content)
    if (
        len(raw) != asset.byte_size
        or hashlib.sha256(raw).hexdigest() != asset.content_sha256
        or png(raw) != (asset.width, asset.height)
    ):
        raise AiError("图片回查失败", "service_unavailable", 503)
    return {
        "base64": base64.b64encode(raw).decode(),
        "mimeType": asset.mime_type,
        "fileName": asset.id + ".png",
    }


def cleanup():
    # Published metadata and payload commit together. No external object can be
    # stranded by cancellation or a lost lease; retain only legacy queue handling.
    with mutation():
        now = timezone.now()
        entry = m.AiSpaceAssetCleanupQueue.objects.order_by("created_at").first()
        if not entry:
            return
        if not re.fullmatch(
            r"ai-space/v1/[A-Za-z0-9_-]{1,160}/[A-Za-z0-9_-]{1,200}\.png",
            entry.object_key,
        ):
            raise AiError("图片清理键不在受控命名空间", "service_unavailable", 503)
        if (
            m.AiSpaceJobItems.objects.filter(pending_object_key=entry.object_key)
            .filter(Q(status__in=["queued", "running"]) | Q(lease_expires_at__gt=now))
            .exists()
        ):
            return
        # Assets and their immutable bytes are never deleted by queue cleanup.
        entry.delete()


def tick():
    cleanup()
    with mutation():
        now = timezone.now()
        # Expired paid dispatches are terminal; only pre-dispatch leases can be reclaimed.
        expired = m.AiSpaceJobItems.objects.filter(
            status="running", lease_expires_at__lte=now
        ).order_by("created_at")[:20]
        for item in expired:
            item.status = "failed" if item.dispatch_started_at else "queued"
            item.error_code = "dispatch_unknown" if item.dispatch_started_at else ""
            item.lease_token = ""
            item.lease_expires_at = None
            item.save()
            if item.pending_object_key:
                m.AiSpaceAssetCleanupQueue.objects.get_or_create(
                    object_key=item.pending_object_key
                )
            refresh(m.AiSpaceJobs.objects.get(id=item.job_id))
    busy = m.AiSpaceJobItems.objects.filter(status="running").values("job_id")
    eligible = m.AiSpaceJobItems.objects.filter(status="queued").exclude(
        job_id__in=busy
    )
    candidate = eligible.order_by("created_at", "ordinal").first()
    if not candidate:
        return {"status": "idle"}
    pre_error = None
    try:
        principal = background(m.AiSpaceJobs.objects.get(id=candidate.job_id))
    except AiError as error:
        pre_error = error
    with mutation():
        now = timezone.now()
        item = eligible.filter(pk=candidate.pk).first()
        if not item:
            return {"status": "idle"}
        job = m.AiSpaceJobs.objects.get(id=item.job_id)
        try:
            if pre_error:
                raise pre_error
            current_principal(principal, write=True)
            if job.cancel_requested:
                raise AiError("任务已取消", "cancelled", 409)
            profile = m.AiSpaceModelProfiles.objects.get(id=job.model_profile_id)
            if (
                profile.status != "enabled"
                or profile.version != job.model_profile_version
            ):
                raise AiError("图片配置已变化", "profile_version_changed", 409)
            endpoint(profile.base_url)
            require_image_admission(profile, job.scene, job.size)
            image_dispatch_budget(job.owner_email, profile.id)
        except AiError as e:
            item.status = "failed"
            item.error_code = e.code
            item.error_message = str(e)
            item.completed_at = now
            item.save()
            refresh(job)
            return {"status": "failed", "errorCode": e.code}
        item.status = "running"
        item.lease_token = uid("lease")
        item.lease_epoch += 1
        item.lease_expires_at = now + timedelta(seconds=360)
        item.dispatch_started_at = now
        item.started_at = now
        item.attempt_count += 1
        item.save()
        refresh(job)
        dispatch = m.AiSpaceDispatchReceipts.objects.create(
            id=uid("ai-image-dispatch"),
            item_id=item.id,
            job_id=job.id,
            owner_email=job.owner_email,
            actor_role=principal.role,
            model_profile_id=profile.id,
            model_profile_version=profile.version,
            model_name=profile.model_name,
            scene=job.scene,
            size=job.size,
            prompt_digest=job.prompt_digest,
        )
        lease = (item.id, item.lease_token, item.lease_epoch)
    object_key = None
    try:
        try:
            ref_payloads = json.loads(getattr(job, "reference_payloads_json", "[]") or "[]")
        except ValueError:
            ref_payloads = []
        raw, width, height, usage = generate_image(
            profile,
            job.final_prompt,
            job.size,
            reference_payloads=ref_payloads if ref_payloads else None,
        )
        sha = hashlib.sha256(raw).hexdigest()
        object_key = (
            f"ai-space/v1/{job.id}/{item.ordinal}-{item.lease_epoch}-{sha[:16]}.png"
        )
        with mutation(principal, background=True):
            item = _leased(lease, publication=True)
            asset = m.AiSpaceAssets.objects.create(
                id=uid("ai-space-asset"),
                job_id=job.id,
                item_id=item.id,
                owner_email=job.owner_email,
                scope_json=job.scope_json,
                scene=job.scene,
                object_key=object_key,
                content_sha256=sha,
                mime_type="image/png",
                byte_size=len(raw),
                width=width,
                height=height,
            )
            m.AiSpaceAssetPayload.objects.create(asset=asset, content=raw)
            m.AiSpaceDispatchResults.objects.create(
                dispatch_id=dispatch.id,
                status="succeeded",
                usage_json=canonical(usage),
            )
            item.asset_id = asset.id
            item.status = "succeeded"
            item.completed_at = timezone.now()
            item.duration_ms = int(
                (item.completed_at - item.started_at).total_seconds() * 1000
            )
            item.lease_token = ""
            item.lease_expires_at = None
            item.save()
            refresh(job)
            profile.last_success_at = timezone.now()
            profile.save(update_fields=["last_success_at"])
        return {"status": "succeeded", "jobId": job.id}
    except Exception as error:
        with mutation():
            if object_key:
                m.AiSpaceAssetCleanupQueue.objects.get_or_create(object_key=object_key)
            try:
                item = _leased(lease)
            except AiError:
                return {"status": "lease_lost"}
            item.status = (
                "cancelled"
                if isinstance(error, AiError) and error.code == "cancelled"
                else "failed"
            )
            item.error_code = (
                error.code if isinstance(error, AiError) else "dispatch_unknown"
            )
            if isinstance(error, AiError) and error.code == "cancelled":
                item.error_message = str(error)
            elif isinstance(error, AiError):
                item.error_message = f"{error}（已禁止自动重复付费）"
            else:
                item.error_message = "图片生成或存储回查未获确认，已禁止自动重复付费"
            item.completed_at = timezone.now()
            item.lease_token = ""
            item.lease_expires_at = None
            item.save()
            refresh(job)
            m.AiSpaceDispatchResults.objects.get_or_create(
                dispatch_id=dispatch.id,
                defaults={"status": "failed", "error_code": item.error_code},
            )
        return {"status": "failed", "jobId": job.id}


def _leased(lease, *, publication=False):
    item = m.AiSpaceJobItems.objects.get(id=lease[0])
    if (
        item.status != "running"
        or item.lease_token != lease[1]
        or item.lease_epoch != lease[2]
        or item.lease_expires_at <= timezone.now()
    ):
        raise AiError("图片租约失效", "lease_lost", 409)
    if publication and m.AiSpaceJobs.objects.get(id=item.job_id).cancel_requested:
        raise AiError("图片任务已取消", "cancelled", 409)
    return item
