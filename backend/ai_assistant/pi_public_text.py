"""Persist only public text deltas for a foreground Pi model dispatch."""
import json
from time import monotonic

from . import pi_service
from .pi_models import PiEvent, PiOperation, PiSession
from .policy import AiError, digest, mutation


def public_phase(value):
    return value if value in ("commentary", "partial_answer", "final_answer") else None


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
        try:
            principal = pi_service.principal_for_work(self.operation)
        except pi_service.PiWorkCanceled as error:
            raise AiError("Pi 已停止，已派发的模型请求禁止重发", "pi_canceled_during_dispatch", 503) from error
        with mutation(principal):
            op = PiOperation.objects.select_for_update().get(pk=self.operation.pk)
            session = PiSession.objects.select_for_update().get(pk=op.session_id)
            if op.cancel_requested or op.status != "running":
                raise AiError("Pi 已停止，已派发的模型请求禁止重发", "pi_canceled_during_dispatch", 503)
            if (session.active_operation_id, session.epoch, session.generation) != (op.id, op.epoch, op.generation):
                raise AiError("Pi 公开输出已离开原任务", "access_denied", 403)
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


def record_runner_answer(session, operation, text, phase=None, message_id=None):
    # The Runner emits its final public message only after the gateway call
    # returns. Rounds can overlap in the event feed. Bind equal finals FIFO.
    fingerprint = digest(text)
    marker = '"finalDigest":"' + fingerprint + '"'
    events = PiEvent.objects.filter(operation=operation, data_json__contains=marker)
    used = {json.loads(data)["messageId"] for data in events.filter(event_type="assistant_message")
            .values_list("data_json", flat=True)}
    fields = {"text": text}
    if isinstance(message_id, str) and 0 < len(message_id) <= 160 and message_id.isascii() and message_id.isprintable():
        fields["runnerMessageId"] = message_id
    for data in events.filter(event_type="provider_text_end").order_by("event_seq").values_list("data_json", flat=True):
        end = json.loads(data)
        message_id = end["messageId"]
        if message_id not in used:
            fields.update(messageId=message_id, finalDigest=fingerprint)
            # A mismatched or unbound phase must never manufacture a conclusion.
            provider_phase = public_phase(end.get("phase"))
            stage = provider_phase or public_phase(phase)
            if stage and (not phase or phase == stage):
                fields["phase"] = stage
            break
    pi_service.event(session, "assistant_message", fields, operation)
