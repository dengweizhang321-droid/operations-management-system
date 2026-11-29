"""One bounded, revision-bound entry per reader process; never cache transactions.

Uses a short metadata lock with per-key single-flight wait and off-lock copy/encode,
plus an optional non-blocking background warm-up helper after imports or startup.
"""
from copy import deepcopy
import json
from threading import Event, Lock, Thread
from time import monotonic

from django.conf import settings
from django.db import close_old_connections, connection

from .errors import MarketApiError
from .revisions import revision_value


class _InflightSlot:
    __slots__ = ("event", "value", "error")

    def __init__(self):
        self.event = Event()
        self.value = None
        self.error: BaseException | None = None


class FilterCache:
    def __init__(self, *, maximum_bytes=2 * 1024 * 1024, wait_timeout=5.0):
        self.lock = Lock()
        self.entry = None
        self.failure = None
        self.maximum_bytes = maximum_bytes
        self.wait_timeout = wait_timeout
        self._inflight: dict[object, _InflightSlot] = {}

    def clear(self):
        with self.lock:
            self.entry = None
            self.failure = None
            self._inflight.clear()

    def read(self, key, loader, revision):
        deadline = monotonic() + self.wait_timeout

        while True:
            slot = None
            is_leader = False
            hit_value = None

            with self.lock:
                now = monotonic()
                if self.failure and self.failure[0] == key and now < self.failure[1]:
                    raise MarketApiError("筛选统计暂时无法完成，请稍后重新加载。", status=503, code="service_unavailable")
                if self.entry and self.entry[0] == key and now < self.entry[1]:
                    hit_value = self.entry[2]
                else:
                    existing = self._inflight.get(key)
                    if existing is not None:
                        slot = existing
                    else:
                        slot = _InflightSlot()
                        self._inflight[key] = slot
                        is_leader = True

            if hit_value is not None:
                return deepcopy(hit_value)

            if is_leader:
                try:
                    value = loader()
                except Exception as exc:
                    with self.lock:
                        # Share a short failure backoff with waiting callers, without
                        # retaining the exception, SQL, business data or credentials.
                        self.failure = (key, monotonic() + 2)
                        slot.error = exc
                        if self._inflight.get(key) is slot:
                            self._inflight.pop(key, None)
                        slot.event.set()
                    raise

                # A concurrent import must never stamp old or mixed counts as a new revision.
                if revision() != key[-1]:
                    err = MarketApiError("市场数据已更新，请重新加载筛选选项。", status=503, code="service_unavailable")
                    with self.lock:
                        slot.error = err
                        if self._inflight.get(key) is slot:
                            self._inflight.pop(key, None)
                        slot.event.set()
                    raise err

                encoded_size = len(json.dumps(value, ensure_ascii=False).encode())
                stored = deepcopy(value) if encoded_size <= self.maximum_bytes else None
                with self.lock:
                    self.failure = None
                    if stored is not None:
                        self.entry = (key, monotonic() + 300, stored)
                    else:
                        self.entry = None
                    slot.value = deepcopy(value)
                    if self._inflight.get(key) is slot:
                        self._inflight.pop(key, None)
                    slot.event.set()
                return value

            remaining = deadline - monotonic()
            if remaining <= 0 or not slot.event.wait(timeout=remaining):
                raise MarketApiError("筛选选项正在更新，请稍后重新加载。", status=503, code="service_unavailable")
            if slot.value is not None:
                return deepcopy(slot.value)
            if slot.error is not None:
                raise slot.error


cache = FilterCache()


def cached_filters(loader, *, cache_store=None):
    # Tests, imports and commands can see uncommitted rows. Do not publish those
    # into a process cache or reuse a committed snapshot in their transaction.
    if connection.in_atomic_block or not connection.get_autocommit():
        return loader()
    database = connection.settings_dict
    key = tuple(str(database.get(k, "")) for k in ("ENGINE", "HOST", "PORT", "NAME", "USER")) + (
        str(settings.MARKET_WRITE_AUTHORITY_EPOCH), revision_value(),
    )
    return (cache if cache_store is None else cache_store).read(key, loader, revision_value)


def warm_filter_cache_async(loader, *, cache_store=None) -> bool:
    """非阻塞后台预热筛选选项缓存，避免新数据导入后首位访问者承担冷扫描。"""
    if connection.in_atomic_block or not connection.get_autocommit():
        return False

    def _run():
        try:
            close_old_connections()
            cached_filters(loader, cache_store=cache_store)
        except Exception:
            # 预热失败静默忽略，不影响前台正常按需读取与错误契约。
            pass
        finally:
            close_old_connections()

    Thread(target=_run, name="market-filter-warmup", daemon=True).start()
    return True
