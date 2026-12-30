"""Django-side half of codex-bridge-v1's gateway kinds (contract section
four).

This module only ever runs inside pi_gateway.execute()'s dispatch table (see
pi_gateway._codex_model / pi_gateway._codex_mcp), reached by the exact same
capability-token path every Pi `model`/`tool` request already goes through
(pi_gateway.capability()). It never opens its own HTTP route and never talks
to the Runner directly -- the wire shape in and out is the one
backend/pi_runner/codex.py's CodexSession.bridge_request already builds
(contract 3.5) and already expects back.

Step 4a covered: the model-channel parts of 4.1, the codex_model Responses
entry point (4.2), verbatim-text echo (4.2a), and the codex_model-related
rows of 4.4's unknown/known-rejection table.

Step 4b (this revision) adds: the real MCP entry point (kind=codex_mcp,
contract 4.3) -- mcp_catalog()/mcp() below -- and wires tool_policy's
namespace-catalog argument to that same real catalog instead of 4a's
_placeholder_mcp_catalog (removed); plus engine_for() (contract 4.5).
"""
import json
import re
import time

from . import configuration, pi_gateway, transport
from . import pi_selection
from . import pi_service as service
from .codex_stream import RawResponsesStream
from .model_capabilities import MAX_PROVIDER_BYTES, cost_exact_cents, options, price_version, usage_numbers
from .pi_models import PiEvent, PiOperation
from .policy import AiError, canonical, passive

# Contract 7.4: file-shaped central tools cannot be reached through MCP at
# all -- a tools/call result only ever carries text/JSON content (contract
# 4.3's own tools/call return shape), never a byte payload the way Pi's own
# extension-mediated `file`-kind gateway result can (gateway-extension.mjs's
# kind:'file' branch, which the codex-bridge-v1 protocol has no equivalent
# of). get_pi_dataset_export's whole purpose is handing back a large,
# binary-capable export file, so it is excluded from the catalog Codex ever
# sees -- not merely refused at call time, excluded, so it also never shows
# up as something the model could plan around and then fail to use.
# start_pi_dataset_export is excluded alongside get_pi_dataset_export for
# the same reason (review finding): it only ever hands back an exportId for
# an async export whose completed file get_pi_dataset_export would
# otherwise return -- with get_pi_dataset_export already excluded, letting
# a Codex session start an export it can never retrieve through MCP would
# just let the model plan around a dead end (burn the export quota/rows
# budget on a result it can never see), the exact outcome excluding
# get_pi_dataset_export alone was already meant to prevent.
CODEX_MCP_EXCLUDED = {"start_pi_dataset_export", "get_pi_dataset_export"}

# Accept the optional public update_plan alongside the seven tools Codex
# 0.172.0's own exec runtime always offers (containers/pi-agent/codex-
# config.toml's model never sees anything else as a bare function), plus the
# three MCP-resource-primitive functions the real probe confirmed Codex
# emits even with no MCP server configured (contract 2.3 step 5's "尽管
# ... 从未出现 MCP 业务工具" paragraph; those three are not business tools,
# they're Codex's own generic "list/read an MCP resource" primitives and
# are offered independently of which MCP servers are configured).
CODEX_BUILTIN_TOOLS = {
    "exec_command", "write_stdin", "request_user_input", "view_image",
    "get_goal", "create_goal", "update_goal", "update_plan",
    "list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource",
}
# The teruisi MCP server only exposes tools, never MCP resources. Keep the
# three primitives in CODEX_BUILTIN_TOOLS so tool_policy() still accepts
# codex-cli's wire payload, then strip them from the relayed catalog so Codex
# never burns Round 1 probing empty resources before replying or querying data.
CODEX_UNUSED_MCP_RESOURCE_TOOLS = {
    "list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource",
}

CODEX_MCP_NAMESPACE = "mcp__teruisi"

# Batch 2 item 1 (user decision): official subagents turned on, with a
# concurrency cap of 4 set in config.toml/codex-host.mjs. Real-container
# probe (2026-12-07, containers/pi-agent/run_codex_batch2_probe.py against
# codex-cli 0.172.0 with agents.enabled=true + agents.max_concurrent_
# threads_per_session=4): the collaborator surface is a single namespace
# `multi_agent_v1` whose inner tools are exactly these five functions
# (confirmed verbatim from the real tools array the provider actually
# received) -- `create_goal`/`get_goal`/`update_goal` (already in
# CODEX_BUILTIN_TOOLS) are a separate, always-present flat-function
# surface, not nested under this namespace. No other namespace is ever
# allowed (tool_policy below still rejects everything else, same
# second-line-of-defense role batch 1's comment already describes).
CODEX_MULTI_AGENT_NAMESPACE = "multi_agent_v1"
CODEX_MULTI_AGENT_TOOLS = {"close_agent", "resume_agent", "send_input", "spawn_agent", "wait_agent"}

MAX_CODEX_TOOLS = 128

# First-review fix (contract 4.2 step 4): the request body used to be
# filtered by blocklist (reject a few named fields, pass the rest through
# untouched). Flipped to a whitelist -- every key codex-cli 0.172.0 was
# actually observed sending in the 4a construction fixtures and contract
# section seven's own probe notes, plus the handful this module itself
# always sets (model/stream/store/instructions). A field not named here is
# a known, loud rejection (pi_codex_body_rejected) rather than a silent
# pass-through of something nobody has reviewed. `metadata` and `user` are
# deliberately left out of this set (and out of the relayed body) rather
# than merely unlisted -- see model_relay's own comment at the point they
# are dropped.
_BODY_WHITELIST = {
    "model", "instructions", "input", "tools", "tool_choice",
    "parallel_tool_calls", "reasoning", "include", "store", "stream",
    "prompt_cache_key", "client_metadata", "text", "service_tier",
    "max_output_tokens",
}


