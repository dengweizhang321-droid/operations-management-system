"""Django-side half of codex-bridge-v1's gateway kinds (contract section four, step 4a).

This module only ever runs inside pi_gateway.execute()'s dispatch table (see
pi_gateway._codex_model), reached by the exact same capability-token path
every Pi `model`/`tool` request already goes through
(pi_gateway.capability()). It never opens its own HTTP route and never talks
to the Runner directly -- the wire shape in and out is the one
backend/pi_runner/codex.py's CodexSession.bridge_request already builds
(contract 3.5) and already expects back.

Scope for this step (4a, per the construction contract): the model-channel
parts of 4.1, the codex_model Responses entry point (4.2), verbatim-text
echo (4.2a), and the codex_model-related rows of 4.4's unknown/known-
rejection table. The MCP entry point (kind=codex_mcp, contract 4.3) is left
to step 4b -- mcp() does not exist yet, and tool_policy's namespace catalog
argument is accepted here only as an injected parameter (contract's own
instruction for this step), not computed from the real tool catalog.
"""
from . import configuration, pi_gateway, transport
from . import pi_service as service
from .codex_stream import RawResponsesStream
from .model_capabilities import MAX_PROVIDER_BYTES, cost_exact_cents, options, price_version, usage_numbers
from .pi_models import PiOperation
from .policy import AiError, passive

# contract 4.2's tool_policy whitelist: the seven function tools Codex
# 0.172.0's own exec runtime always offers (containers/pi-agent/codex-
# config.toml's model never sees anything else as a bare function), plus the
# three MCP-resource-primitive functions the real probe confirmed Codex
# emits even with no MCP server configured (contract 2.3 step 5's "尽管
# ... 从未出现 MCP 业务工具" paragraph; those three are not business tools,
# they're Codex's own generic "list/read an MCP resource" primitives and
# are offered independently of which MCP servers are configured).
CODEX_BUILTIN_TOOLS = {
    "exec_command", "write_stdin", "request_user_input", "view_image",
    "get_goal", "create_goal", "update_goal",
    "list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource",
}

CODEX_MCP_NAMESPACE = "mcp__teruisi"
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


def tool_policy(tools, mcp_catalog):
    """Contract 4.2's tool_policy. `mcp_catalog` is a set of raw MCP tool
    names (no `mcp__teruisi__` prefix -- contract 4.3's own naming note:
    Codex's `function_call` carries the raw name plus a separate
    `namespace` field, never a prefixed name) that the namespace's inner
    function list is checked against. Building that set from the real
    catalog is step 4.3/4b's job (mcp()); model_relay() below computes a
    same-shaped placeholder from the one piece of 4.3 that already exists
    today (pi_gateway.catalog()) without implementing 4.3's own exclusion
    list or pi_selection filtering, so passing a looser-than-final set here
    is a safe placeholder: a tool name not actually reachable at call time
    still has to clear mcp()'s own catalog check (left to 4b) before it can
    run, so widening this particular check back then narrowing it later
    fixes a vocabulary question, not a reachable ability.

    Returns None. Raises AiError (pi_codex_tool_rejected, 403) on any
    rejection -- model_relay() catches that itself and turns it into
    _reject(), per contract 4.4's completed/known-rejection row.
    """
    if not isinstance(tools, list) or len(tools) > MAX_CODEX_TOOLS:
        raise AiError("Codex 工具目录无效", "pi_codex_tool_rejected", 403)
    namespace_seen = False
    for item in tools:
        if not isinstance(item, dict) or item.get("type") not in {"function", "namespace"}:
            raise AiError("Codex 工具类型不被允许", "pi_codex_tool_rejected", 403)
        if item["type"] == "function":
            if item.get("name") not in CODEX_BUILTIN_TOOLS:
                raise AiError("Codex 内置工具不在白名单", "pi_codex_tool_rejected", 403)
            continue
        # type == "namespace": only exactly one, and only the teruisi MCP
        # namespace (contract 4.2's "其它 namespace 一律拒绝，包括
        # multi_agent_v1" -- this is the second, Django-side line of
        # defense behind config.toml's own `features.multi_agent=false`
        # and `--disable multi_agent`, contract 2.3/7.1).
        if namespace_seen or item.get("name") != CODEX_MCP_NAMESPACE:
            raise AiError("Codex 命名空间工具不被允许", "pi_codex_tool_rejected", 403)
        namespace_seen = True
        inner = item.get("tools")
        if not isinstance(inner, list) or not inner:
            raise AiError("Codex 命名空间工具结构无效", "pi_codex_tool_rejected", 403)
        for entry in inner:
            if (not isinstance(entry, dict) or entry.get("type") != "function"
                    or entry.get("name") not in mcp_catalog):
                raise AiError("Codex 命名空间内层工具不在授权目录", "pi_codex_tool_rejected", 403)


