"""Bounded per-key single-flight process cache for read-only customer-service queries.

HTTP responses remain `Cache-Control: no-store`. Entries are strictly scoped by
database identity, write authority epoch, principal identity/role/scope,
canonical query options, domain revision, and Shanghai local date. Uncommitted
transactions always bypass the cache.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
from threading import Event, Lock, get_ident
from time import perf_counter as monotonic

from django.conf import settings
from django.db import connection
from django.utils import timezone

from .errors import CustomerServiceApiError
from .revisions import revision_value


class _InflightSlot:
    __slots__ = ("owner_thread", "event", "encoded", "error")

    def __init__(self, owner_thread: int):
        self.owner_thread = owner_thread
        self.event = Event()
        self.encoded: bytes | None = None
        self.error: BaseException | None = None


class CustomerServiceReadCache:
    def __init__(
        self,
        *,
        capacity: int = 32,
        maximum_bytes: int = 16 * 1024 * 1024,
        ttl: float = 300.0,
        wait_timeout: float = 10.0,
    ):
        self.lock = Lock()
        self.entries: OrderedDict[object, tuple[float, int, bytes]] = OrderedDict()
        self.capacity = capacity
        self.maximum_bytes = maximum_bytes
        self.ttl = ttl
        self.wait_timeout = wait_timeout
        self.bytes = 0
        self._inflight: dict[object, _InflightSlot] = {}

    def clear(self) -> None:
        with self.lock:
            self.entries.clear()
            self.bytes = 0
            self._inflight.clear()

    def _evict_expired_locked(self, now: float) -> None:
        for old_key in list(self.entries):
            if self.entries[old_key][0] <= now:
                self.bytes -= self.entries.pop(old_key)[1]

    def read(self, key, loader, validate):
        deadline = monotonic() + self.wait_timeout
        current_thread = get_ident()

        while True:
            slot: _InflightSlot | None = None
            is_leader = False
            hit_encoded: bytes | None = None

            with self.lock:
                now = monotonic()
                self._evict_expired_locked(now)
                entry = self.entries.get(key)
                if entry is not None:
                    hit_encoded = entry[2]
                    self.entries.move_to_end(key)
                else:
                    existing = self._inflight.get(key)
                    if existing is not None:
                        slot = None if existing.owner_thread == current_thread else existing
                    else:
                        slot = _InflightSlot(current_thread)
                        self._inflight[key] = slot
                        is_leader = True

            if hit_encoded is not None:
                validate()
                return json.loads(hit_encoded)

            if slot is None:
                value = loader()
                validate()
                return value

            if is_leader:
                try:
                    value = loader()
                    validate()
                    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
                    size = len(encoded)
                    with self.lock:
                        now = monotonic()
                        self._evict_expired_locked(now)
                        if size <= self.maximum_bytes:
                            while self.entries and (
                                len(self.entries) >= self.capacity
                                or self.bytes + size > self.maximum_bytes
                            ):
                                _, old = self.entries.popitem(last=False)
                                self.bytes -= old[1]
                            self.entries[key] = (now + self.ttl, size, encoded)
                            self.bytes += size
                        slot.encoded = encoded
                        if self._inflight.get(key) is slot:
                            self._inflight.pop(key, None)
                        slot.event.set()
                    return value
                except BaseException as exc:
                    with self.lock:
                        slot.error = exc
                        if self._inflight.get(key) is slot:
                            self._inflight.pop(key, None)
                        slot.event.set()
                    raise

            remaining = deadline - monotonic()
            if remaining <= 0 or not slot.event.wait(timeout=remaining):
                raise CustomerServiceApiError("客服会话查询正在更新，请稍后重试", code="service_unavailable", status=503)
            if slot.encoded is not None:
                validate()
                return json.loads(slot.encoded)
            if slot.error is not None:
                raise slot.error


cache = CustomerServiceReadCache()


def _db_identity() -> tuple[str, ...]:
    db = connection.settings_dict
    return tuple(str(db.get(k, "")) for k in ("ENGINE", "HOST", "PORT", "NAME", "USER"))


def can_use_cache(principal) -> bool:
    return principal is not None and not connection.in_atomic_block and connection.get_autocommit()


def cached_customer_service_read(kind: str, principal, scope_payload: object, loader) -> tuple[dict[str, object], str]:
    if not can_use_cache(principal):
        for _attempt in range(2):
            before = revision_value()
            payload = loader()
            after = revision_value()
            if before == after:
                return payload, after
        raise CustomerServiceApiError("客服数据版本持续变化，请稍后重试", code="service_unavailable", status=503)

    scope_digest = hashlib.sha256(
        json.dumps(scope_payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    perm_digest = hashlib.sha256(
        json.dumps(principal.scope, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    authority = str(getattr(settings, "CUSTOMER_SERVICE_WRITE_AUTHORITY_EPOCH", ""))

    for _attempt in range(2):
        before = revision_value()
        key = (
            kind,
            _db_identity(),
            authority,
            principal.email,
            principal.role,
            perm_digest,
            scope_digest,
            before,
            timezone.localdate().isoformat(),
        )

        def _validate():
            if revision_value() != before:
                raise _RevisionMoved()

        try:
            payload = cache.read(key, loader, _validate)
            return payload, before
        except _RevisionMoved:
            continue

    raise CustomerServiceApiError("客服数据版本持续变化，请稍后重试", code="service_unavailable", status=503)


class _RevisionMoved(Exception):
    pass
