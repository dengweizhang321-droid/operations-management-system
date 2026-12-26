"""What a store number is called in each business module.

The two store registries under ``config/`` are the only list of bindable
stores. Names are matched exactly: no suffix stripping, no fuzzy matching and no
guessing. Anything unknown, disabled or unmapped is an error, never "no limit".
Keep in step with ``lib/auth/store-scope.ts``.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


CONFIG_DIRECTORY = Path(__file__).resolve().parents[2] / "config"
REGISTRIES = (("京东", "jd-store-accounts.json"), ("天猫", "tmall-store-accounts.json"))


class StoreScopeError(Exception):
    pass


@dataclass(frozen=True)
class Store:
    store_key: str
    platform: str
    netshop_shop_name: str
    sales_channel: str
    sales_shop_name: str = ""


def registered_stores() -> dict[str, dict[str, Any]]:
    """Read on every call, so a registry edit applies to the next request."""
    result: dict[str, dict[str, Any]] = {}
    for platform, name in REGISTRIES:
        try:
            rows = json.loads((CONFIG_DIRECTORY / name).read_text(encoding="utf-8"))["stores"]
            for row in rows:
                key = row["storeKey"]
                if key in result or row["platform"] != platform:
                    raise StoreScopeError("店铺名单里有重复或平台不符的编号")
                result[key] = row
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise StoreScopeError("店铺名单暂时无法读取") from error
    return result


def _store(row: dict[str, Any]) -> Store:
    platform = row["platform"]
    shop_name = row.get("shopName")
    if not isinstance(shop_name, str) or not shop_name.strip():
        raise StoreScopeError(f"店铺缺少店名：{row['storeKey']}")
    shop_name = shop_name.strip()
    if platform == "京东":
        from netshop.sales_client import CONTROLLED_JD_ALIASES

        alias = CONTROLLED_JD_ALIASES.get(shop_name)
        if alias is None:
            raise StoreScopeError(f"京东店铺缺少吉客云渠道对照：{row['storeKey']}")
        sales_shop_name = alias[0]
        sales_channel = alias[1]
    else:
        sales_shop_name = shop_name
        sales_channel = shop_name
    return Store(row["storeKey"], platform, shop_name, sales_channel, sales_shop_name)


def resolve_store(store_key: object) -> Store:
    row = registered_stores().get(store_key) if isinstance(store_key, str) else None
    if row is None:
        raise StoreScopeError(f"店铺名单里没有这个编号：{str(store_key)[:64]}")
    if row.get("enabled") is not True:
        raise StoreScopeError(f"这个店铺已停用：{store_key}")
    return _store(row)


def resolve_principal_stores(store_keys: Sequence[str]) -> list[Store]:
    """The stores a bound account can currently see.

    A store disabled in the registry drops out; an unknown number is an error;
    nothing left to see is an error.
    """
    rows = registered_stores()
    result: list[Store] = []
    for key in store_keys:
        if key not in rows:
            raise StoreScopeError("账号绑定了店铺名单里没有的编号，请联系管理员")
        if rows[key].get("enabled") is True:
            result.append(_store(rows[key]))
    if not result:
        raise StoreScopeError("你负责的店已停用，请联系管理员")
    return result