def require_codex_model(model):
    """Contract 4.2 step 2: Codex only ever speaks the Responses wire shape.

    model_relay() always calls this before touching anything else about the
    request body -- a non-Responses model entry is a known, pre-provider
    rejection (contract 4.4's "模型条目不是 Responses" row), never an
    unknown result.
    """
    if model.protocol != "openai_compatible" or options(model).get("openaiApiMode") != "responses":
        raise AiError("Codex 只支持 Responses 模型条目", "pi_codex_model_unsupported", 400)


def codex_eligible(model):
    """Contract 5.1: non-raising form of require_codex_model for the model list."""
    try:
        require_codex_model(model)
    except AiError:
        return False
    return True


def engine_for(session):
    """Contract 4.5's three-level read order for a session's engine, with
    no migration: the first PiOperation (seq=1, whose payload_json always
    carries `engine` once prompt() -- below -- has run at least once) is
    checked first since it is the value every worker dispatch (contract
    4.6) and every later engine_mismatch/engine_unsupported gate actually
    acts on; the session_created PiEvent (written at create_session time,
    contract 4.5's own note that there is no operation yet at that point)
    is the fallback for a session that has never had a prompt sent at all;
    "pi" is the default for any session created before this feature
    existed, exactly like Runner-side engine_for_key's own default-on-miss
    convention (backend/pi_runner/codex.py).

    operation_seq only ever increases (never resets across a generation
    rotation), so the first operation a session ever has is always seq=1 --
    there is exactly one such row per session, never a tie to break.
    """
    first = PiOperation.objects.filter(session=session, seq=1).values_list("payload_json", flat=True).first()
    if first is not None:
        engine = json.loads(first).get("engine")
        if engine is not None:
            return engine
    created = PiEvent.objects.filter(session=session, event_type="session_created").values_list(
        "data_json", flat=True).first()
    if created is not None:
        engine = json.loads(created).get("engine")
        if engine is not None:
            return engine
    return "pi"


def _reject(code):
    """A tool_policy/body rejection is a *known* outcome (contract 4.4): the
    request never reaches the provider, so it can never leave a genuinely
    unknown effect behind. model_relay() therefore never lets these surface
    as a raised exception that would unwind into pi_gateway.execute()'s own
    except-block (which exists to catch truly unknown provider/transport
    failures and freeze the session) -- it returns an ordinary completed
    gateway result instead, exactly the way pi_gateway._tool's own
    pi_business branch already turns a known AiError into a plain {"ok":
    False, ...} return (pi_gateway.py's _tool, the pi_business branch) rather
    than letting it propagate. The shape returned here is the non-200
    branch CodexSession._deliver_bridge_response (backend/pi_runner/
    codex.py) already knows how to replay to the container as a plain JSON
    body: codex-forwarder.mjs hands that straight back to Codex as an HTTP
    error, and Codex settles the turn itself (contract 4.4: "当轮转为
    failed（Codex 收到 400 后退出）").
    """
    # pi_gateway.execute() unpacks every handler's return as
    # (result, usage, request_id) (pi_gateway.py's dispatch table / the line
    # right after it, `result, usage, request_id = {...}[payload["kind"]]
    # (payload, op, principal)`) -- a known rejection still has to match that
    # 3-tuple shape to become a normal completed dispatch; no usage and no
    # provider_request_id were ever produced, so both are empty/blank.
    return {"status": 400, "contentType": "application/json", "json": {"error": code}}, {}, ""


def tool_policy(tools, mcp_tool_names):
    """Contract 4.2's tool_policy. `mcp_tool_names` is a set of raw MCP tool
    names (no `mcp__teruisi__` prefix -- contract 4.3's own naming note:
    Codex's `function_call` carries the raw name plus a separate
    `namespace` field, never a prefixed name) that the namespace's inner
    function list is checked against. model_relay() below always builds
    this set from mcp_catalog() -- the exact same tools/list algorithm
    mcp()'s own tools/list branch uses -- so a tool name tool_policy lets
    through a Codex request is always one mcp()'s own tools/call would also
    agree to execute; neither can grant an ability the other would refuse.

    Batch 2 item 1: with agents.enabled=true, exactly one more namespace
    (CODEX_MULTI_AGENT_NAMESPACE, "multi_agent_v1") is now also allowed,
    alongside (never instead of) the teruisi MCP namespace -- a request
    can carry both at once (the real provider request always does, per the
    real-container probe), each namespace still only once each. Its inner
    tools are checked against the fixed CODEX_MULTI_AGENT_TOOLS whitelist,
    not against mcp_tool_names (that set is specific to the MCP catalog;
    the collaborator tools are never MCP tools).

    Subagent note (suggestion item, 2026-12-07 review, revised): a spawned
    collaborator thread's own request (model_relay's _is_subagent_request)
    used to be rejected outright here whenever its multi_agent_v1 catalog
    listed `spawn_agent`, as a second, independent Django-side guard behind
    the container's own agents.max_depth=1 (codex-config.toml). There is no
    real-container evidence that codex-cli 0.172.0 ever omits `spawn_agent`
    from a subagent's own catalog under max_depth=1 -- if the container
    does include it there (as it does for the main thread), that rejection
    would fail every single subagent turn. tool_policy therefore now
    validates a subagent's catalog exactly like the main thread's
    (`spawn_agent` still passes, since it stays in CODEX_MULTI_AGENT_TOOLS
    and is never subagent-specific here); model_relay is the one that
    strips `spawn_agent` back out of the relayed multi_agent_v1 namespace
    for a subagent request before it ever reaches the provider, so the
    request still succeeds and the nested-spawn rule is still enforced --
    as a strip rather than as a whole-request rejection.

    Returns None. Raises AiError (pi_codex_tool_rejected, 403) on any
    rejection -- model_relay() catches that itself and turns it into
    _reject(), per contract 4.4's completed/known-rejection row.
    """
    if not isinstance(tools, list) or len(tools) > MAX_CODEX_TOOLS:
        raise AiError("Codex 工具目录无效", "pi_codex_tool_rejected", 403)
    namespaces_seen = set()
    for item in tools:
        if not isinstance(item, dict) or item.get("type") not in {"function", "namespace"}:
            raise AiError("Codex 工具类型不被允许", "pi_codex_tool_rejected", 403)
        if item["type"] == "function":
            if item.get("name") not in CODEX_BUILTIN_TOOLS:
                raise AiError("Codex 内置工具不在白名单", "pi_codex_tool_rejected", 403)
            continue
        # type == "namespace": only the teruisi MCP namespace and the
        # official collaborator-subagent namespace are ever allowed, each
        # at most once (contract 4.2's "其它 namespace 一律拒绝" -- this is
        # the second, Django-side line of defense behind config.toml's own
        # agents.enabled/max_concurrent_threads_per_session, the same
        # defense-in-depth role batch 1's comment already described for
        # the now-superseded "always reject multi_agent_v1" rule).
        name = item.get("name")
        if name not in (CODEX_MCP_NAMESPACE, CODEX_MULTI_AGENT_NAMESPACE) or name in namespaces_seen:
            raise AiError("Codex 命名空间工具不被允许", "pi_codex_tool_rejected", 403)
        namespaces_seen.add(name)
        inner = item.get("tools")
        if not isinstance(inner, list) or not inner:
            raise AiError("Codex 命名空间工具结构无效", "pi_codex_tool_rejected", 403)
        allowed_inner = mcp_tool_names if name == CODEX_MCP_NAMESPACE else CODEX_MULTI_AGENT_TOOLS
        for entry in inner:
            if (not isinstance(entry, dict) or entry.get("type") != "function"
                    or entry.get("name") not in allowed_inner):
                raise AiError("Codex 命名空间内层工具不在授权目录", "pi_codex_tool_rejected", 403)


