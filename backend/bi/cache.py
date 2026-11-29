"""BI 域进程内有界按 Key 单飞缓存（仅在明确销售版本与账号权限范围内复用）。

不替代 HTTP no-store；事务内自动绕过；所有写入前强制复验销售 revision，
确保新导入提交后立即失效、不同账号与范围完全隔离。
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
from threading import Event, Lock, get_ident
from time import monotonic

from django.conf import settings
from django.db import connection
from django.utils import timezone

from .errors import BiApiError


class _InflightSlot:
    __slots__ = ("owner_thread", "event", "encoded", "error")

    def __init__(self, owner_thread: int):
        self.owner_thread = owner_thread
        self.event = Event()
        self.encoded: bytes | None = None
        self.error: BaseException | None = None


class BiReadCache:
    def __init__(self, *, capacity: int = 16, maximum_bytes: int = 16 * 1024 * 1024, ttl: float = 900.0, wait_timeout: float = 12.0):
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
                    encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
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
                raise BiApiError("BI 公共聚合正在更新，请稍后重试", code="source_timeout", status=503)
            if slot.encoded is not None:
                validate()
                return json.loads(slot.encoded)
            if slot.error is not None:
                raise slot.error


sales_cache = BiReadCache(capacity=16, maximum_bytes=16 * 1024 * 1024, ttl=900.0)
goal_cache = BiReadCache(capacity=8, maximum_bytes=4 * 1024 * 1024, ttl=900.0)
catalog_cache = BiReadCache(capacity=4, maximum_bytes=2 * 1024 * 1024, ttl=900.0)


def _db_identity() -> tuple[str, ...]:
    db = connection.settings_dict
    return tuple(str(db.get(k, "")) for k in ("ENGINE", "HOST", "PORT", "NAME", "USER"))


def _authority_epochs() -> tuple[str, ...]:
    return tuple(
        str(getattr(settings, k, ""))
        for k in ("SALES_WRITE_AUTHORITY_EPOCH", "ERP_WRITE_AUTHORITY_EPOCH")
    )


def cached_sales_projection(principal, options, sales_revision: str, loader, validate):
    if connection.in_atomic_block or not connection.get_autocommit():
        value = loader()
        validate()
        return value
    scope = {k: options.get(k) for k in ("range", "startDate", "endDate", "platform", "shop")}
    scope_digest = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    key = (
        "bi-sales",
        _db_identity(),
        _authority_epochs(),
        principal.email,
        principal.role,
        json.dumps(principal.scope, sort_keys=True),
        scope_digest,
        sales_revision,
        timezone.localdate().isoformat(),
    )
    return sales_cache.read(key, loader, validate)


def cached_goal_actuals(principal, options, goal_windows, sales_revision: str, loader, validate):
    if connection.in_atomic_block or not connection.get_autocommit():
        value = loader()
        validate()
        return value
    scope = {
        "platform": options.get("platform", ""),
        "shop": options.get("shop", ""),
        "goalWindows": goal_windows,
    }
    scope_digest = hashlib.sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    key = (
        "bi-goals",
        _db_identity(),
        _authority_epochs(),
        principal.email,
        principal.role,
        json.dumps(principal.scope, sort_keys=True),
        scope_digest,
        sales_revision,
        timezone.localdate().isoformat(),
    )
    return goal_cache.read(key, loader, validate)


def cached_catalog_options(sales_revision: str, loader, validate):
    if connection.in_atomic_block or not connection.get_autocommit():
        value = loader()
        validate()
        return value
    key = ("bi-catalog", _db_identity(), _authority_epochs(), sales_revision)
    return catalog_cache.read(key, loader, validate)
