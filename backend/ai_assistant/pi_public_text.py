"""Persist only public text deltas for a foreground Pi model dispatch."""
from contextlib import contextmanager
import json
from time import monotonic

from . import pi_service
from .pi_models import PiEvent, PiOperation, PiSession
from .policy import AiError, digest, mutation


def public_phase(value):
    # Missing phase is a legacy answer. An explicit unknown phase must
    # never fall back to treating the last such message as a conclusion.
    return value if value in ("commentary", "partial_answer", "final_answer") else "unclassified"


@contextmanager
def public_operation(operation):
    try:
        principal = pi_service.principal_for_work(operation)
    except pi_service.PiWorkCanceled as error:
        raise AiError("Pi 已停止，已派发的模型请求禁止重发", "pi_canceled_during_dispatch", 503) from error
    with mutation(principal):
        op = PiOperation.objects.select_for_update().get(pk=operation.pk)
        session = PiSession.objects.select_for_update().get(pk=op.session_id)
        if op.cancel_requested or op.status != "running":
            raise AiError("Pi 已停止，已派发的模型请求禁止重发", "pi_canceled_during_dispatch", 503)
        if (session.active_operation_id, session.epoch, session.generation) != (op.id, op.epoch, op.generation):
            raise AiError("Pi 公开输出已离开原任务", "access_denied", 403)
        yield session, op


class PublicText:
    def __init__(self, operation, message_id):
        self.operation = operation
        self.message_id = message_id
        self.pending = []
        self.size = 0
        self.phase = None
        self.offset = 0
        self.last_write = 0.0

    def append(self, delta):
        self.pending.append(delta)
        self.size += len(delta)
        if self.size >= 4096 or monotonic() - self.last_write >= 0.25:
            self.flush()

    def flush(self, *, finished=False, final=""):
        if not self.pending and not finished:
            return
        text = "".join(self.pending)
        with public_operation(self.operation) as (session, op):
            stage = {"phase": self.phase} if self.phase else {}
            if text:
                pi_service.event(session, "provider_text_delta", {
                    "messageId": self.message_id, "offset": self.offset, "text": text, **stage}, op)
            if finished:
                pi_service.event(session, "provider_text_end", {"messageId": self.message_id, "finalDigest": digest(final), **stage}, op)
        self.pending.clear()
        self.size = 0
        self.offset += len(text.encode("utf-16-le")) // 2
        self.last_write = monotonic()


def record_runner_answer(session, operation, text, *, runner_phase=None):
    # The Runner emits its final public message only after the gateway call
    # returns. Rounds can overlap in the event feed. Bind equal finals FIFO.
    fingerprint = digest(text)
    marker = '"finalDigest":"' + fingerprint + '"'
    events = PiEvent.objects.filter(operation=operation, data_json__contains=marker)
    used = {json.loads(data)["messageId"] for data in events.filter(event_type="assistant_message")
            .values_list("data_json", flat=True)}
    fields = {"text": text}
    for data in events.filter(event_type="provider_text_end").order_by("event_seq").values_list("data_json", flat=True):
        end = json.loads(data)
        message_id = end["messageId"]
        if message_id not in used:
            fields.update(messageId=message_id, finalDigest=fingerprint)
            # A mismatched or unbound phase must never manufacture a conclusion.
            if "phase" in end:
                phase = public_phase(end["phase"])
                fields["phase"] = phase if runner_phase in (None, phase) else "unclassified"
            elif runner_phase is not None:
                fields["phase"] = public_phase(runner_phase)
            break
    # An unbound public progress note can be displayed. Never promote an
    # unmatched message to a final answer from a Runner label alone.
    if "messageId" not in fields and runner_phase is not None:
        fields["phase"] = "commentary" if runner_phase == "commentary" else "unclassified"
    pi_service.event(session, "assistant_message", fields, operation)
