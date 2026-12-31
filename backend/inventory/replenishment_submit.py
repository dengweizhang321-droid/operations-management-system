"""备货自动提交审批：分张和提交前检查。

行用备货计划接口的字段名（和 plans.plan_payload 一样），还没建的计划和已建的计划共用这一套。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .dingtalk_sync import NAME_SPLIT_RE, DingTalkReplenishmentGateway
from .errors import InventoryApiError


MAX_ROWS = 300
# 审批模板要求必填、又可能缺的项。是否验货总有值，不用查。
REQUIRED_FIELDS = (
    ("department", "部门"), ("productCode", "货品编号"), ("productName", "货品名称"),
    ("currentStockQuantity", "现有库存"), ("sales30dQuantity", "近30天销量"),
    ("plannedQuantity", "备货数量"), ("coverageDays", "预计消耗天数"), ("brand", "品牌"),
    ("planType", "备货类型"), ("orderDate", "下单日期"), ("supplier", "供应商"),
    ("warehouse", "仓库"), ("buyer", "采购"), ("operatorName", "运营"),
)


def _text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def names(value: object) -> list[str]:
    return list(dict.fromkeys(part.strip() for part in NAME_SPLIT_RE.split(_text(value)) if part.strip()))


def unique_suppliers(rows: Sequence[dict], key: str = "supplier") -> tuple[str, ...]:
    return tuple(dict.fromkeys(value for row in rows if (value := _text(row.get(key)))))


def format_suppliers(suppliers: Sequence[str]) -> str:
    unique = list(dict.fromkeys(value for item in suppliers if (value := _text(item))))
    if not unique:
        return ""
    if len(unique) == 1:
        return unique[0]
    if len(unique) == 2:
        return f"{unique[0]}、{unique[1]}（共 2 家）"
    return f"{unique[0]}、{unique[1]} 等 {len(unique)} 家"


def _wrap_tokens(tokens: Sequence[str], *, width: int = 76) -> list[str]:
    lines: list[str] = []
    current = ""
    for token in tokens:
        if not current:
            current = f"  {token}"
        elif len(current) + 1 + len(token) <= width:
            current = f"{current}、{token}"
        else:
            lines.append(current)
            current = f"  {token}"
    if current:
        lines.append(current)
    return lines


def compact_plan_lines(
    entries: Sequence[tuple[str, int, str]],
    *,
    budget: int = 1100,
    digest_hex: str = "",
) -> list[str]:
    """三档自适应货品明细行：原样 → 全量紧凑折行 → 保留含 tail 项 + 省略汇总行（恒 <= budget）。"""
    if not entries:
        return []
    tier1 = [f"  {code}｜{int(qty)} 件{tail}" for code, qty, tail in entries]
    if len("\n".join(tier1)) <= budget:
        return tier1
    tier2 = _wrap_tokens([f"{code}×{int(qty)}件{tail}" for code, qty, tail in entries])
    if len("\n".join(tier2)) <= budget:
        return tier2

    total_qty = sum(int(qty) for _, qty, _ in entries)
    mark = f"，核验码 {digest_hex[:12]}" if digest_hex else ""
    important = [(code, int(qty), tail) for code, qty, tail in entries if tail]
    plain = [(code, int(qty), tail) for code, qty, tail in entries if not tail]
    if plain:
        last_code, last_qty, _ = plain[-1]
        footer = f"  … {last_code}×{last_qty}件（共 {len(entries)} 个货品，合计 {total_qty} 件{mark}）"
    else:
        footer = f"  …（共 {len(entries)} 个货品，合计 {total_qty} 件{mark}）"

    imp_lines = [f"  {code}｜{qty} 件{tail}" for code, qty, tail in important]
    if imp_lines and len("\n".join([*imp_lines, footer])) > budget:
        imp_lines = _wrap_tokens([f"{code}×{qty}件{tail}" for code, qty, tail in important])
    if imp_lines and len("\n".join([*imp_lines, footer])) > budget:
        imp_tokens = [f"{code}×{qty}件{tail}" for code, qty, tail in important]
        kept: list[str] = []
        for idx, token in enumerate(imp_tokens):
            rem = len(imp_tokens) - (idx + 1)
            cand_footer = (
                f"  … 另有 {rem} 条含说明项（共 {len(entries)} 个货品，合计 {total_qty} 件{mark}）"
                if rem else footer
            )
            cand_lines = [*_wrap_tokens([*kept, token]), cand_footer]
            if len("\n".join(cand_lines)) <= budget:
                kept.append(token)
            else:
                break
        rem = len(imp_tokens) - len(kept)
        final_footer = (
            f"  … 另有 {rem} 条含说明项（共 {len(entries)} 个货品，合计 {total_qty} 件{mark}）"
            if rem else footer
        )
        return [*_wrap_tokens(kept), final_footer] if kept else [final_footer]

    plain_tokens: list[str] = []
    for code, qty, _ in plain[:-1]:
        cand = [*plain_tokens, f"{code}×{qty}件"]
        cand_lines = [*imp_lines, *_wrap_tokens(cand), footer]
        if len("\n".join(cand_lines)) <= budget:
            plain_tokens = cand
        else:
            break
    return [*imp_lines, *_wrap_tokens(plain_tokens), footer]


@dataclass(frozen=True)
class Group:
    """一张审批里的行：审批单上只有一个、又决定审批人的几项都相同。"""

    buyer: str
    operator: str
    warehouse: str
    requires_inspection: bool
    department: str
    suppliers: tuple[str, ...]
    rows: tuple[dict, ...]

    @property
    def supplier(self) -> str:
        return format_suppliers(self.suppliers)


def group_rows(rows: Sequence[dict]) -> list[Group]:
    """按指令里的顺序分张；供应商、品牌、备货类型、下单日期不同不拆。"""
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        key = (
            "、".join(names(row.get("buyer"))), "、".join(names(row.get("operatorName"))),
            _text(row.get("warehouse")), bool(row.get("requiresInspection")),
            _text(row.get("department")),
        )
        groups.setdefault(key, []).append(row)
    return [Group(*key, suppliers=unique_suppliers(items), rows=tuple(items)) for key, items in groups.items()]


class DingTalkDirectory:
    """提交前检查要问钉钉的三件事，全是只读；同一个名字只问一次。"""

    def __init__(self, gateway: DingTalkReplenishmentGateway | None = None):
        self.gateway = gateway or DingTalkReplenishmentGateway()
        self._options: dict[str, set[str]] | None = None

    def user(self, name: str) -> str:
        return self.gateway._resolve_user(name)["userId"]

    def user_name(self, user_id: str) -> str:
        return self.gateway.resolve_user_name(user_id)

    def department(self, name: str) -> str:
        return str(self.gateway._resolve_department(name)[0]["deptId"])

    def options(self) -> dict[str, set[str]]:
        if self._options is None:
            self._options = self.gateway.select_options()
        return self._options

    def invalidate_options(self) -> None:
        self._options = None
        self.gateway._invalidate_table_cache()


def check_rows(rows: Sequence[dict], directory) -> list[str]:
    """提交不了的原因，一次列全；空列表表示可以提交。钉钉连不上时照常抛错，不当成数据问题。"""
    if not 1 <= len(rows) <= MAX_ROWS:
        return [f"一次提交 1 到 {MAX_ROWS} 条，这次是 {len(rows)} 条"]
    problems: list[str] = []
    found: dict[tuple[str, str], str] = {}
    missing_option = False

    def lookup(kind: str, name: str) -> str:
        """找不到唯一的人或部门时返回原因。"""
        if (kind, name) not in found:
            try:
                getattr(directory, kind)(name)
                found[kind, name] = ""
            except InventoryApiError as error:
                if error.status != 422:
                    raise
                found[kind, name] = str(error)
        return found[kind, name]

    options = directory.options()
    for row in rows:
        code = _text(row.get("productCode")) or "（没有货品编号）"
        if row.get("status") != "confirmed":
            problems.append(f"{code}：是草稿，只能提交已确认的计划")
        missing = [label for field, label in REQUIRED_FIELDS if not _text(row.get(field))]
        if missing:
            problems.append(f"{code}：缺{'、'.join(missing)}")
        for field, label in (("buyer", "采购"), ("operatorName", "运营")):
            people = names(row.get(field))
            if len(people) > 1:
                problems.append(f"{code}：{label}只能填一个人")
            elif people and (reason := lookup("user", people[0])):
                problems.append(f"{code}：{reason}")
        department = _text(row.get("department"))
        if department and (reason := lookup("department", department)):
            problems.append(f"{code}：{reason}")
        for field, label in (("warehouse", "仓库"), ("brand", "品牌")):
            value = _text(row.get(field))
            if value and value not in options.get(field, set()):
                missing_option = True
                problems.append(f"{code}：审批单里没有{label}“{value}”")
    if missing_option and hasattr(directory, "invalidate_options"):
        directory.invalidate_options()
    return problems
