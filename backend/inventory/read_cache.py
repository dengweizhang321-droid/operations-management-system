"""Inventory-only, bounded complete base reuse. HTTP responses remain no-store.

Values never leave this process or accept external serialized input. Independent
copies protect callers that suppress recommendations or enrich current-page rows.

Concurrency model:
- A short metadata lock protects only the LRU dictionary and inflight map.
- Warm cache hits decode and validate outside the metadata lock (zero contention).
- Distinct cold keys execute loaders in parallel; duplicate cold keys share one
  in-flight execution via per-key single-flight events.
- Same-thread nested reads (e.g. Guangdong -> base inventory) bypass waiting on
  different keys naturally and guard against same-key self-deadlock.
"""
from collections import OrderedDict
import json
import hashlib
import pickle
from threading import Event, Lock, get_ident
from time import monotonic

from django.conf import settings
from django.db import connection
from django.utils import timezone

from .errors import InventoryApiError
from .revisions import revision_value
from sales.models import SalesDataRevision


class _InflightSlot:
    __slots__ = ("owner_thread", "event", "encoded", "error", "done")

    def __init__(self, owner_thread: int):
        self.owner_thread = owner_thread
        self.event = Event()
        self.encoded: bytes | None = None
        self.error: BaseException | None = None
        self.done = False


class InventoryReadCache:
    def __init__(self, capacity=12, maximum_bytes=32 * 1024 * 1024, ttl=900, wait_timeout=8.0):
        self.entries = OrderedDict()
        self.bytes = 0
        self.capacity, self.maximum_bytes, self.ttl = capacity, maximum_bytes, ttl
        self.wait_timeout = wait_timeout
        self.lock = Lock()
        self._inflight: dict[object, _InflightSlot] = {}

    def clear(self):
        with self.lock:
            self.entries.clear()
            self.bytes = 0
            self._inflight.clear()

    def _evict_expired_locked(self, now: float) -> None:
        for old in list(self.entries):
            if self.entries[old][0] <= now:
                self.bytes -= self.entries.pop(old)[1]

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
                        if existing.owner_thread == current_thread:
                            # 同线程对同一 key 重入：直接独立计算，防止自锁。
                            slot = None
                        else:
                            slot = existing
                    else:
                        slot = _InflightSlot(current_thread)
                        self._inflight[key] = slot
                        is_leader = True

            if hit_encoded is not None:
                value = pickle.loads(hit_encoded)
                validate()
                return value

            if slot is None:
                # 同线程重入兜底路径：不发布覆盖正在进行中的外层槽位。
                value = loader()
                validate()
                return value

            if is_leader:
                try:
                    value = loader()
                    encoded = pickle.dumps(value, protocol=5)
                    validate()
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
                        slot.done = True
                        if self._inflight.get(key) is slot:
                            self._inflight.pop(key, None)
                        slot.event.set()
                    return value
                except BaseException as exc:
                    with self.lock:
                        slot.error = exc
                        slot.done = True
                        if self._inflight.get(key) is slot:
                            self._inflight.pop(key, None)
                        slot.event.set()
                    raise

            # 跟随者仅等待同一 key 的在途计算，不阻塞其他任何 key。
            remaining = deadline - monotonic()
            if remaining <= 0 or not slot.event.wait(timeout=remaining):
                raise InventoryApiError(
                    "库存公共计算正在更新，请稍后重试",
                    status=503,
                    code="service_unavailable",
                )
            if slot.encoded is not None:
                value = pickle.loads(slot.encoded)
                validate()
                return value
            if slot.error is not None:
                raise slot.error
            # 极端情况（clear 导致 slot 未填充）：循环重试直至预算耗尽。


cache = InventoryReadCache()


def snapshot():
    upstream = tuple(SalesDataRevision.objects.filter(domain__in=["sales", "erp"]).order_by("domain").values_list("domain", "revision"))
    # BI's existing reader intentionally cannot read inventory write authority.
    # The process is bound to immutable authority epochs by runtime readiness;
    # include those bindings without adding database permissions to consumers.
    authority = tuple(str(getattr(settings, k, "")) for k in (
        "INVENTORY_WRITE_AUTHORITY_EPOCH", "SALES_WRITE_AUTHORITY_EPOCH", "ERP_WRITE_AUTHORITY_EPOCH"))
    return revision_value(), upstream, authority, timezone.localdate().isoformat()


def cached_base(kind, principal, scope, loader):
    # None-principal legacy consumers keep their existing behavior and never
    # share a principal's cache. Uncommitted imports/tests always bypass reuse.
    if principal is None or connection.in_atomic_block or not connection.get_autocommit():
        return loader()
    db = connection.settings_dict
    identity = tuple(str(db.get(k, "")) for k in ("ENGINE", "HOST", "PORT", "NAME", "USER"))
    role = ()
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_user, current_setting('role')")
            role = tuple(cursor.fetchone())
    epochs = tuple(str(getattr(settings, k, "")) for k in (
        "INVENTORY_WRITE_AUTHORITY_EPOCH", "SALES_WRITE_AUTHORITY_EPOCH", "ERP_WRITE_AUTHORITY_EPOCH"))
    before = snapshot()
    scope_digest = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    permission_digest = hashlib.sha256(json.dumps(principal.scope, sort_keys=True).encode()).hexdigest()
    key = (kind, identity, role, epochs, principal.email, principal.role,
           permission_digest, scope_digest, before)
    def validate():
        if snapshot() != before:
            raise InventoryApiError("库存或来源版本在计算期间发生变化，请刷新重试", status=503, code="service_unavailable")
    return cache.read(key, loader, validate)
