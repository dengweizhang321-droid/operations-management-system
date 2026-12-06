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

from .model_capabilities import MAX_PROVIDER_BYTES, MAX_REPLY_CHARACTERS
from .pi_public_text import PublicText
from .policy import AiError
from .provider_contract import InvalidProviderResponse

_TERMINAL_TYPES = {"response.completed", "response.incomplete", "response.failed", "error", "response.cancelled"}


def _invalid(reason):
    return InvalidProviderResponse(reason, stage="stream", protocol="openai_responses", mode="sse")


class RawResponsesStream:
    def __init__(self, operation, request_id):
        self.operation = operation
        self.request_id = request_id
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.buffer = ""
        self.done = False
        self.events = []
        self.result = None
        self.text_count = 0
        # output_index -> PublicText, created lazily on output_item.added for
        # a message item (contract 4.2a). Never created for any other item
        # type (reasoning, function_call, ...) -- those never carry a
        # user-visible delta in this protocol.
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
            # through untouched; finish() below reads self.result (set only
            # for completed/incomplete, since failed/error/cancelled never
            # have a usable `response` object to extract usage/id from) and
            # the caller (pi_codex.model_relay) returns whichever outcome
            # this was without raising.
            if kind in ("response.completed", "response.incomplete"):
                self.result = event.get("response") if isinstance(event.get("response"), dict) else {}
            self.done = True

    def _added(self, event):
        item = event.get("item")
        index = event.get("output_index")
        if isinstance(item, dict) and item.get("type") == "message" and isinstance(index, int):
            message_id = self.request_id + ":" + str(index)
            self.public[index] = PublicText(self.operation, message_id)
            self._fragments[index] = []

    def _delta(self, event):
        index = event.get("output_index")
        delta = event.get("delta")
        if not isinstance(delta, str):
            raise _invalid("responses_delta_shape")
        if not isinstance(index, int) or index not in self.public:
            raise _invalid("responses_delta_without_item")
        self.text_count += len(delta)
        if self.text_count > MAX_REPLY_CHARACTERS:
            raise AiError("模型回复超过系统消息上限", "response_too_large", 503)
        if delta:
            self.public[index].append(delta)
            self._fragments[index].append(delta)

    def _item_done(self, event):
        item = event.get("item")
        index = event.get("output_index")
        if not isinstance(item, dict) or item.get("type") != "message" or not isinstance(index, int):
            return
        if index not in self.public:
            # A message item that never emitted a single delta (e.g. an
            # empty or whitespace-only answer) still needs its PublicText
            # created and closed so record_runner_answer() has a
            # provider_text_end to bind against later -- contract 4.2a never
            # says deltas are mandatory, only that *added* creates the
            # PublicText.
            message_id = self.request_id + ":" + str(index)
            self.public[index] = PublicText(self.operation, message_id)
            self._fragments[index] = []
        final = "".join(self._fragments.pop(index, []))
        self.public.pop(index).flush(finished=True, final=final)

    def finish(self):
        self.decoder.decode(b"", final=True)
        if not self.done:
            raise _invalid("sse_terminal_order")
        return {"events": self.events, "usage": self.result.get("usage") if self.result else None,
                "id": self.result.get("id", "") if self.result else ""}
