"""Bounded per-key single-flight process cache for read-only netshop insights.

HTTP responses remain `Cache-Control: no-store`. Entries are strictly scoped by
database identity, write authority epoch, principal identity/role/scope,
canonical query scope, source revision, and Shanghai local date. Uncommitted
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

from .errors import NetshopApiError


class _InflightSlot:
    __slots__ = ("owner_thread", "event", "encoded", "error")

    def __init__(self, owner_thread: int):
        self.owner_thread = owner_thread
        self.event = Event()
        self.encoded: bytes | None = None
        self.error: BaseException | None = None


class NetshopReadCache:
    def __init__(self, *, capacity: int = 64, maximum_bytes: int = 32 * 1024 * 1024, ttl: float = 900.0, wait_timeout: float = 15.0):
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
                raise NetshopApiError("网店公共聚合正在更新，请稍后重试", code="source_not_ready", status=503)
            if slot.encoded is not None:
                validate()
                return json.loads(slot.encoded)
            if slot.error is not None:
                raise slot.error


cache = NetshopReadCache()


def _db_identity() -> tuple[str, ...]:
    db = connection.settings_dict
    return tuple(str(db.get(k, "")) for k in ("ENGINE", "HOST", "PORT", "NAME", "USER"))


def _authority_epochs() -> tuple[str, ...]:
    return tuple(
        str(getattr(settings, k, ""))
        for k in ("NETSHOP_WRITE_AUTHORITY_EPOCH", "SALES_WRITE_AUTHORITY_EPOCH", "FINANCE_WRITE_AUTHORITY_EPOCH")
    )


def can_use_cache(principal) -> bool:
    return principal is not None and not connection.in_atomic_block and connection.get_autocommit()


def cached_netshop_read(kind: str, principal, scope_payload: object, revision_key: object, loader, validate):
    if not can_use_cache(principal):
        value = loader()
        validate()
        return value
    scope_digest = hashlib.sha256(
        json.dumps(scope_payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    perm_digest = hashlib.sha256(
        json.dumps(
            {
                "scope": principal.scope,
                "canViewCost": bool(getattr(principal, "can_view_cost", True)),
                "pages": list(getattr(principal, "pages", ())),
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    key = (
        kind,
        _db_identity(),
        _authority_epochs(),
        principal.email,
        principal.role,
        perm_digest,
        scope_digest,
        revision_key,
        timezone.localdate().isoformat(),
    )
    return cache.read(key, loader, validate)
