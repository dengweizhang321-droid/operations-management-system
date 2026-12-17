"""Raw Responses SSE passthrough collector for Codex (contract 4.2/4.2a).

RawResponsesStream speaks the same feed()/finish() interface
transport.bounded_sse()/_request_json() already drive ProviderStream with
(transport.py's `stream_collector.feed(part)` / `.done` / `.finish()`), but
it never normalizes into Pi's internal message shape -- Codex gets back the
exact SSE events it would have gotten from the real provider directly
(contract 4.2 step 6), with text deltas additionally echoed, in parallel,
into Pi's own verbatim-display pipe (pi_public_text.PublicText) so the page
shows them as they arrive (contract 4.2a) without Codex itself waiting any
longer for them.
"""
import codecs
import json
import re
from time import monotonic
from threading import BoundedSemaphore, Lock

from .model_capabilities import MAX_PROVIDER_BYTES, MAX_REPLY_CHARACTERS
from .pi_public_text import PublicText, public_operation, public_phase
from .policy import AiError
from .provider_contract import InvalidProviderResponse

_TERMINAL_TYPES = {"response.completed", "response.incomplete", "response.failed", "error", "response.cancelled"}


def _invalid(reason):
    return InvalidProviderResponse(reason, stage="stream", protocol="openai_responses", mode="sse")


def public_plan(item):
    """Whitelist just the main agent's public checklist, never arbitrary tool arguments."""
    if (not isinstance(item, dict) or item.get("type") != "function_call"
            or item.get("name") != "update_plan" or item.get("namespace") not in (None, "", "functions")
            or item.get("status") not in (None, "completed")):
        return
    raw = item.get("arguments")
    if not isinstance(raw, str) or len(raw) > 32768:
        return
    try:
        args = json.loads(raw)
    except (ValueError, RecursionError):
        return
    plan = args.get("plan") if isinstance(args, dict) else None
    if not isinstance(plan, list) or not 1 <= len(plan) <= 32:
        return
    steps = []
    for row in plan:
        if not isinstance(row, dict) or row.get("status") not in ("pending", "in_progress", "completed"):
            return
        step = row.get("step")
        if (not isinstance(step, str) or not step.strip() or len(step) > 240
                or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]", step)):
            return
        steps.append({"step": step.strip(), "status": row["status"]})
    if sum(s["status"] == "in_progress" for s in steps) <= 1:
        return steps