def mcp_catalog(principal, op):
    """Contract 4.3's tools/list algorithm: the one place that decides which
    central tools a Codex session's MCP namespace can ever see. Both
    tool_policy's namespace check (via model_relay, below) and mcp()'s own
    tools/list and tools/call branches call this exact function, so a tool
    name allowed by one is always allowed by the other -- there is no
    second, independently-drifting copy of this filter anywhere.

    `catalog(principal)` with no operation (pi_gateway.catalog's own
    `operation=None` default) already excludes every pi_native/pi_business
    tool -- the agent-tree and business-write surfaces never enter Codex's
    MCP namespace at all, regardless of pi_selection. `op` is only used for
    pi_selection.for_operation(op) (the per-environment single-shop fence),
    exactly the way pi_gateway._model's own readonly-tool branch narrows
    the same catalog for Pi.

    Returns the filtered list of catalog entries (each a dict with at least
    `name`/`description`/`inputSchema`), never raw names -- mcp()'s
    tools/list needs the full entries to build its MCP response; tool_
    policy only needs {entry["name"] for entry in result}.

    External-network tools (web_search/web_fetch/image_generate) are added
    separately via pi_gateway.network_admission(), which reads the same
    per-operation admin authorization pi_service.prompt() froze onto `op`
    for a Pi session -- this does not widen catalog(principal)'s own
    no-operation call above, so pi_native/pi_business still never enter a
    Codex session's MCP namespace.
    """
    _, readonly = pi_gateway.catalog(principal)
    _, admitted_network = pi_gateway.network_admission(principal, op)
    _, admitted_gov = pi_gateway.governed_action_admission(principal, op)
    selected = pi_selection.filter_catalog([*readonly, *admitted_network, *admitted_gov], pi_selection.for_operation(op))
    if pi_gateway.is_operation_ephemeral(op):
        selected = [item for item in selected if item.get("name") not in pi_gateway.EPHEMERAL_EXCLUDED_TOOLS]
    if not pi_selection.codex_datasets_enabled():
        selected = [item for item in selected if item["name"] not in pi_selection.CODEX_DATASET_TOOLS]
    return [entry for entry in selected if entry["name"] not in CODEX_MCP_EXCLUDED]


def _is_subagent_request(body):
    """Batch 2 item 2: True exactly when this Responses request body's own
    `client_metadata` carries the real codex-cli 0.172.0 collaborator-thread
    marker (see model_relay's own comment at its one call site for the
    real-container evidence this is based on). Any shape other than a dict
    with that exact key/value is treated as "not a subagent request" --
    including a missing/malformed client_metadata altogether -- so a body
    this check cannot positively identify as a collaborator's own request
    still gets the main thread's normal live-text treatment, never the
    other way around (a false positive here would silently drop a real
    main-thread preview; a false negative only means a collaborator
    thread's text is echoed too, which 4.2a's existing per-messageId
    switching already tolerates for the main thread's own multi-item case).
    """
    metadata = body.get("client_metadata")
    return isinstance(metadata, dict) and metadata.get("x-openai-subagent") == "collab_spawn"


def _strip_spawn_agent(tools):
    """Batch 2 item 1 (revised, 2026-12-07 review): the second, Django-side
    max_depth=1 guard against a subagent re-spawning a further nested
    collaborator. tool_policy() already validated `tools` (so every item
    here is a dict with a known "type"); this rebuilds the same list,
    replacing only the multi_agent_v1 namespace entry's own inner tools
    list with a copy that omits `spawn_agent`, so the relayed body never
    offers the real provider a tool this gateway intends to refuse to
    execute anyway. Every other namespace/tool entry (including the
    multi_agent_v1 entry's own other keys) passes through unchanged, as
    the same object -- only the one list that could contain `spawn_agent`
    is ever copied.

    Mirrors tool_policy's own shape assumptions exactly (list of dicts;
    `tools.get("tools")` is the namespace's inner function list) rather
    than re-deriving them, so the two can never silently drift apart on
    what counts as "the multi_agent_v1 namespace's tools".
    """
    result = []
    for item in tools:
        if isinstance(item, dict) and item.get("type") == "namespace" and item.get("name") == CODEX_MULTI_AGENT_NAMESPACE:
            inner = item.get("tools")
            if isinstance(inner, list):
                item = {**item, "tools": [entry for entry in inner if not (isinstance(entry, dict) and entry.get("name") == "spawn_agent")]}
        result.append(item)
    return result


