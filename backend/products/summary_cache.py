"""Bounded process-local complete base calculation; no browser/HTTP cache.

Uses a short metadata lock with per-key single-flight events so warm cache hits
and distinct cold scopes never queue behind another scope's slow loader.
"""
from collections import OrderedDict
import json
from threading import Event, Lock, get_ident
from time import perf_counter as monotonic

from django.conf import settings
from django.db import connection

from .errors import ProductsApiError


class _InflightSlot:
    __slots__ = ("owner_thread", "event", "encoded", "cacheable", "error")

    def __init__(self, owner_thread: int):
        self.owner_thread = owner_thread
        self.event = Event()
        self.encoded: bytes | None = None
        self.cacheable = False
        self.error: BaseException | None = None


class SummaryCache:
    def __init__(self, *, capacity=4, maximum_bytes=16 * 1024 * 1024, ttl=120, wait_timeout=5.0):
        self.lock = Lock()
        self.entries = OrderedDict()
        self.capacity, self.maximum_bytes, self.ttl = capacity, maximum_bytes, ttl
        self.wait_timeout = wait_timeout
        self.bytes = 0
        self._inflight: dict[object, _InflightSlot] = {}

    def clear(self):
        with self.lock:
            self.entries.clear()
            self.bytes = 0
            self._inflight.clear()

    def _evict_expired_locked(self, now: float) -> None:
        for old_key in list(self.entries):
            if self.entries[old_key][0] <= now:
                self.bytes -= self.entries.pop(old_key)[1]

    def read(self, key, loader, validate, *, with_status=False):
        # Same-process regions share a single complete calculation per key.
        # Different keys and warm hits never block on an unrelated cold loader.
        deadline = monotonic() + self.wait_timeout
        current_thread = get_ident()

        while True:
            slot: _InflightSlot | None = None
            is_leader = False
            hit_encoded: bytes | None = None

            with self.lock:
                now = monotonic()
                self._evict_expired_locked(now)
                if key in self.entries:
                    hit_encoded = self.entries[key][2]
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
                value = json.loads(hit_encoded)
                return (value, True) if with_status else value

            if slot is None:
                value = loader()
                validate()
                return (value, False) if with_status else value

            if is_leader:
                try:
                    value = loader()
                    validate()
                    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
                    size = len(encoded)
                    cacheable = size <= self.maximum_bytes
                    with self.lock:
                        now = monotonic()
                        self._evict_expired_locked(now)
                        if cacheable:
                            while self.entries and (
                                len(self.entries) >= self.capacity
                                or self.bytes + size > self.maximum_bytes
                            ):
                                _, entry = self.entries.popitem(last=False)
                                self.bytes -= entry[1]
                            # Store immutable bytes: hit decoding and size accounting are
                            # bounded, and callers cannot mutate another region's rows.
                            self.entries[key] = (now + self.ttl, size, encoded)
                            self.bytes += size
                        slot.encoded = encoded
                        slot.cacheable = cacheable
                        if self._inflight.get(key) is slot:
                            self._inflight.pop(key, None)
                        slot.event.set()
                    return (value, cacheable) if with_status else value
                except BaseException as exc:
                    with self.lock:
                        slot.error = exc
                        if self._inflight.get(key) is slot:
                            self._inflight.pop(key, None)
                        slot.event.set()
                    raise

            remaining = deadline - monotonic()
            if remaining <= 0 or not slot.event.wait(timeout=remaining):
                raise ProductsApiError(
                    "商品公共数据正在更新，请稍后重试",
                    code="service_unavailable",
                    status=503,
                )
            if slot.encoded is not None:
                validate()
                value = json.loads(slot.encoded)
                return (value, slot.cacheable) if with_status else value
            if slot.error is not None:
                raise slot.error


cache = SummaryCache()


def cached_base(principal, options, snapshot, loader, validate, *, with_status=False):
    # Never leak uncommitted test/import rows into a reader's process cache.
    if connection.in_atomic_block or not connection.get_autocommit():
        value = loader()
        validate()
        return (value, False) if with_status else value
    db = connection.settings_dict
    identity = tuple(str(db.get(k, "")) for k in ("ENGINE", "HOST", "PORT", "NAME", "USER"))
    authority = tuple(str(getattr(settings, k, "")) for k in (
        "SALES_WRITE_AUTHORITY_EPOCH", "ERP_WRITE_AUTHORITY_EPOCH", "PRODUCTS_WRITE_AUTHORITY_EPOCH"))
    scope = {k: options.get(k) for k in ("range", "rangeExplicit", "startDate", "endDate", "days", "platforms", "shops", "productKind")}
    key = (identity, authority, principal.email, principal.role,
        json.dumps(principal.scope, sort_keys=True), json.dumps(scope, sort_keys=True), snapshot)
    return cache.read(key, loader, validate, with_status=with_status)