class RawResponsesStream:
    def __init__(self, operation, request_id, echo_live_text=True, native_plan=False, *, message_id_prefix=None):
        self.operation = operation
        self.request_id = request_id
        self.message_id_prefix = message_id_prefix or request_id
        # Batch 2 item 2 (pi_codex.model_relay's own comment at its call
        # site has the real-container evidence): False for a request this
        # module's caller has identified as a spawned Codex collaborator
        # thread's own model call, never for the main thread. When False,
        # _added()/_delta()/_item_done()/finish() below never construct or
        # touch a PublicText at all -- this stream still collects and
        # returns every raw SSE event for Codex itself untouched (contract
        # 4.2 step 6's "原始事件照常全部收录，交回 Codex" is unaffected),
        # only the verbatim-display echo into Pi's own event table
        # (contract 4.2a) is skipped. Pi's own ProviderStream/PublicText
        # path for the `model` kind is never constructed through this
        # class at all and is completely unaffected either way.
        self.echo_live_text = echo_live_text
        self.native_plan = native_plan
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.buffer = ""
        self.done = False
        self.events = []
        self.result = None
        self.text_count = 0
        # output_index -> PublicText, created lazily on output_item.added for
        # a message item (contract 4.2a). Never created for any other item
        # type (reasoning, function_call, ...) -- those never carry a
        # user-visible delta in this protocol. Stays empty for the whole
        # stream when echo_live_text is False.
        self.public = {}
        # output_index -> list[str] of output_text fragments seen so far,
        # used only to build `final` for that item's PublicText.flush() once
        # output_item.done arrives (contract 4.2a: "把该项所有 output_text
        # 片段拼成 final").
        self._fragments = {}

    def feed(self, chunk):
        self.buffer += self.decoder.decode(chunk)
        while not self.done:
            boundary = re.search(r"\r?\n\r?\n", self.buffer)
            if not boundary:
                break
            block = self.buffer[:boundary.start()]
            if len(block.encode()) > MAX_PROVIDER_BYTES:
                raise _invalid("sse_event_size")
            self.buffer = self.buffer[boundary.end():]
            data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
            if not data or data == "[DONE]":
                continue
            try:
                event = json.loads(data)
            except (ValueError, RecursionError) as error:
                raise _invalid("sse_event_json") from error
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise _invalid("sse_event_json")
            self._apply(event)
        limit = MAX_PROVIDER_BYTES
        if len(self.buffer.encode()) > limit:
            raise _invalid("sse_event_size")

    def _apply(self, event):
        kind = event["type"]
        self.events.append({"event": kind, "data": event})
        if kind == "response.output_item.added":
            self._added(event)
        elif kind in ("response.output_text.delta", "response.refusal.delta"):
            self._delta(event)
        elif kind == "response.output_item.done":
            self._item_done(event)
        if kind in _TERMINAL_TYPES:
            # A known terminal event (contract 4.2: response.completed,
            # response.incomplete -- but also response.failed/error/
            # response.cancelled, which are *known* provider-reported
            # outcomes, not a transport-level unknown -- contract 4.4
            # explicitly keeps these out of the unknown path and hands them
            # back to Codex as-is, "原样收录"/"原样返回" in both 4.2 and
            # 4.4's own wording) ends the SSE read here. The raw event list
            # already collected above (self.events) carries this event
            # through untouched; finish() below reads self.result to extract
            # usage/id.
            #
            # First-review fix: response.failed can still carry a real
            # `response.usage` (tokens were actually generated -- e.g. the
            # provider ran the model and only failed afterward, such as a
            # post-hoc content-policy failure) and that usage must still be
            # billed; this used to only ever populate self.result for
            # completed/incomplete, silently discarding any usage a failed
            # turn had already incurred. error/response.cancelled are left
            # out of this: a transport-level `error` event has no defined
            # `response` object at all in the Responses SSE shape, and a
            # user-/client-initiated cancellation is not something this
            # gateway's own cancellation path (pi_cancellation, enforced
            # before the HTTP call is even made) ever lets the provider
            # charge for.
            if kind in ("response.completed", "response.incomplete", "response.failed"):
                self.result = event.get("response") if isinstance(event.get("response"), dict) else {}
            if self.native_plan and self.echo_live_text and kind == "response.completed":
                self._publish_plan()
            self.done = True

    def _publish_plan(self):
        # Some providers only include the final items in response.completed.
        # Publish at most one snapshot per successful dispatch, never deltas.
        from . import pi_service
        output = self.result.get("output")
        candidates = reversed(output) if isinstance(output, list) else ()
        for source in (candidates, (e["data"].get("item") for e in reversed(self.events)
                                    if e["event"] == "response.output_item.done")):
            for item in source:
                if steps := public_plan(item):
                    with public_operation(self.operation) as (session, op):
                        pi_service.event(session, "task_plan", {"steps": steps}, op)
                    return

    def _added(self, event):
        item = event.get("item")
        index = event.get("output_index")
        if not (isinstance(item, dict) and item.get("type") == "message" and isinstance(index, int)):
            return
        if not self.echo_live_text:
            return
        if index in self.public:
            # First-review fix (contract 7.16's event-order-anomaly
            # handling): a second response.output_item.added for an
            # output_index that already has an open PublicText is not a
            # shape this protocol defines -- silently overwriting self.
            # public[index] would orphan the first PublicText mid-flight
            # (whatever it had already flushed stays on the page forever,
            # unclosed, bound to a messageId finish() would never touch
            # again) and would also discard any fragments already
            # collected for it. Treated the same way every other
            # out-of-order/malformed shape in this collector is treated:
            # unknown, not a guess at which of the two items should win.
            raise _invalid("responses_duplicate_output_item")
        message_id = self.message_id_prefix + ":" + str(index)
        self.public[index] = PublicText(self.operation, message_id)
        if "phase" in item:
            self.public[index].phase = public_phase(item["phase"])
        self._fragments[index] = []

    def _delta(self, event):
        index = event.get("output_index")
        delta = event.get("delta")
        if not isinstance(delta, str):
            raise _invalid("responses_delta_shape")
        self.text_count += len(delta)
        if self.text_count > MAX_REPLY_CHARACTERS:
            raise AiError("模型回复超过系统消息上限", "response_too_large", 503)
        if not self.echo_live_text:
            # No PublicText is ever created when not echoing (_added()
            # returns before creating one) -- the shape/order validation
            # this would otherwise do against self.public does not apply;
            # the raw event is still collected in self.events by _apply()
            # regardless, so Codex itself still gets it untouched.
            return
        if not isinstance(index, int) or index not in self.public:
            raise _invalid("responses_delta_without_item")
        if delta:
            self.public[index].append(delta)
            self._fragments[index].append(delta)

    def _item_done(self, event):
        item = event.get("item")
        index = event.get("output_index")
        if not isinstance(item, dict) or item.get("type") != "message" or not isinstance(index, int):
            return
        if not self.echo_live_text:
            return
        if index not in self.public:
            # A message item that never emitted a single delta (e.g. an
            # empty or whitespace-only answer) still needs its PublicText
            # created and closed so record_runner_answer() has a
            # provider_text_end to bind against later -- contract 4.2a never
            # says deltas are mandatory, only that *added* creates the
            # PublicText.
            message_id = self.message_id_prefix + ":" + str(index)
            self.public[index] = PublicText(self.operation, message_id)
            self._fragments[index] = []
        final = "".join(self._fragments.pop(index, []))
        public = self.public.pop(index)
        if "phase" in item:
            end_phase = public_phase(item["phase"])
            public.phase = end_phase if public.phase in (None, end_phase) else "unclassified"
        public.flush(finished=True, final=final)

    def finish(self):
        self.decoder.decode(b"", final=True)
        if not self.done:
            raise _invalid("sse_terminal_order")
        # First-review fix: a terminal event does not guarantee every open
        # message item already received its own response.output_item.done
        # (e.g. response.failed/error/response.cancelled can cut the stream
        # short mid-item, and even response.completed is not contractually
        # required to close every item it opened). Any PublicText still
        # open at this point must still be flushed and closed here --
        # otherwise its last batch of already-echoed text would never get
        # a matching provider_text_end, and record_runner_answer() would
        # have nothing to bind the eventual assistant_message to (contract
        # 4.2a's whole point). Iterates a fixed snapshot of the indices
        # (not self.public directly) because each flush() pops its own
        # entry out of self.public as it finishes.
        for index in sorted(self.public):
            final = "".join(self._fragments.pop(index, []))
            self.public.pop(index).flush(finished=True, final=final)
        return {"events": self.events, "usage": self.result.get("usage") if self.result else None,
                "id": self.result.get("id", "") if self.result else ""}