def _strip_unused_mcp_resource_tools(tools):
    """Strip built-in MCP resource primitives that teruisi MCP never implements."""
    if not isinstance(tools, list):
        return tools
    return [
        item for item in tools
        if not (isinstance(item, dict) and item.get("type") == "function"
                and item.get("name") in CODEX_UNUSED_MCP_RESOURCE_TOOLS)
    ]


_SUBAGENT_STRIPPED_EXTRA_TOOLS = frozenset({
    "get_pi_business_action",
    "get_pi_business_options",
    "generate_business_file",
    "save_personal_memory",
    "delete_personal_memory",
    "archive_personal_memory",
    "query_dingtalk_workspace",
    "get_daily_work_traces",
})


def _strip_network_tools(tools, *, catalog_entries=None):
    """G3 + B3-2: a collaborator/review subagent thread loses every external
    network tool, browser tool, full-auto/business write tool, draft prepare_*
    tool, execute_* tool, file-generation/memory-write tool, pi_native tree
    tool, and any central catalog entry whose risk != "read_only" before the
    tool catalog ever reaches the provider. Subagent context therefore only
    ever sees read-only query tools within the caller's own principal.scope.
    """
    non_readonly_names = set()
    if isinstance(catalog_entries, list):
        for entry in catalog_entries:
            if isinstance(entry, dict) and entry.get("name") and entry.get("risk") != "read_only":
                non_readonly_names.add(entry["name"])
    from . import pi_browser, pi_business, pi_full_auto, pi_native, pi_network
    hidden = (
        set(pi_network.TOOLS)
        | set(pi_browser.TOOLS)
        | set(pi_full_auto.TOOLS)
        | set(pi_business.TOOLS)
        | set(pi_native.TOOLS)
        | set(_SUBAGENT_STRIPPED_EXTRA_TOOLS)
        | non_readonly_names
    )

    def _is_forbidden_for_subagent(entry):
        if not isinstance(entry, dict):
            return False
        name = entry.get("name")
        if not isinstance(name, str):
            return False
        if name in hidden:
            return True
        if name.startswith(("prepare_", "execute_", "create_")):
            return True
        return False

    result = []
    for item in tools:
        if isinstance(item, dict) and item.get("type") == "namespace" and item.get("name") == CODEX_MCP_NAMESPACE:
            inner = item.get("tools")
            if isinstance(inner, list):
                filtered_inner = [entry for entry in inner if not _is_forbidden_for_subagent(entry)]
                if not filtered_inner:
                    continue
                item = {**item, "tools": filtered_inner}
        result.append(item)
    return result


_NON_RETRYABLE_ERROR_RE = re.compile(
    r"(?:invalid_request|context_length|maximum\s+context|authentication|invalid_api_key|"
    r"permission|forbidden|content_policy|insufficient_quota|billing|model_not_found|unsupported)",
    re.I,
)
_TRANSIENT_CODE_RE = re.compile(
    r"^(?:upstream_|server_error|internal_error|bad_gateway|service_unavailable|"
    r"gateway_timeout|overloaded|rate_limit|too_many_requests|temporarily_unavailable|"
    r"stream_error|connection_reset)",
    re.I,
)
_TRANSIENT_MESSAGE_TOKENS = (
    "upstream_http2_stream_error", "http2", "stream error", "stream closed",
    "bad gateway", "service unavailable", "gateway timeout", "overloaded",
    "rate limit", "temporarily unavailable", "internal server error", "upstream",
)
_TRANSIENT_HTTP_STATUSES = frozenset({429, 502, 503, 504})
_CODEX_RETRY_BACKOFF_SECONDS = (1.5, 3.0, 5.0)


def _is_transient_codex_result(result):
    """Identify known, terminal upstream/relay transient errors inside an HTTP 200 SSE stream.

    Never treats unknown transport drops, client/auth/context 4xx errors, or completed/cancelled
    responses as retryable. Designed strictly for same-model retries without ever switching models.
    """
    events = result.get("events") if isinstance(result, dict) else None
    if not isinstance(events, list) or not events:
        return False, ""
    last = events[-1]
    if not isinstance(last, dict):
        return False, ""
    event_type = last.get("event")
    data = last.get("data") if isinstance(last.get("data"), dict) else {}
    if event_type == "error":
        err = data.get("error") if isinstance(data.get("error"), dict) else data
        code = str(err.get("code") or err.get("type") or "").strip()
        msg = str(err.get("message") or data.get("message") or "").strip()
    elif event_type == "response.failed":
        resp = data.get("response") if isinstance(data.get("response"), dict) else {}
        err = resp.get("error") if isinstance(resp.get("error"), dict) else {}
        code = str(err.get("code") or err.get("type") or "").strip()
        msg = str(err.get("message") or "").strip()
    else:
        return False, ""
    combined = f"{code} {msg}".strip()
    if not combined or _NON_RETRYABLE_ERROR_RE.search(combined):
        return False, ""
    if code and _TRANSIENT_CODE_RE.search(code):
        return True, code
    lower_msg = msg.lower()
    if any(token in lower_msg for token in _TRANSIENT_MESSAGE_TOKENS):
        return True, code or "transient_stream_error"
    return False, ""


def _transient_http_retry_info(error):
    if not isinstance(error, transport.ProviderHttpError):
        return False, None, None
    status = getattr(error, "http_status", None) or getattr(error, "diagnostics", {}).get("httpStatus")
    if status not in _TRANSIENT_HTTP_STATUSES:
        return False, None, None
    retry_after = getattr(error, "retry_after_seconds", None)
    return True, status, retry_after


