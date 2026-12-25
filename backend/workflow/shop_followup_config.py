"""单店异常跟进的配置与日期表（人工维护的 ``config/shop-followup.json``）。

纯文件读取，不访问数据库，AI 定时执行进程与运营事务进程共用。店铺名称与平台以
``config/jd-store-accounts.json``、``config/tmall-store-accounts.json`` 的 ``storeKey`` 为准，
本配置只补吉客云侧名称。
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
KINDS = {"sales_mom", "sales_yoy", "stock_out"}
ACCOUNT_FILES = ("jd-store-accounts.json", "tmall-store-accounts.json")


class FollowupConfigError(ValueError):
    pass


def _read(name: str) -> dict:
    try:
        value = json.loads((CONFIG_DIR / name).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise FollowupConfigError(f"无法读取配置 {name}：{error}") from error
    if not isinstance(value, dict):
        raise FollowupConfigError(f"配置 {name} 格式无效")
    return value


def _accounts() -> dict:
    accounts: dict = {}
    for name in ACCOUNT_FILES:
        for row in _read(name).get("stores") or []:
            key = row.get("storeKey")
            if key in accounts:
                raise FollowupConfigError(f"店铺 {key} 在账号文件里出现了两次")
            accounts[key] = row
    return accounts


def load() -> dict:
    """Return {"rules", "shops", "calendar"} with each shop resolved to its platform identity."""
    config = _read("shop-followup.json")
    accounts = _accounts()
    shops = []
    for item in config.get("shops") or []:
        if not item.get("enabled"):
            continue
        account = accounts.get(item.get("storeKey"))
        if not account or not account.get("shopName") or not account.get("platform"):
            raise FollowupConfigError(f"店铺 {item.get('storeKey')} 不在店铺账号文件里")
        if account.get("enabled") is False:  # 不静默跳过：两边配置对不上要让人看见。
            raise FollowupConfigError(f"店铺 {item.get('storeKey')} 在账号文件里已停用，不能在这里打开")
        if not item.get("erpShopName") or not item.get("erpChannel"):
            raise FollowupConfigError(f"店铺 {item.get('storeKey')} 缺少吉客云店名或渠道名")
        list_only = item.get("listOnly") or []
        if not isinstance(list_only, list) or set(list_only) - KINDS:
            raise FollowupConfigError(f"店铺 {item.get('storeKey')} 的 listOnly 只能写 {'、'.join(sorted(KINDS))}")
        shops.append({
            "storeKey": item["storeKey"],
            "platform": account["platform"],
            "shopName": account["shopName"],
            "erpShopName": item["erpShopName"],
            "erpChannel": item["erpChannel"],
            # 这些项目照常算、照常显示数字，只是不开新问题。
            "listOnly": list(list_only),
            "hasPromotion": account.get("promotionStatus") != "not_applicable",
        })
    return {"rules": config["rules"], "shops": shops, "calendar": config["calendar"]}


def calendar_skips(calendar: dict, data_date: date) -> dict:
    """Which new sales issues the date table blocks for a comparison ending on ``data_date``.

    ``mom`` / ``yoy`` hold the reason names that block opening a new issue of that kind;
    existing issues are still rechecked. ``warnings`` flags a year with no spring festival date.
    """
    mom: list[str] = []
    yoy: list[str] = []
    warnings: list[str] = []
    for promotion in calendar.get("promotions") or []:
        month, day = (int(part) for part in promotion["monthDay"].split("-"))
        for year in (data_date.year - 1, data_date.year):
            start = date(year, month, day)
            if start + timedelta(days=1) <= data_date <= start + timedelta(days=int(promotion["days"])):
                mom.append(promotion["name"])
    national = calendar.get("nationalDay")
    if national:
        start = date.fromisoformat(f"{data_date.year}-{national['startMonthDay']}")
        end = date.fromisoformat(f"{data_date.year}-{national['endMonthDay']}")
        if start <= data_date <= end:
            mom.append(national["name"])
    spring = calendar.get("springFestival")
    if spring:
        festivals = [date.fromisoformat(value) for value in spring.get("dates") or []]
        if not any(item.year == data_date.year for item in festivals):
            warnings.append(f"日期表缺少 {data_date.year} 年春节日期")
        for festival in festivals:
            if festival - timedelta(days=int(spring["daysBefore"])) <= data_date <= festival + timedelta(days=int(spring["daysAfter"])):
                mom.append(spring["name"])
                yoy.append(spring["name"])
        # 同比的对照期落在去年春节段，也不开新问题。
        previous_end = same_day_last_year(data_date)
        for festival in festivals:
            if festival - timedelta(days=int(spring["daysBefore"])) <= previous_end <= festival + timedelta(days=int(spring["daysAfter"])):
                yoy.append(f"去年对照期在{spring['name']}")
    return {"mom": mom, "yoy": yoy, "warnings": warnings}


def same_day_last_year(value: date) -> date:
    """按同月同日取去年；2 月 29 日取 2 月 28 日。"""
    try:
        return value.replace(year=value.year - 1)
    except ValueError:
        return value.replace(year=value.year - 1, day=28)