# The Mac stack runs one AI writer. Each reservation is ephemeral, bounded and
# owned by that process. A crash must never leave durable subscriptions behind.

_event_reads = BoundedSemaphore(3)
_lease_lock = Lock()
_leases = {}


def events(session_id, params, principal):
    from . import pi_service
    if "streamKey" not in params:
        return pi_service.events(session_id, params, principal)
    query = dict(params)
    token = query.pop("streamKey")
    if not re.fullmatch(r"[0-9a-f-]{36}", token):
        raise AiError("订阅参数无效")
    owner = (principal.email, session_id)
    busy = AiError("实时订阅繁忙，请稍后刷新", "rate_limited", 429)
    if not _event_reads.acquire(blocking=False):
        raise busy
    try:
        now = monotonic()
        with _lease_lock:
            for key, (_, expires) in list(_leases.items()):
                if expires <= now:
                    del _leases[key]
            if owner not in _leases and len(_leases) >= 8:
                raise busy
            # Only this tab can renew a live subscription across Worker segments.
            if owner in _leases and _leases[owner][0] != token:
                raise busy
            _leases[owner] = (token, now + 2)
        try:
            page = pi_service.events(session_id, query, principal)
            session = page["session"]
            if session["engine"] != "codex" or session["status"] in {"frozen", "revoked"}:
                raise AiError("会话已失效", "access_denied", 403)
            if session["activeOperationId"] or page["hasMore"]:
                return page
        except Exception:
            _release_lease(owner, token)
            raise
        _release_lease(owner, token)
        return page
    finally:
        _event_reads.release()


def _release_lease(owner, token):
    with _lease_lock:
        if _leases.get(owner, (None,))[0] == token:
            del _leases[owner]
