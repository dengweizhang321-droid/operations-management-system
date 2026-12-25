"""单店异常跟进的配置与日期表（人工维护的 ``config/shop-followup.json``）。

纯文件读取，不访问数据库，AI 定时执行进程与运营事务进程共用。店铺名称与平台以
``config/jd-store-accounts.json``、``config/tmall-store-accounts.json`` 的 ``storeKey`` 为准，
本配置只补吉客云侧名称。
"""
from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
KINDS = {"sales_mom", "sales_yoy", "stock_out"}
PLATFORMS = ("京东", "天猫")
ACCOUNT_FILES = ("jd-store-accounts.json", "tmall-store-accounts.json")


class FollowupConfigError(ValueError):
    pass


def _read(name: str) -> dict:
    try:
        value = json.loads((CONFIG_DIR / name).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        logger.warning("shop followup config unreadable: %s", name, exc_info=True)
        raise FollowupConfigError(f"配置文件 {name} 读不出来") from error
    if not isinstance(value, dict):
        raise FollowupConfigError(f"配置文件 {name} 格式不对")
    return value


def _rows(value: dict, key: str, name: str) -> list[dict]:
    rows = value.get(key) or []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise FollowupConfigError(f"配置文件 {name} 格式不对")
    return rows


def _accounts() -> tuple[dict, list[str]]:
    """``{storeKey: [账号行]}`` 和读不出来的账号文件；一个文件坏了不影响另一个里的店。"""
    accounts: dict = {}
    broken: list[str] = []
    for name in ACCOUNT_FILES:
        try:
            rows = _rows(_read(name), "stores", name)
        except FollowupConfigError as error:
            broken.append(str(error))
            continue
        for row in rows:
            accounts.setdefault(str(row.get("storeKey")), []).append(row)
    return accounts, broken


def _shop(item: dict, rows: list, broken: list[str]) -> dict:
    key = item.get("storeKey")
    if len(rows) > 1:
        raise FollowupConfigError(f"店铺 {key} 在账号文件里出现了两次")
    if not rows and broken:
        raise FollowupConfigError("；".join(broken))
    account = rows[0] if rows else {}
    if not account.get("shopName") or not account.get("platform"):
        raise FollowupConfigError(f"店铺 {key} 不在店铺账号文件里")
    if account["platform"] not in PLATFORMS:
        raise FollowupConfigError(f"店铺 {key} 的平台只能是{'或'.join(PLATFORMS)}")
    if account.get("enabled") is False:  # 不静默跳过：两边配置对不上要让人看见。
        raise FollowupConfigError(f"店铺 {key} 在账号文件里已停用，不能在这里打开")
    if not item.get("erpShopName") or not item.get("erpChannel"):
        raise FollowupConfigError(f"店铺 {key} 缺少吉客云店名或渠道名")
    list_only = item.get("listOnly") or []
    if not isinstance(list_only, list) or not all(isinstance(kind, str) and kind in KINDS for kind in list_only):
        raise FollowupConfigError(f"店铺 {key} 的 listOnly 只能写 {'、'.join(sorted(KINDS))}")
    return {
        "storeKey": key,
        "platform": account["platform"],
        "shopName": account["shopName"],
        "erpShopName": item["erpShopName"],
        "erpChannel": item["erpChannel"],
        # 这些项目照常算、照常显示数字，只是不开新问题。
        "listOnly": list(list_only),
        "hasPromotion": account.get("promotionStatus") != "not_applicable",
    }


def _broken_shop(item: dict, rows: list, reason: str) -> dict:
    """配置写错的店：只带能认出是哪家店的信息，和原因。"""
    key = str(item.get("storeKey") or "未填店铺键")
    account = rows[0] if rows else {}
    platform = account.get("platform")
    if platform not in PLATFORMS:
        platform = "天猫" if key.startswith("tmall-") or str(item.get("erpChannel")).startswith("天猫-") else "京东"
    name = account.get("shopName")
    if not name:
        name = str(item.get("erpShopName") or key)
        if platform == "天猫" and not name.startswith("天猫-"):
            name = f"天猫-{name}"
    return {"storeKey": key[:64], "platform": platform, "shopName": str(name)[:120], "configError": reason}


def _check_shared(config: dict) -> None:
    """``rules`` 和 ``calendar`` 是所有店共用的，写错就没有一家能查。"""
    try:
        rules = config["rules"]
        for name in ("dropPercent", "recoveryDays", "reminderAfterDays", "topSkuCount", "topOrderCount"):
            if type(rules[name]) is not int:
                raise ValueError(name)
        datetime.strptime(rules["retryTime"], "%H:%M")
        calendar_skips(config["calendar"], date.today())
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        logger.warning("shop followup shared config invalid", exc_info=True)
        raise FollowupConfigError("配置文件 shop-followup.json 的 rules 或 calendar 写错了") from error


def load() -> dict:
    """Return {"rules", "shops", "calendar"} with each shop resolved to its platform identity.

    一家店配置写错只影响这家：带 ``configError`` 返回，由检查写进消息和页面。
    只有整个跟进配置读不出来、``rules`` 或 ``calendar`` 写错时才抛错。
    """
    config = _read("shop-followup.json")
    _check_shared(config)
    items = [item for item in _rows(config, "shops", "shop-followup.json") if item.get("enabled")]
    accounts, broken = _accounts()
    keys = Counter(str(item.get("storeKey")) for item in items)
    shops: dict = {}
    for item in items:
        key = str(item.get("storeKey"))
        rows = accounts.get(key) or []
        try:
            if keys[key] > 1:
                raise FollowupConfigError(f"店铺 {key} 在跟进配置里写了两次")
            shops[key] = _shop(item, rows, broken)
        except FollowupConfigError as error:
            logger.warning("shop followup config: %s", error)
            shops[key] = _broken_shop(item, rows, str(error))
    return {"rules": config["rules"], "shops": list(shops.values()), "calendar": config["calendar"]}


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