def _cancellable_backoff(seconds, cancellation):
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancellation:
            cancellation()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.25, remaining))


def _merge_usage(accumulated, current):
    for key in ("inputTokens", "outputTokens", "cachedInputTokens"):
        val = current.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            accumulated[key] = (accumulated.get(key) or 0) + val


def model_relay(payload, op, principal):
    """Contract 4.2's model_relay. Called only from pi_gateway._codex_model,
    itself only reached through pi_gateway.execute()'s existing capability
    check, nonce replay guard and per-operation model-dispatch concurrency
    fence (contract 4.1) -- this function does not re-implement any of
    that.
    """
    service.principal_for_work(op)
    model = configuration.resolve_model(op.model_id)
    if model.version != op.model_version:
        raise AiError("模型配置版本已变化，请在新环境开始", "access_denied", 403)

    # Contract 4.4: "工具类型被拒、body 字段被拒、模型条目不是 Responses" are
    # all one row of the same known-rejection table (completed + error_code;
    # the round itself becomes failed once Codex gets the 400, the session
    # stays alive). require_codex_model() and tool_policy() each only ever
    # raise the one code they are documented to raise; the inline body-shape
    # check below raises the same code the later instructions/previous-
    # response-id checks return directly. Any other AiError propagating past
    # this try is a genuinely unexpected failure and must still take the
    # normal unknown/freeze path, so the re-raise guard stays specific to
    # these three codes rather than catching AiError unconditionally.
    # (Review finding: an earlier draft called require_codex_model() before
    # this try, which let a non-Responses model entry reach
    # pi_gateway.execute()'s except block and freeze the whole session over
    # a request that never left Django -- exactly the outcome this table
    # row exists to avoid.)
    body = payload.get("body")
    try:
        require_codex_model(model)
        if not isinstance(body, dict):
            raise AiError("Codex 请求体无效", "pi_codex_body_rejected", 400)
        is_subagent = _is_subagent_request(body)
        catalog_entries = mcp_catalog(principal, op)
        tool_policy(body.get("tools", []), {entry["name"] for entry in catalog_entries})
    except AiError as error:
        if error.code not in ("pi_codex_model_unsupported", "pi_codex_tool_rejected", "pi_codex_body_rejected"):
            raise
        return _reject(error.code)

    # codex-cli 0.172.0 sends its system prompt as developer messages inside
    # `input` and omits `instructions` entirely (real request, 2026-12-07);
    # the reporting rules then become the whole `instructions`.
    instructions = body.get("instructions")
    if instructions is not None and not isinstance(instructions, str):
        return _reject("pi_codex_body_rejected")
    # These four are always a hard rejection, never a silent drop: each one
    # would either resurrect server-side state this gateway's store:false
    # contract forbids (conversation, previous_response_id), ask for a
    # fire-and-forget response this gateway's single-round bridge_request
    # cannot ever collect (background), or carry a second, competing
    # top-level prompt shape this module's `input` is already the only
    # accepted channel for (prompt) -- unlike metadata/user below, none of
    # these four is ever safe to simply strip and continue.
    if ("previous_response_id" in body or "conversation" in body
            or "prompt" in body or body.get("background") is True):
        return _reject("pi_codex_body_rejected")
    if "service_tier" in body and body["service_tier"] not in (None, "auto"):
        return _reject("pi_codex_body_rejected")
    # First-review fix (contract 4.2 step 4): the request body used to be
    # filtered by *blocklist* (reject a few named fields, pass everything
    # else through byte-for-byte). That let any field codex-cli 0.172.0
    # might start sending in a future version -- something this contract
    # never reviewed -- reach the real provider unexamined. Flipped to a
    # whitelist: a field that is neither one of this module's own
    # always-forwarded keys nor one of the two always-dropped keys
    # (metadata, user -- stripped just below, never forwarded, per the same
    # review) is now a loud, known rejection (pi_codex_body_rejected, same
    # as every other row in contract 4.4's known-rejection table) instead of
    # a silent pass-through of something nobody here has ever looked at.
    if any(key not in _BODY_WHITELIST and key not in ("metadata", "user") for key in body):
        return _reject("pi_codex_body_rejected")

    # Contract 4.2 step 4: only `model` and `stream` are ever rewritten;
    # `instructions` only ever gains the fixed reporting-rules suffix at its
    # tail (never a prefix -- that would move the prompt_cache_key-relevant
    # prefix and defeat caching, per the same contract paragraph). Every
    # other whitelisted field -- input, tools, tool_choice,
    # parallel_tool_calls, reasoning, include, prompt_cache_key,
    # client_metadata, text -- passes through byte-for-byte untouched.
    # `store` and `service_tier` are force-set rather than merely passed
    # through (first-review fix: a Codex-supplied `store:true` or an
    # unreviewed `service_tier` value must never reach the provider as-is).
    # `metadata` and `user` are dropped entirely (never forwarded), per the
    # same review: nothing here ever inspected what Codex might put in
    # either, so neither is let through at all.
    from . import pi_full_auto, pi_network
    # S4/G3 (coordinator review): Pi's own _model() appends the same
    # authorization_hint() text to its system prompt whenever network is
    # granted; Codex's main thread must get the identical rule, never a
    # second, independently-worded copy. A subagent request never does --
    # it also never sees these tool names declared at all (stripped just
    # below), so telling it it is authorized would be actively misleading.
    from .codex_reporting import instructions_for_analysis
    native_plan = any(t.get("type") == "function" and t.get("name") == "update_plan" for t in body.get("tools", []))
    analysis_hint = instructions_for_analysis(pi_selection.codex_datasets_enabled(), native_plan=native_plan, main=not is_subagent)
    network_hint = "" if is_subagent else pi_network.authorization_hint(op)
    full_auto_hint = "" if is_subagent else pi_full_auto.authorization_hint(op, principal)
    library_skill_hint = ""
    workspace_context_hint = ""
    if not is_subagent:
        op_payload = json.loads(op.payload_json or "{}")
        library_skill_ids = op_payload.get("librarySkillIds") or []
        if library_skill_ids:
            from . import report_library
            lib_version = op_payload.get("librarySkillVersion")
            lib_snapshot = report_library.snapshot(lib_version) if isinstance(lib_version, int) else report_library.snapshot()
            library_skill_hint, _ = report_library.guidance(
                str(op_payload.get("message", "")),
                {},
                catalog_entries,
                selected_ids=library_skill_ids,
                library=lib_snapshot,
            )
        from . import projects as projects_module
        workspace_context_hint = projects_module.build_agent_context_appendix(
            op, principal, is_subagent_or_reviewer=False
        )
    relayed = {key: value for key, value in body.items() if key not in ("metadata", "user")}
    relayed.update(model=model.model_name, stream=True, store=False,
                   instructions=(instructions + "\n" if instructions else "") + pi_gateway.PI_REPORTING_RULES + analysis_hint + network_hint + full_auto_hint + library_skill_hint + workspace_context_hint)
    if "tools" in relayed:
        relayed["tools"] = _strip_unused_mcp_resource_tools(relayed["tools"])
    if is_subagent:
        relayed["tools"] = _strip_network_tools(
            _strip_spawn_agent(relayed.get("tools", [])),
            catalog_entries=catalog_entries,
        )
    if "service_tier" not in relayed or relayed["service_tier"] is None:
        relayed.pop("service_tier", None)
    else:
        relayed["service_tier"] = "auto"
    max_output = relayed.get("max_output_tokens")
    if isinstance(max_output, int) and not isinstance(max_output, bool) and max_output > model.max_tokens:
        relayed["max_output_tokens"] = model.max_tokens
    from . import codex_guidance
    try:
        guidance_trace = codex_guidance.apply(op, model, relayed, subagent=is_subagent)
    except AiError as error:
        return _reject(error.code)
    passive(relayed, MAX_PROVIDER_BYTES)

    from . import pi_native
    pi_native.authorize(op, payload.get("admission"), kind="model")

    base = configuration.endpoint(model.base_url)
    from .secrets import decrypt
    key = decrypt(model.api_key_encrypted)
    # Batch 2 item 2: the gateway wire itself (contract 3.5, backend/
    # pi_runner/codex.py's bridge_request) never tells Django which Codex
    # thread a codex_model request belongs to -- but the request body it
    # carries does, in the same `client_metadata` field this module already
    # forwards untouched (contract 4.2 step 4). Real-container probe
    # (2026-12-07, containers/pi-agent/run_codex_batch2_probe.py) confirmed
    # codex-cli 0.172.0 always sets `client_metadata["x-openai-subagent"] =
    # "collab_spawn"` on every request a spawned collaborator thread makes,
    # and never sets that key on the main thread's own requests -- present
    # on every one of 6 collaborator-thread calls observed across two
    # separate spawns (1 and 4 concurrent agents), absent on every one of
    # the main thread's own calls in the same runs. is_subagent gates
    # whether this request's text deltas are echoed into Pi's own
    # verbatim-display pipe at all (contract 4.2a / this batch's own
    # decision): skipped entirely for a subagent request, because
    # piLiveText (lib/ai/pi-live-text.ts) tracks only one messageId globally
    # per operation and switches to whichever `provider_text_delta` arrived
    # last -- with up to 4 collaborator threads able to stream concurrently
    # with the main thread (contract CODEX_MAX_CONCURRENT_MODEL_DISPATCHES),
    # letting every thread echo would let a collaborator's own in-progress
    # text pre-empt the user-facing preview mid-stream. The main thread's
    # own commentary/final_answer multi-messageId case (4.2a) is unaffected:
    # this only ever suppresses a request this check identifies as a
    # collaborator's, never the main thread's.
    from .pi_cancellation import model_checks
    parent_cancel = transport._cancel_check.get()
    cancellation, watcher_scope = model_checks(op, parent_cancel)
    model_opts = options(model)
    timeout_seconds = model_opts["taskTimeoutMs"] / 1000
    # Same-model transient retry ONLY (never switches to a fallback model, preserving the
    # user's designated high-intensity model and reasoning parameters across retries).
    max_retries = max(0, min(3, int(model_opts.get("retryMaxAttempts") or 0)))
    transient_retries = 0
    prior_usage = {}
    result = None
    for attempt in range(max_retries + 1):
        msg_prefix = payload["requestId"] if attempt == 0 else f"{payload['requestId']}#r{attempt}"
        stream = RawResponsesStream(
            op, payload["requestId"],
            echo_live_text=not is_subagent,
            native_plan=native_plan,
            message_id_prefix=msg_prefix,
        )
        try:
            with transport.request_cancellation(cancellation, watcher_scope=watcher_scope), \
                    transport.request_budget(min(pi_gateway.remaining_seconds(op), timeout_seconds)):
                result = transport.bounded_sse(
                    base + "/responses", relayed, {"Authorization": "Bearer " + key},
                    timeout=timeout_seconds, collector=stream,
                )
        except transport.ProviderHttpError as http_error:
            retryable, _status, retry_after = _transient_http_retry_info(http_error)
            if not retryable or attempt >= max_retries:
                raise
            wait_seconds = (
                retry_after
                if isinstance(retry_after, (int, float)) and 1 <= retry_after <= 15
                else _CODEX_RETRY_BACKOFF_SECONDS[min(attempt, len(_CODEX_RETRY_BACKOFF_SECONDS) - 1)]
            )
            if min(pi_gateway.remaining_seconds(op), timeout_seconds) < wait_seconds + 15:
                raise
            _cancellable_backoff(wait_seconds, cancellation)
            service.principal_for_work(op)
            transient_retries += 1
            continue

        retryable_stream, _reason = _is_transient_codex_result(result)
        if retryable_stream and attempt < max_retries:
            wait_seconds = _CODEX_RETRY_BACKOFF_SECONDS[min(attempt, len(_CODEX_RETRY_BACKOFF_SECONDS) - 1)]
            if min(pi_gateway.remaining_seconds(op), timeout_seconds) >= wait_seconds + 15:
                _merge_usage(prior_usage, usage_numbers(result.get("usage")))
                _cancellable_backoff(wait_seconds, cancellation)
                service.principal_for_work(op)
                transient_retries += 1
                continue
        break
    service.principal_for(PiOperation.objects.get(pk=op.pk))

    # result["usage"] is a real usage dict for response.completed/
    # incomplete/failed (first-review fix: a failed turn can still have
    # consumed real tokens and must still be billed, codex_stream.py's own
    # comment on this). It is None for error/response.cancelled, which
    # never carry a usable `response` object with usage/id at all.
    # usage_numbers(None) and cost_exact_cents() on all-None inputs both
    # degrade to "nothing priced" rather than raising, so a turn with no
    # usable usage still produces a normal completed dispatch with an empty
    # usage_json, never a crash.
    usage = usage_numbers(result.get("usage"))
    if prior_usage:
        merged = dict(prior_usage)
        _merge_usage(merged, usage)
        usage = {**usage, **merged}
    usage_payload = dict(result.get("usage") or {})
    for key in ("inputTokens", "outputTokens", "cachedInputTokens"):
        if usage.get(key) is not None:
            usage_payload[key] = usage[key]
    if transient_retries > 0:
        usage_payload["codexTransientRetries"] = transient_retries
    if guidance_trace:
        usage_payload["codexGuidance"] = guidance_trace
    exact_cost = cost_exact_cents(model, usage)
    if exact_cost is not None:
        usage_payload["costExactCents"] = round(exact_cost, 4)
        usage_payload["priceVersion"] = price_version(model_opts["pricing"])

    return {"status": 200, "contentType": "text/event-stream", "events": result["events"]}, usage_payload, result.get("id", "")