def _placeholder_mcp_catalog(principal):
    """Step 4a's stand-in for contract 4.3's real catalog (left to 4b).

    Reuses pi_gateway.catalog() exactly the way contract 4.3's own mcp()
    will (`catalog(principal)`, no operation -- so no pi_native/pi_business
    tools ever enter this set either). Does not yet apply 4.3's
    CODEX_MCP_EXCLUDED or pi_selection.filter_catalog narrowing: those are
    4.3's own job. A tool name allowed here that 4.3's eventual mcp() still
    excludes only means tool_policy let the *name* appear in a Codex
    request; actually invoking it will still be refused by mcp() itself
    (left to 4b), so this placeholder cannot grant an ability 4.3 would not
    also have to approve.
    """
    _, readonly = pi_gateway.catalog(principal)
    return {item["name"] for item in readonly}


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
        tool_policy(body.get("tools", []), _placeholder_mcp_catalog(principal))
    except AiError as error:
        if error.code not in ("pi_codex_model_unsupported", "pi_codex_tool_rejected", "pi_codex_body_rejected"):
            raise
        return _reject(error.code)

    instructions = body.get("instructions")
    if not isinstance(instructions, str):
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
    relayed = {key: value for key, value in body.items() if key not in ("metadata", "user")}
    relayed.update(model=model.model_name, stream=True, store=False,
                   instructions=instructions + "\n" + pi_gateway.PI_REPORTING_RULES)
    if "service_tier" not in relayed or relayed["service_tier"] is None:
        relayed.pop("service_tier", None)
    else:
        relayed["service_tier"] = "auto"
    max_output = relayed.get("max_output_tokens")
    if isinstance(max_output, int) and not isinstance(max_output, bool) and max_output > model.max_tokens:
        relayed["max_output_tokens"] = model.max_tokens
    passive(relayed, MAX_PROVIDER_BYTES)

    from . import pi_native
    pi_native.authorize(op, payload.get("admission"), kind="model")

    base = configuration.endpoint(model.base_url)
    from .secrets import decrypt
    key = decrypt(model.api_key_encrypted)
    stream = RawResponsesStream(op, payload["requestId"])

    from .pi_cancellation import model_checks
    parent_cancel = transport._cancel_check.get()
    cancellation, watcher_scope = model_checks(op, parent_cancel)
    with transport.request_cancellation(cancellation, watcher_scope=watcher_scope), \
            transport.request_budget(min(pi_gateway.remaining_seconds(op), options(model)["taskTimeoutMs"] / 1000)):
        result = transport.bounded_sse(base + "/responses", relayed, {"Authorization": "Bearer " + key},
                                        timeout=options(model)["taskTimeoutMs"] / 1000, collector=stream)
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
    usage_payload = dict(result.get("usage") or {})
    exact_cost = cost_exact_cents(model, usage)
    if exact_cost is not None:
        usage_payload["costExactCents"] = round(exact_cost, 4)
        usage_payload["priceVersion"] = price_version(options(model)["pricing"])

    return {"status": 200, "contentType": "text/event-stream", "events": result["events"]}, usage_payload, result.get("id", "")