def _catalog_page(name, arguments):
    # Only page one keeps its original starting offset with a smaller size.
    # Subsequent pages must retain the caller's pagination contract.
    if (name == "describe_system_datasets" and "dataset" not in arguments
            and type(arguments.get("page", 1)) is int and arguments.get("page", 1) == 1
            and type(arguments.get("pageSize")) is int and arguments["pageSize"] > 50):
        return {**arguments, "pageSize": 50}
    return arguments


def mcp(payload, op, principal):
    """Contract 4.3's mcp(). Called only from pi_gateway._codex_mcp, itself
    only reached through pi_gateway.execute()'s existing capability check,
    nonce replay guard and pi_native.authorize(kind="tool") admission fence
    (contract 4.1: codex_mcp authorizes the same way Pi's own `tool` kind
    does) -- this function does not re-implement any of that.

    `payload["mcp"]` is `{method, params}` -- the JSON-RPC method/params
    codex-forwarder.mjs's own tools/list and tools/call branches forward
    unwrapped (contract 4.3's "命名说明": the `id` envelope is the
    container-side forwarder's job, never seen here).
    """
    service.principal_for_work(op)
    request = payload.get("mcp")
    # Second-review fix (contract 4.4): every rejection below this point and
    # down through the "MCP 方法不支持" branch used to `raise AiError(...)`.
    # Each one is a known, well-formed refusal decided entirely in this
    # process before any business call ever left it -- exactly the same
    # "known rejection, not an unknown effect" category contract 4.4's own
    # table already puts the out-of-catalog-name case (just below) in. A
    # raised AiError here has no handler of its own: it unwinds straight
    # into pi_gateway.execute()'s except block, which cannot tell a known,
    # pre-dispatch refusal apart from a genuinely unknown provider/transport
    # failure and freezes the whole session either way (self-inflicted
    # denial of service on the very first malformed MCP request). Every one
    # of these now returns a normal completed MCP result instead, the same
    # way the out-of-catalog branch below already did and the same way
    # _reject() already keeps model_relay's own known rejections out of
    # that except block.
    if not isinstance(request, dict):
        return _mcp_method_error(), {}, ""
    method = request.get("method")
    if method == "tools/list":
        entries = mcp_catalog(principal, op)
        return {"status": 200, "contentType": "application/json", "json": {"tools": [
            {"name": entry["name"], "description": str(entry.get("description", ""))[:8000],
             "inputSchema": entry.get("inputSchema", entry.get("parameters", {"type": "object"}))}
            for entry in entries]}}, {}, ""
    if method == "tools/call":
        params = request.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return _mcp_call_error("Codex MCP 调用参数无效"), {}, ""
        name, arguments = params["name"], params.get("arguments", {})
        if not isinstance(arguments, dict):
            return _mcp_call_error("Codex MCP 调用参数无效"), {}, ""
        if name not in {entry["name"] for entry in mcp_catalog(principal, op)}:
            # A tool name outside the catalog this same call just re-derived
            # is a known, well-formed MCP refusal (contract 4.3: "返回 MCP
            # 错误结果...这是已知拒绝，不 freeze"), not an exception that
            # would unwind into pi_gateway.execute()'s unknown/freeze path --
            # Codex itself settles the tool call with an error content block
            # and the turn continues.
            return {"status": 200, "contentType": "application/json", "json": {
                "content": [{"type": "text", "text": "工具不在授权目录"}], "isError": True}}, {}, ""
        from . import pi_native
        from .policy import mutation
        # Contract 4.3: "按发起人身份、店铺选择和角色重新判断" -- re-verifies
        # the same supplied admission fence pi_gateway.execute() already
        # checked once for the whole codex_mcp dispatch, but this time
        # scoped to the actual tool name (name="" at the outer check,
        # since a codex_mcp payload carries no top-level `name` until this
        # point parses it out of `mcp.params`). A tree/mode change between
        # the outer admission check and this specific call is still caught
        # here rather than only at the next gateway round.
        #
        # First-review fix: authorize(..., lock=True) runs a PostgreSQL
        # SELECT FOR UPDATE and must execute inside a transaction. The
        # gateway view (pi_views.py) does not wrap each request in one, so
        # an un-wrapped call here raised TransactionManagementError on every
        # tools/call -- caught by execute()'s own except block as an
        # unknown result, freezing the session on every single MCP tool
        # invocation. mutation() is the same bare transaction wrapper
        # pi_gateway._tool (pi_gateway.py) already uses around its own
        # authorize(..., lock=True) calls for the identical reason.
        try:
            with mutation():
                pi_native.authorize(op, payload.get("admission"), kind="tool", name=name, lock=True)
        except AiError as error:
            # Second-review fix (contract 4.4): a permission refusal here is
            # decided entirely inside authorize() itself, before
            # _central_readonly ever calls transport.execute_tool below --
            # no business call has left this process yet, so (like the
            # out-of-catalog branch above) this is a known rejection, never
            # an unknown effect. Scoped to AiError only: PiWorkCanceled (a
            # user stop) is a subclass but must keep propagating through
            # execute()'s own cancellation handling rather than settle as a
            # tool-call error here.
            if isinstance(error, service.PiWorkCanceled):
                raise
            return _mcp_call_error(str(error)), {}, ""
        service.principal_for_work(op)
        from . import pi_browser, pi_full_auto, pi_network
        if name in pi_network.TOOLS or name in pi_browser.TOOLS:
            network_tools = pi_browser if name in pi_browser.TOOLS else pi_network
            try:
                result = network_tools.run_command(name, arguments, op, principal, payload["requestId"])
            except AiError as error:
                # Same pre_dispatch-only soft catch as pi_gateway._tool()'s
                # own pi_network branch: a rejection pi_network raised before
                # any outbound/provider call settles as a normal MCP tool
                # error; a post-dispatch failure (paid call already sent)
                # still freezes.
                if not getattr(error, "pre_dispatch", False) or isinstance(error, service.PiWorkCanceled):
                    raise
                return _mcp_call_error(str(error)), {}, ""
            from .pi_workspace import result_summary
            result = result_summary(result, 40000)
            return {"status": 200, "contentType": "application/json", "json": {
                "content": [{"type": "text", "text": canonical(result)}], "isError": False}}, {}, ""
        if name in pi_full_auto.TOOLS:
            try:
                result = pi_full_auto.run_command(name, arguments, op, principal, payload["requestId"])
            except AiError as error:
                if not getattr(error, "pre_dispatch", False) or isinstance(error, service.PiWorkCanceled):
                    raise
                return _mcp_call_error(str(error)), {}, ""
            from .pi_workspace import result_summary
            result = result_summary(result, 40000)
            is_err = result.get("ok") is False
            return {"status": 200, "contentType": "application/json", "json": {
                "content": [{"type": "text", "text": canonical(result)}], "isError": is_err}}, {}, ""
        try:
            effective = _catalog_page(name, arguments)
            result, _, _ = pi_gateway._central_readonly(name, effective, op, principal, payload["requestId"])
            if effective is not arguments and result["details"].get("ok") is True:
                result = {**result, "content": [{"type": "text", "text": canonical({
                    **json.loads(result["content"][0]["text"]),
                    "pageNotice": "目录第一页最多返回 50 条，后续请按 pageSize=50 连续翻页。"
                })}]}
        except AiError as error:
            # pre_dispatch is set only by _central_readonly itself, only on
            # the exact exceptions it raises before transport.execute_tool
            # (shop-selection fencing, argument-shape validation) -- never
            # inferred from code/status, since the same shapes are reused
            # for genuinely unknown-effect failures (e.g. "Pi 工具审计不可
            # 用") after the business call has already gone out. Anything
            # without that flag re-raises unchanged and still freezes,
            # exactly like today.
            if not getattr(error, "pre_dispatch", False) or isinstance(error, service.PiWorkCanceled):
                raise
            return _mcp_call_error(str(error)), {}, ""
        return {"status": 200, "contentType": "application/json", "json": {
            "content": result["content"], "isError": result["details"].get("ok") is False}}, {}, ""
    # codex-forwarder.mjs (containers/pi-agent/codex-forwarder.mjs) already
    # answers any method other than tools/list/tools/call itself (JSON-RPC
    # "method not found") and never forwards one here -- this branch is
    # unreachable in the real container wire path, kept only as defense in
    # depth against a forwarder change or a malformed internal retry. Same
    # reasoning as the isinstance(request, dict) check above: a completed,
    # non-freezing result rather than a raise.
    return _mcp_method_error(), {}, ""


def _mcp_call_error(text):
    """A tools/call result the real codex-forwarder.mjs route already knows
    how to relay untouched (contract 4.3's own tools/call return shape) --
    used by every pre-dispatch tools/call rejection in mcp() above so none
    of them has to duplicate this shape inline.
    """
    return {"status": 200, "contentType": "application/json", "json": {
        "content": [{"type": "text", "text": text}], "isError": True}}


def _mcp_method_error():
    """A request this module cannot even identify as tools/list or
    tools/call (malformed `mcp` field, or a method codex-forwarder.mjs
    should already have intercepted -- see its own call site above).
    Contract 4.3's own return shape is only ever defined for tools/list and
    tools/call; this has no tool-call content of its own to report, so it
    reports the same plain error-code JSON model_relay's _reject() already
    uses for its own pre-dispatch rejections instead of inventing a second
    shape for the one other kind of known, pre-dispatch MCP refusal.
    """
    return {"status": 200, "contentType": "application/json", "json": {"error": "pi_codex_mcp_method"}}
