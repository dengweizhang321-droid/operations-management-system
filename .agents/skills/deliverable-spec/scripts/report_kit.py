"""数据工具：指标口径与聚合、列名映射、Excel 导出。

保留 report_kit 模块名，供后端、沙箱及 Agent 共用。ECHARTS_PATH 仅定位离线资源。
"""
from __future__ import annotations

import datetime as _dt
import json
import math as _math
import os
import re as _re

VENDOR_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
ECHARTS_PATH = os.path.join(VENDOR_DIR, "echarts.min.js")


class ReportKitError(RuntimeError):
    """数据工具参数或数据错误，与用户代码的报错区分开。"""


# 报告元信息（任务号 / 发起人 / 渠道 / 生成时间），由 runner 从请求体注入，**模型改不了**。
REPORT_META = ""

#: 指标注册表（`common.metrics_registry.sandbox_payload()` 的产物 + 本次数据集的列映射），
#: 由 runner 从请求体注入，**模型改不了**（同 REPORT_META：它是模块级常量，不是 `agg()` 的参数
#: ——认模型传进来的口径等于这道闸不存在）。形状：
#:
#:     {"defs": {metric_id: {"label","unit","additive","numerator","denominator","note"}},
#:      "columns": {列名: metric_id},
#:      "truncated": bool, "defs_total": int, "columns_total": int}
#:
#: 为什么必须由 backend 带进来：沙箱容器只挂 `backend/sandbox:ro`，
#: `import common.metrics_registry` 那条路根本不存在。
#: **没下发时是空 dict**，`agg()` 照常可用（全按 sum 并在 stderr 说明）：注册表是渐进覆盖的，
#: 一上来就对所有未登记列抛错，结局是 `agg()` 没人敢用、模型退回 `df.groupby().sum()`，
#: 而那正是这道闸要拦的写法。
#: `truncated` / `defs_total` / `columns_total` 由 `_metrics_truncated_note()` 读——
#: **不读等于「标记发了没人看」**：被截掉的那条指标在 agg() 眼里就成了「没登记」，
#: 于是它对一列已登记为 distinct 的数说「按 sum 处理」，一句错话（见该函数的整段说明）。
METRICS: dict = {}

#: Agent 执行环境（`agent-runner`）里 `METRICS` / `REPORT_META` **走文件，不走注入**。
#: 沙箱那条路是 `runner.py` 在子进程里给这两个模块级常量**赋值**（`_child_main`），
#: 而 pi 那条路上根本没有一个「我们写的父进程」——跑 `report_kit` 的是模型自己敲的
#: `python3 xxx.py`，它是 bash 的孙子，我们插不进任何赋值。
#: 于是 backend 在导数据集那一步把同一份 payload 写成 `<ws>/data/report_kit_metrics.json`，
#: runner 用环境变量 `REPORT_KIT_METRICS_PATH` 指过去，本模块首次要用时读一次并缓存。
#:
#: ⚠️ **沙箱那条路一个字都不变**：它不设这个环境变量，`_load_metrics_file()` 直接返回；
#: 而且下面三处读取点都是「**已注入的优先**」——`runner.py` 赋过值就不再看文件。
#: 判据：`sandbox/test_runner_pure.py` 与 `assistant/test_report_kit.py` 全绿。
METRICS_PATH_ENV = "REPORT_KIT_METRICS_PATH"
BUNDLED_METRICS_PATH = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "references", "report_kit_metrics.json")
)
_METRICS_FILE_TRIED = False
_METRICS_LOADED_ENV: str | None = None
_METRICS_LOAD_ERROR = ""

_UNREGISTERED_NON_ADDITIVE_RE = _re.compile(
    r"(?:^|_)(?:uv|visitors?|buyers?|customers?|people|users|brands|nunique|distinct|"
    r"stock|inventory|on_hand|in_transit|age_days)(?:$|_)|"
    r"(?:访客|买家|客户数|人数|人次|去重|品牌数|库存|现货|在途|库龄)",
    _re.IGNORECASE,
)


def _load_metrics_file() -> None:
    """从 `REPORT_KIT_METRICS_PATH`（未设置时自动回退同包 `../references/report_kit_metrics.json`）
    加载指标注册表与页脚元信息。

    若显式指定的路径或同包默认文件读取失败 / defs 为空，记录 `_METRICS_LOAD_ERROR`，
    由 `agg()` 显式抛 `ReportKitError` 拒绝盲目聚合，彻底杜绝把去重 UV / 买家数 / 时点库存静默 `sum` 相加。
    """
    global METRICS, REPORT_META, _METRICS_FILE_TRIED, _METRICS_LOADED_ENV, _METRICS_LOAD_ERROR
    env_path = (os.environ.get(METRICS_PATH_ENV) or "").strip()
    if _METRICS_FILE_TRIED and env_path == (_METRICS_LOADED_ENV or ""):
        return
    _METRICS_FILE_TRIED = True
    _METRICS_LOADED_ENV = env_path
    _METRICS_LOAD_ERROR = ""

    # 沙箱 runner 已预先向模块注入非空 defs 且未另设 REPORT_KIT_METRICS_PATH 时，直接沿用注入表。
    if not env_path and isinstance(METRICS, dict) and isinstance(METRICS.get("defs"), dict) and METRICS.get("defs"):
        return

    path = env_path or BUNDLED_METRICS_PATH
    source_desc = f"{METRICS_PATH_ENV}={path}" if env_path else f"bundled={path}"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            blob = json.load(fh)
    except (OSError, ValueError) as exc:
        _METRICS_LOAD_ERROR = f"指标注册表读取失败（{source_desc}）：{exc}"
        import sys as _sys
        _sys.stderr.write(f"[report_kit] {_METRICS_LOAD_ERROR}；agg() 将拒绝盲目聚合。\n")
        if env_path:
            METRICS = {}
        return
    if not isinstance(blob, dict) or not isinstance(blob.get("defs"), dict) or not blob.get("defs"):
        _METRICS_LOAD_ERROR = f"指标注册表为空或缺少有效 defs（{source_desc}）"
        import sys as _sys
        _sys.stderr.write(f"[report_kit] {_METRICS_LOAD_ERROR}；agg() 将拒绝盲目聚合。\n")
        if env_path:
            METRICS = {}
        return
    if env_path or not METRICS:
        METRICS = {k: blob[k] for k in
                   ("defs", "columns", "truncated", "defs_total", "columns_total")
                   if k in blob}
    if not REPORT_META:
        REPORT_META = str(blob.get("report_meta") or "")


def _require_loaded_metric_defs() -> dict:
    """确保指标字典已成功加载且非空；加载失败或为空时显式报错拒绝盲目聚合。"""
    _load_metrics_file()
    if _METRICS_LOAD_ERROR:
        raise ReportKitError(
            f"agg() 拒绝在指标口径表加载失败时盲目聚合：{_METRICS_LOAD_ERROR}。"
            "缺少口径表会把去重 UV / 买家数 / 时点库存静默按 sum 相加，请先修复口径表路径或格式。"
        )
    defs = _metric_defs()
    if not defs:
        raise ReportKitError(
            "agg() 拒绝在指标口径字典为空（defs 为空）时盲目聚合："
            f"请确认同包 {BUNDLED_METRICS_PATH} 存在且非空，或通过 {METRICS_PATH_ENV} 指定有效口径表；"
            "严禁在无口径定义时把去重 UV / 买家数 / 时点库存静默 sum 相加。"
        )
    return defs


def _report_meta() -> str:
    """页脚元信息（懒加载版）。**页脚只许走它**，直接读 `REPORT_META` 会读到空串。"""
    _load_metrics_file()
    return REPORT_META


def metrics() -> dict:
    """指标注册表（**给模型看的那个出口**）：先触发懒加载，再返回 `METRICS`。

    ⚠️ **凡是教人「怎么看口径」的文案都必须指向它，不许指向 `report_kit.METRICS`**
    （审计 A P2-3）：在 Agent 执行环境里那张表是懒加载的（随本次委派落在工作区里，
    首次用到时才读），**没人碰过之前 `METRICS` 恒为 `{}`**，
    `print(report_kit.METRICS['defs'])` 当场 `KeyError: 'defs'` ——
    **而那句报错读起来就是「这次没有口径表」**，正是这张表存在的全部意义要避免的假话。

        print(sorted(report_kit.metrics()["defs"]))      # 列全部已登记的指标
        print(report_kit.metrics()["columns"])           # 本次导出的「列名 → 指标」映射

    沙箱那条路上 `runner.py` 已经注入过，这里的加载是空转，返回的就是注入的那一份。
    """
    _load_metrics_file()
    return METRICS


# ----------------------------------------------------------------------
# 聚合闸：能不能加是**指标**的属性，不是列名的属性
# ----------------------------------------------------------------------
#
# 为什么把 `df.groupby(by).sum()` 收进 kit（2026-07-31 方案二·约束 1）
# ================================================================
# `datasets` 的 note 里用中文写着「brands 不可加」「market_share 不可加」「两族不能相加」，
# 靠模型自觉。实测靠不住，而且每一次都是**「代码跑通 + 数字出来 + 口径是错的」**——
# 下面是三种真实的口径错误：
#
# - 报告 #［已脱敏］ 把 trend 里六个月的 `brands`（［各月去重数已脱敏］）相加当区间上榜品牌数，
#   而区间并集去重的真值是［区间去重数］：同一个品牌在六个月里被数了六次；
# - 报告 #［已脱敏］/#53 把月度族的 gmv 求和当区间大盘（［月度求和值］），结构族的区间合计是
#   ［区间合计值］，差［差额及比例已脱敏］，同一份报告里表与结论各用一套、全程不报错
#   （AGENTS.md 第五节「结构族与月度族在同一时间窗下可能不同期」）；
# - 区间市场份额被算成六个月 `market_share` 的算术平均，正解是**分子分母各自先求和再相除**。
#
# 这不是三个 bug，是同一件事：DataFrame 里它们全是裸 float，`groupby().sum()` 一视同仁，
# 而「能不能加」是**指标**的属性。所以 `agg()` 读后端注册表下发的 `METRICS`：
# `sum` 照加、`ratio` 自动改成分子分母各自求和再相除、`distinct` / `snapshot` **当场抛错**
# 并给出**在这张表上真的做得到**的改法（AGENTS.md：做不到的建议比不给更糟）。
#
# 未登记的列按 sum 放行 + 一句 stderr，不抛错：注册表是渐进覆盖的，
# 一上来就全拦的结局是 `agg()` 没人敢用、模型退回 `groupby().sum()`——闸等于没有。

#: 「合计」那一行的临时分组键（`by=None` 走这条路）。名字带双下划线，撞不上真实列名；
#: 返回前会被删掉，不会漏进交付物。
_AGG_ALL_KEY = "__agg_all__"

# ---- 判据的**唯一措辞**：`additive` 值 → 这一列该怎么聚合 -------------------
#
# ⚠️ backend 侧 `assistant/pipeline_nodes.py` 的 dataset 节点有**一份镜像**：流水线的
# 确定性取数层做的正是同一件事（按 group_by 求和），而它 import 不到本模块
# （沙箱容器只挂 `backend/sandbox:ro`，反过来 backend 也不该依赖沙箱镜像里的实现）。
# 照 AGENTS.md 里 `_code_like_header` / `RAW_CHART_ATTR` 两次的做法：抄一份判据过去，
# 就同时加一条**拿两侧真函数逐样本对拿**的一致性测试
# （`assistant/test_pipeline_nodes.py::AdditiveParityTest`），不靠注释复述。
PLAN_SUM = "sum"
PLAN_RATIO = "ratio"
PLAN_DISTINCT = "distinct"
PLAN_SNAPSHOT = "snapshot"
PLAN_UNREGISTERED = "unregistered"


def additive_plan(additive):
    """注册表登记的 `additive` → 这一列该怎么聚合（见上面那段镜像说明）。

    没登记（`None` / 空串 / 拿不到定义）一律回 `PLAN_UNREGISTERED`：注册表是渐进覆盖的，
    未登记按 sum 放行 + 一句说明，一上来全拦的结局是这道闸没人敢用。
    """
    a = str(additive or "").strip().lower()
    if not a:
        return PLAN_UNREGISTERED
    if a == PLAN_DISTINCT:
        return PLAN_DISTINCT
    if a == PLAN_SNAPSHOT:
        return PLAN_SNAPSHOT
    if a == PLAN_RATIO:
        return PLAN_RATIO
    return PLAN_SUM                      # "sum" 与注册表将来可能新增的可加型

#: 去重数那条错误文案里「回到明细行做 nunique」要点名的明细列。**只放语义唯一的**，
#: 拿不准的不放——文案里出现一个 df 里没有的列名，模型照做就是再撞一轮。
#: 文案可行性由 `assistant/test_report_kit.py` 的 `AggDistinctTests` / `AggSnapshotTests`
#: 钉住：一条把建议里的代码抠出来**真跑一遍**，一条用 `quoted_names()` 断言
#: 文案里引号中的标识符全都真的在这张表里（表里没有明细列时必须直说「算不出来」）。
_DISTINCT_DETAIL_COLS = {
    "brands": ("brand",),
    "shops": ("shop", "channel"),
    "skus": ("sku", "sku_code"),
    "spus": ("spu",),
    "buyers": ("customer", "buyer"),
    "visitors": ("uv", "visitor"),
    "customers": ("customer",),
    "sessions": ("cid", "session_id"),
    "categories": ("category", "segment"),
}

#: 快照那条错误文案里「收敛到某一个快照日」要点名的日期列，按可信度排序。
_SNAPSHOT_DATE_COLS = ("snapshot_date", "biz_date", "date", "day", "period_end", "month")


def _metric_defs() -> dict:
    """注入的指标定义表。METRICS 是 backend 塞进来的任意结构，一律防御式取值。"""
    _load_metrics_file()          # agent-runner 那条路：首次用到时才读文件
    d = METRICS.get("defs") if isinstance(METRICS, dict) else None
    return d if isinstance(d, dict) else {}


def _metric_columns() -> dict:
    """本次导出的「列名 → metric id」映射（由各数据集的 column_metrics 合并而来）。"""
    _load_metrics_file()
    c = METRICS.get("columns") if isinstance(METRICS, dict) else None
    return c if isinstance(c, dict) else {}


def _metrics_truncated_note() -> str:
    """注册表下发被截断时，给「没登记」那句话补一条免责说明；没截断回空串。

    ⚠️ 这是「回给模型的东西被截断必须留标记」那条约定的**变体：标记发了、没人读**
    （M6，2026-08-02 修）。backend 的 `_sandbox_metrics_payload` → `runner.normalize_metrics`
    一路都规规矩矩地打了 `truncated` / `defs_total` / `columns_total`，而本模块的
    `_metric_defs` / `_metric_columns` 只取 `defs` 与 `columns`，全文没有一处读那三个标记。

    后果是**一句错话**：真被截掉的那条指标在 `agg()` 眼里就是「没登记」，于是它对一列
    明明登记为 distinct / snapshot 的数说「按 sum 处理」——闸没拦住是一回事，
    还反过来告诉模型「这一列没人登记过」，模型据此放心用了那个和。
    下发体离上限（`runner.METRICS_MAX_BYTES`）还有多远**不在这里写数**（2026-09-16 审计 B-7：这里原先手抄的
    是 2026-08-02 的数，后来真发出去的那份涨到了它的两倍多，注释还在说「不远了」）——
    跑 `common/test_metrics_registry.py::SandboxPayloadTest.test_payload_is_json_serializable_and_not_bloated`，
    它每次都把 `run_pandas_analysis` 真发出去的那份的实测字节与占比打出来。

    所以不改判定（口径的唯一出处仍是 backend），只把话说清楚：这一列**可能**其实已登记。
    """
    _load_metrics_file()
    if not isinstance(METRICS, dict) or not METRICS.get("truncated"):
        return ""
    got = len(_metric_defs())
    total = METRICS.get("defs_total")
    scale = f"（{got}/{total} 条）" if isinstance(total, int) and total > 0 else f"（收到 {got} 条）"
    cols_total = METRICS.get("columns_total")
    if isinstance(cols_total, int) and cols_total > len(_metric_columns()):
        scale += f"，列映射也只收到 {len(_metric_columns())}/{cols_total} 条"
    return (
        f"⚠️ 注册表下发被截断{scale}，**该列可能实际已登记**、只是这次没发过来——"
        "拿不准就用 metrics={'列名': '指标id'} 显式点名，或者别把这个合计写进结论。"
    )


def _metric_label(mid, spec=None):
    """错误文案里指标的自称：「id（中文名）」。没有中文名就只写 id。"""
    spec = spec if isinstance(spec, dict) else _metric_defs().get(mid)
    label = str((spec or {}).get("label") or "").strip()
    # 用 ` = ` 不用括号：中文名本身常自带括号（「上榜品牌数（区间去重）」），
    # 再套一层就成了「id（名（口径））」，读的人分不清哪个括号配哪个。
    return f"{mid} = {label}" if label else str(mid)


def _cols_hint(cols, limit=12):
    """文案里列一遍**这张表真有的**列名。截断也要留标记，理由同全站那条约定。"""
    head = "、".join(str(c) for c in list(cols)[:limit])
    return f"{head}…（共 {len(cols)} 列）" if len(cols) > limit else head


def _agg_keys(by, cols):
    """`by=` 归一成分组键列表。None / [] = 全表合计（走一个临时常量键）。"""
    if by is None:
        return []
    if isinstance(by, str):
        by = [by]
    if hasattr(by, "tolist"):
        by = by.tolist()
    if not isinstance(by, (list, tuple)):
        raise ReportKitError(
            f"agg(by=) 要一个列名或列名列表，拿到的是 {type(by).__name__}；"
            f"要全表合计就传 by=None。这张表的列：{_cols_hint(cols)}。"
        )
    keys = [str(k) for k in by]
    missing = [k for k in keys if k not in cols]
    if missing:
        raise ReportKitError(
            f"agg(by=) 里这几列不在表里：{'、'.join(missing)}。"
            f"这张表的列：{_cols_hint(cols)}。"
        )
    dup = [k for i, k in enumerate(keys) if k in keys[:i]]
    if dup:
        raise ReportKitError(f"agg(by=) 里有重复的分组列：{'、'.join(sorted(set(dup)))}。")
    return keys


def _agg_values(df, values, keys, cols):
    """`values=` 归一成待聚合列列表。不传 = 所有非分组的**数值**列。

    不传时把 distinct / snapshot 列也一并带上是**故意的**：它们会在下一步抛错，
    把「这张表里有不能加的列」这件事顶到模型脸上，而不是替它悄悄跳过——
    悄悄跳过就是「区间品牌数那一列凭空消失了，没人知道为什么」。
    """
    import pandas as pd

    if values is None:
        vals = [c for c in cols
                if c not in keys and pd.api.types.is_numeric_dtype(df[c])]
        if not vals:
            raise ReportKitError(
                f"agg() 在这张表里找不到可聚合的数值列（列：{_cols_hint(cols)}；"
                f"分组列 {('、'.join(keys) or '无（全表合计）')}）。"
                "先确认取数那一步真的有数（print(df.dtypes)），"
                "或者用 values=['列名', ...] 点名要聚合哪几列。"
            )
        return vals
    if isinstance(values, str):
        values = [values]
    if hasattr(values, "tolist"):
        values = values.tolist()
    if not isinstance(values, (list, tuple)) or not values:
        raise ReportKitError(
            f"agg(values=) 要一个非空的列名列表（不传就是全部数值列），"
            f"拿到的是 {type(values).__name__}。这张表的列：{_cols_hint(cols)}。"
        )
    vals, seen = [], set()
    for v in values:
        name = str(v)
        if name in seen:
            continue
        seen.add(name)
        vals.append(name)
    missing = [v for v in vals if v not in cols]
    if missing:
        raise ReportKitError(
            f"agg(values=) 里这几列不在表里：{'、'.join(missing)}。"
            f"这张表的列：{_cols_hint(cols)}。"
        )
    both = [v for v in vals if v in keys]
    if both:
        raise ReportKitError(
            f"agg() 里 {'、'.join(both)} 既是分组列又要被聚合：分组列是维度、"
            "聚合列是度量，二选一（要按它分组就从 values= 里去掉）。"
        )
    return vals


def _agg_metric_map(cols, metrics):
    """列名 → metric id。显式 `metrics=` 覆盖注入的 `METRICS["columns"]`。

    **未登记的 metric id 当场抛错**（同 `tools._sandbox_norm_params` 那条规矩）：
    模型是特意写下这个 id 的，静默回落成 sum 等于把它写的口径悄悄换掉，
    而它拿到的数看起来完全正常。
    """
    defs = _require_loaded_metric_defs()
    mapping = {str(k): str(v) for k, v in _metric_columns().items() if v}
    if metrics is None:
        return mapping
    if not isinstance(metrics, dict):
        raise ReportKitError(
            f"agg(metrics=) 要一个 {{列名: metric id}} 的字典，拿到的是 {type(metrics).__name__}；"
            "不传就用随包/后端下发的映射（print(report_kit.metrics()['columns']) 可以看；"
            "**别写 report_kit.METRICS['columns']**——Agent 执行环境里它是懒加载的，"
            "没人碰过之前恒为空，直接下标会 KeyError，而那句报错读起来像「这次没有口径表」）。"
        )
    for k, v in metrics.items():
        name, mid = str(k), str(v or "")
        if not mid:                      # 显式置空 = 「这一列别按注册表算」，按未登记走 sum
            mapping.pop(name, None)
            continue
        if mid not in defs:
            near = [d for d in sorted(defs) if name and name in d]
            raise ReportKitError(
                f"agg(metrics=) 里「{name}」指到的 metric id「{mid}」不在本次下发的指标表里"
                f"（共 {len(defs)} 条定义，print(sorted(report_kit.metrics()['defs'])) 能全看）。"
                + (f"名字里带「{name}」的有：{'、'.join(near[:5])}。" if near else "")
                + f"拿不准就把「{name}」这一项从 metrics= 里删掉——那一列会按 sum 处理，"
                "并在 stderr 说明「没有登记指标」。"
            )
        if name not in cols:
            _stderr(
                f"[report_kit] ⚠️ agg(metrics=) 给「{name}」登记了指标，但这张表里没有这一列"
                f"（现有列：{_cols_hint(cols)}），这一项本次不起作用。"
            )
        mapping[name] = mid
    return mapping


def _distinct_hint(cols, col, by):
    """去重数列的改法：只说这张表上**真的做得到**的那一条。"""
    low = col.lower()
    cands = []
    if low.endswith("s"):
        cands.append(col[:-1])
    for suf in ("_count", "_cnt", "_num", "_nunique", "_distinct", "_uv"):
        if low.endswith(suf):
            cands.append(col[: -len(suf)])
    cands.extend(_DISTINCT_DETAIL_COLS.get(low, ()))
    detail = next((c for c in cands if c and c in cols), "")
    if detail:
        how = (f"df.groupby({by!r})[{detail!r}].nunique()" if by
               else f"df[{detail!r}].nunique()")
        return f"改法：回到明细行对「{detail}」做去重计数：{how}。"
    return (
        f"而这张表里没有可以拿来去重的明细列（现有列：{_cols_hint(cols)}），"
        "所以区间去重数在这份数据上**算不出来**：要么换成带明细行的数据集再 nunique，"
        "要么直接引用预制工具给的区间口径（它就是去重后的那个数）。"
    )


def _snapshot_date_col(cols):
    """这张表里当快照日用的那一列（按可信度取第一个存在的），没有就返回空串。

    **闸与文案必须认同一列**：`_snapshot_hint` 指着哪一列让模型收敛，
    `_snapshot_scope_ok` 就得按哪一列判放行。各查各的话，模型照建议筛完再调一次
    会原地撞回同一条错误——AGENTS.md 那条「同一条规则落在两处实现就配一致性测试」，
    这里直接合并成一个函数，从根上没有第二份判据。
    """
    return next((c for c in _SNAPSHOT_DATE_COLS if c in cols), "")


def _snapshot_scope_ok(df, date_col, keys):
    """这次聚合是不是**没有跨快照日**？返回 (放行?, 给 stderr 的一句说明)。

    注册表对 snapshot 的原话是「同一快照日内跨仓库/跨货品可加、**跨快照日**绝不可加」
    ——所以一律拒绝是拒过头了，而且会把报错文案里那条正解变成死循环：
    2026-08-01 实测，照「先 df = df[df['snapshot_date'] == df['snapshot_date'].max()]
    再 agg」做完，agg() 只看 additive 元数据、照样抛同一条错，模型只能在这条建议上
    原地打转（AGENTS.md：做不到的建议比不给更糟）。放行的两种情形都真的没跨期：
      ① 快照日期列在 by= 里 —— 每一组天然只含一天；
      ② 整张表只有一个快照日 —— 就是收敛过之后的样子。
    """
    if not date_col:
        # 没有日期列时**不放行**：看不见的东西不能假设它只有一天。
        # 这条路上的文案让模型把日期列一起导出来，那是做得到的。
        return False, ""
    if date_col in keys:
        return True, f"分组列里有「{date_col}」，每组只含一个快照日"
    try:
        days = df[date_col].dropna().unique()
    except (TypeError, ValueError, KeyError):
        return False, ""
    if len(days) == 1:
        return True, f"整张表只有一个快照日（{date_col}={days[0]}）"
    return False, ""


def _snapshot_hint(cols, col, by):
    """时点快照列的改法：只给这张表上**真的跑得通**的写法。"""
    date_col = _snapshot_date_col(cols)
    if date_col:
        # ①②都是「让这次聚合不跨快照日」，做完再调 agg() 能过（_snapshot_scope_ok 放行）。
        # 刻意**不再**给 `df.sort_values(x).last()`：by=None 时它压根不是合法 pandas
        # （DataFrame.last 要一个时间偏移量参数，实测 TypeError: last() missing 1
        # required positional argument: 'offset'），照着写就是白烧一轮。
        tail = (f"③ 要每组最后一个快照（不是求和）——"
                f"df.sort_values({date_col!r}).groupby({by!r}).last()。" if by else "")
        return (
            f"改法：先让这次聚合**不跨快照日**，再调一次 agg 就能过——"
            f"① 只看最新那天的存量：df = df[df[{date_col!r}] == df[{date_col!r}].max()]；"
            f"② 要按快照日看趋势：把它放进分组列 agg(df, by=[{date_col!r}"
            + (f", {by!r}" if by else "") + "], ...)（每组一天，组内跨仓库/跨货品相加是合法的）。"
            + tail
        )
    return (
        f"而这张表里没有快照日期列（现有列：{_cols_hint(cols)}），没法按快照日收敛："
        "请在导出时把快照日期列一起带上，再按「只取一个快照日」的写法算。"
    )


def _ratio_columns(col, spec, mapping, cols, keys):
    """比率列的分子分母**列名**（注册表里存的是 metric id，要反查到本次这张表的列）。"""
    num_id = str(spec.get("numerator") or "")
    den_id = str(spec.get("denominator") or "")
    rev: dict = {}
    for name, mid in mapping.items():
        if name in cols and name != col and mid not in rev:
            rev[mid] = name
    num_col, den_col = rev.get(num_id), rev.get(den_id)
    if num_col and den_col:
        # ⚠️ 分子分母**本身**是去重数 / 时点量时，「各自求和再相除」是错的：
        # 把去重人数按天相加 = 同一个人算好几遍，分母也一样，比值虚高。
        # 注册表里 cs.inquiry_conv.window_ratio 与 netshop.conv_rate.sku_ratio 正是这种，
        # 它们各自的 note 写的是「按分子分母各自**去重后**重算」而不是求和。
        # 今天没有数据集把这两条登进 column_metrics，所以触发不到——但按「新模块必配
        # AI 双通道」的固定动作，下一个补客服/单品数据集的人登记一下就会静默出错值。
        bad = [(c, i) for c, i in ((num_col, num_id), (den_col, den_id))
               # ⚠️ 走 `_metric_defs()` 而不是 `METRICS["defs"]`：两者取值同义，
               # 但只有前者带 agent-runner 那条路的懒加载。直接读模块常量的话，
               # 在 pi 那条路上这张表恒空，**这道「去重数不许各自求和」的闸恒不触发**。
               if str(_metric_defs().get(i, {}).get("additive") or "") in
               ("distinct", "snapshot")]
        if bad:
            names = "、".join(f"「{c}」（{_metric_label(i)}）" for c, i in bad)
            raise ReportKitError(
                f"agg() 不能替「{col}」（{_metric_label(mapping.get(col, ''))}）重算比率："
                f"它的{names}本身就是去重数 / 时点量，"
                "「各自求和再相除」会把同一个人（或同一批货）算好几遍，分子分母一起虚高。"
                "正解是回到明细行**各自去重**再相除，例如 "
                f"`g = df.groupby({keys or ['分组列']!r}); g['分子明细列'].nunique() / "
                "g['分母明细列'].nunique()`；"
                f"要整体值就直接引用工具/页面已经算好的那个数，别在这张表上重算。"
            )
        return num_col, den_col
    defs = _metric_defs()          # 同上：直接读模块常量在 agent-runner 那条路上恒空
    missing, nowhere = [], []
    for role, mid, got in (("分子", num_id, num_col), ("分母", den_id, den_col)):
        if got:
            continue
        missing.append(f"{role} {_metric_label(mid)}" if mid else f"{role}（注册表里没填）")
        # `from` 空 = 这个 id 在**任何**工具和数据集里都取不到（backend 侧反查真实登记）
        if mid and not (defs.get(mid, {}).get("from") or []):
            nowhere.append(_metric_label(mid))
    head = (f"agg() 不能直接聚合「{col}」（{_metric_label(mapping.get(col, ''))}）："
            "它登记的可加性是 ratio（比率），**比率不能求和也不能求平均**"
            "（六个月 market_share 的算术平均不是区间份额，报告 #［已脱敏］/#53 就是这么错的），"
            "正解是分子分母各自先求和再相除——而这张表里找不到 "
            + "、".join(missing) + f"。这张表的列：{_cols_hint(cols)}。")
    if nowhere:
        # 出路①②在这里是死路：那个数在任何数据集里都导不出来，让模型去导只会白烧轮次。
        # AGENTS.md：做不到的建议比不给更糟——直说这条路走不通，并给真的走得通的那条。
        raise ReportKitError(
            head + f"⚠️ 其中 {'、'.join(nowhere)} **在任何数据集里都取不到**，"
            "所以「把分子分母导出来再算」这条路走不通。"
            f"改成：① 直接引用预制查询工具已经算好的那个比值（别在这张表上重算）；"
            f"② 只要分组维度、不要这个比值，就把「{col}」从 values= 里去掉，"
            + (f"分组仍按 {'、'.join(keys)} 走。" if keys else "其余列照常合计。")
        )
    raise ReportKitError(
        head
        + "三条出路：① 把分子分母两列一起导出来再 agg（`columns` 映射自带 metric id）；"
        "② 这两个数在别的列里的话，用 agg(..., metrics={'那一列': '对应metric id'}) 点出来；"
        f"③ 只要分组维度不要这个比值，就把「{col}」从 values= 里去掉，"
        + (f"分组仍按 {'、'.join(keys)} 走。" if keys else "其余列照常合计。")
    )


def ratio_scale_decide(mid, lo, hi):
    """行级比值 `原列 ÷ (分子/分母)` 的中位数与极值 → (换算倍数, 判定)。

    **判定只有四种**，与下面 `_ratio_scale` 那段注释一一对应：
    `percent`（原列是百分数，×100）、`ratio`（原列就是比值，×1）、
    `unit`（分子分母之间差一个 10 的整数次幂的**单位换算**，如 gmv_wan 是万元而本列是元）、
    `mismatch`（三列多半不同源，按比值输出并当场喊出来）。

    ⚠️ backend 侧 `assistant/pipeline_nodes.py` 有一份镜像（见 `additive_plan` 上面那段），
    由同一条一致性测试逐样本对拿。
    """
    if mid is None or mid <= 0:
        return 1.0, "mismatch"
    if 50 <= mid <= 200:
        return 100.0, "percent"
    if 0.5 <= mid <= 2:
        return 1.0, "ratio"
    # 判据两条缺一不可：**每一行都是同一个倍数**（散的才是真不同源）
    # **且那个倍数是 10 的整数次幂**（万/千/百分位换算只会是这个；orig = 3.7×num/den
    # 这种一致但非整幂的，是换了定义不是换了单位，仍然要喊出来）。
    pow10 = 10.0 ** round(_math.log10(mid))
    if pow10 > 0 and hi <= lo * 1.01 and abs(mid - pow10) <= pow10 * 0.01:
        return pow10, "unit"
    return 1.0, "mismatch"


def _ratio_scale(df, col, num_col, den_col):
    """原列是百分数（45.3）还是比值（0.453）——**用数据自己判，不猜单位**。

    注册表里 `unit` 写 "%" 只说明「这是个百分比指标」，说不清列里存的是哪种形态
    （`market_share` 存的是比值、`own_real_ratio` 曾经存百分数）。猜错就是 100 倍的错，
    而 100 倍的份额在报告里长得跟 #［已脱敏］ 那张「异常高的细分份额」一模一样。
    所以拿行级的 `orig ÷ (num/den)` 取中位数：≈1 说明原列是比值，≈100 说明是百分数。
    两个区间都落不进去 = **分子分母跟这一列根本不同源**（AGENTS.md：新增任何份额/占比列
    前先问一句，分子分母是不是同一批行算出来的），这时按比值输出并当场喊出来。
    """
    try:
        den = df[den_col].astype("float64")
        num = df[num_col].astype("float64")
        orig = df[col].astype("float64")
    except (TypeError, ValueError):
        return 1.0, None
    base = num / den.where(den != 0)
    ratio = orig / base.where(base != 0)
    ratio = ratio[ratio.notna() & (ratio > 0)]
    if ratio.empty:
        return 1.0, None
    mid = float(ratio.median())
    lo, hi = float(ratio.min()), float(ratio.max())
    # 第三种情况（kind="unit"）：**分子分母之间的单位换算**，不是口径不同源。
    # market.avg_price.* 的分子是 gmv_wan（万元）、分母是件数、结果却是元，注册表 note
    # 里明写「分子换算：gmv_wan×10000」——这时行级比值恒为 10000。2026-08-01 实测：
    # 不认这一档的话，［区间客单价］被算成［错误金额］，而 stderr 还告诉模型
    # 「这三列多半不同源、请确认该拿哪两列算」——**诊断本身是错的**，模型只会去换列，
    # 换不出来（那两列就是对的），照 AGENTS.md 的说法这比不给提示更糟。
    scale, kind = ratio_scale_decide(mid, lo, hi)
    if kind in ("percent", "ratio"):
        return scale, mid
    if kind == "unit":
        _stderr(
            f"[report_kit] agg()：「{col}」= {num_col} ÷ {den_col} 之间差一个 ×{scale:g} 的"
            f"**单位换算**（行级比值每一行都是 {mid:.6g}，如分子是万元而本列是元），"
            f"已按「{num_col} 合计 ÷ {den_col} 合计 ×{scale:g}」输出，量纲与原列一致。"
        )
        return scale, mid
    _stderr(
        f"[report_kit] ⚠️ agg()：「{col}」与它登记的分子「{num_col}」÷ 分母「{den_col}」对不上"
        f"（行级比值中位数 {mid:.4g}，正常应当接近 1 或 100）——这三列多半**不同源**"
        "（分子取自 A 口径、分母取自 B 口径，AGENTS.md 第五节那条 ［两套口径的不同结果］ 就是这么来的）。"
        "本次仍按「分子合计 ÷ 分母合计」输出，请先确认这个比值到底该拿哪两列算。"
    )
    return 1.0, mid


def agg(df, by=None, values=None, metrics=None):
    """按注册表登记的**可加性**分组聚合，`df.groupby(by).sum()` 的替代品。

        月度 = agg(月度df, by="month", values=["gmv_wan", "own_gmv_est_wan"])
        区间 = agg(月度df, by=None,    values=["gmv_wan"])        # 全表合计一行

    每一列怎么算由后端注册表说了算（`report_kit.METRICS`，模型改不了）：

    - `sum`（销额/件数/花费）→ 照加；全组都是空值时给 NaN 而不是 0
      （0 和「没有数据」是两回事）；
    - `ratio`（份额/转化率/客单价）→ **自动改成「分子合计 ÷ 分母合计」**，
      绝不对比率求和或求平均；分子分母列不在表里就当场抛错并点名缺哪两个。
      量纲按原列自动对齐（原列是百分数就 ×100；分子是万元而本列是元这种
      **单位换算**按 ×10 的整数次幂还原），每一次换算都写进 stderr；
    - `distinct`（品牌数/访客数这类**已经去重过**的数）→ 当场抛错，
      并给出这张表上做得到的 nunique 改法；
    - `snapshot`（库存现货这类时点存量）→ 注册表的原话是「同一快照日内跨仓库/跨货品
      **可加**、跨快照日**绝不可加**」，所以只在没跨期时放行：整张表只有一个快照日、
      或快照日期列在 `by=` 里（每组一天）。真跨期了才抛错，并给收敛到一天的写法
      ——一律拒绝会让那条正解变成死循环（照着筛完再调，撞回同一条错）；
    - 没登记的列 → 按 sum 处理，并在 stderr 说明一句（注册表是渐进覆盖的，
      不能一上来就全拦，见本节开头那段注释）。

    参数
    ----
    by       分组列（列名或列名列表）。`None` = 全表合计，返回**一行**——
             月度表求区间合计走的就是这条（先剔掉 `partial=True` 的月，AGENTS.md 第五节）。
    values   要聚合的列名列表。不传 = 所有非分组的数值列（含不能加的那些，
             它们会抛错——这是**故意的**，替你悄悄跳过等于把口径错误藏起来）。
    metrics  `{列名: metric id}` 覆盖注入的映射；给空串表示「这一列不按注册表算」。
             id 不在下发的指标表里当场抛错（不静默回落成 sum）。

    返回一个 DataFrame，**分组列是普通列不是索引**（已 reset_index）：
    `excel()` 默认 `index=False`，返回索引形态的话分组名会在交付物里
    整列消失，而页面上看不出少了什么。
    """
    try:
        import pandas as pd
    except ImportError as exc:  # 沙箱里 pd 一定在；本机跑测试时给一句人话
        raise ReportKitError("report_kit.agg() 需要 pandas（沙箱执行环境里已预置为 pd）。") from exc

    if not hasattr(df, "columns") or not hasattr(df, "groupby"):
        raise ReportKitError(
            f"agg(df=) 要一个 DataFrame，拿到的是 {type(df).__name__}。"
            "先把明细/月度表整理成 DataFrame 再调。"
        )
    cols = [str(c) for c in df.columns]
    defs = _require_loaded_metric_defs()
    keys = _agg_keys(by, cols)
    vals = _agg_values(df, values, keys, cols)
    mapping = _agg_metric_map(cols, metrics)
    explicit_unregistered = {
        str(k) for k, v in (metrics.items() if isinstance(metrics, dict) else ()) if not str(v or "")
    }

    # ---- 先分类，再一次性抛错：拦一列改一列的话，一张表要撞好几轮 ----
    sum_cols, ratio_plan, unknown, bad_distinct, bad_snapshot, bad_unregistered = [], [], [], [], [], []
    for col in vals:
        spec = defs.get(mapping.get(col, ""))
        plan = additive_plan((spec or {}).get("additive"))
        if plan == PLAN_UNREGISTERED:
            if col not in explicit_unregistered and _UNREGISTERED_NON_ADDITIVE_RE.search(col):
                bad_unregistered.append(col)
            else:
                unknown.append(col)
                sum_cols.append(col)
        elif plan == PLAN_DISTINCT:
            bad_distinct.append(col)
        elif plan == PLAN_SNAPSHOT:
            bad_snapshot.append(col)
        elif plan == PLAN_RATIO:
            ratio_plan.append((col, spec))
        else:                                  # PLAN_SUM：可加型
            sum_cols.append(col)

    if bad_unregistered:
        raise ReportKitError(
            f"agg() 拒绝盲目按 sum 聚合疑似去重人数/时点库存列：{'、'.join(bad_unregistered)}。"
            "这些列未在 columns 映射中绑定明确指标 ID，但列名命中去重 UV / 买家数 / 时点库存特征；"
            "请通过 metrics={'列名': '指标id'} 显式指定指标口径（print(sorted(report_kit.metrics()['defs'])) 查看），"
            "或把不可加列从 values= 中移除。"
        )

    if bad_distinct:
        col = bad_distinct[0]
        more = ("同样是去重数的还有：" + "、".join(bad_distinct[1:]) + "。") if len(bad_distinct) > 1 else ""
        raise ReportKitError(
            f"agg() 拒绝聚合「{col}」（{_metric_label(mapping.get(col, ''))}）："
            "它登记的可加性是 distinct（**已经去重过**的个数），"
            "跨行相加会把同一个对象重复计数——报告 #［已脱敏］ 把 trend 里六个月的品牌数"
            "（［各月去重数已脱敏］）加成［错误合计］，而区间并集去重的真值是［区间去重数］。"
            + _distinct_hint(cols, col, keys[0] if len(keys) == 1 else (keys or None))
            + more
            + f"只要别的列的话，把「{col}」从 values= 里去掉即可"
            + (f"（分组仍按 {'、'.join(keys)} 走）。" if keys else "（其余列照常合计）。")
        )
    # 时点快照：**跨快照日**才是错的，同一快照日内跨仓库/跨货品可加（注册表原话）。
    # 所以先看这次聚合到底跨没跨期——不看的话，下面那条「先收敛到一个快照日再 agg」
    # 的建议做完会撞回同一条错误（2026-08-01 实测的死循环，详见 _snapshot_scope_ok）。
    if bad_snapshot:
        okay, why = _snapshot_scope_ok(df, _snapshot_date_col(cols), keys)
        if okay:
            # 顺序不用管：输出列顺序统一按 vals 取（见下面的 out[[c for c in vals]]）。
            sum_cols.extend(bad_snapshot)
            _stderr(
                f"[report_kit] agg()：{'、'.join(bad_snapshot)} 是时点快照量，"
                f"本次{why}，按「同一快照日内可加」放行并求和。"
                "**跨快照日相加是错的**（那是把同一批货算好几遍），"
                "要看变化就按快照日分组画趋势，别把不同快照日的存量加到一起。"
            )
            bad_snapshot = []
    if bad_snapshot:
        col = bad_snapshot[0]
        more = ("同样是时点快照的还有：" + "、".join(bad_snapshot[1:]) + "。") if len(bad_snapshot) > 1 else ""
        raise ReportKitError(
            f"agg() 拒绝聚合「{col}」（{_metric_label(mapping.get(col, ''))}）："
            "它登记的可加性是 snapshot（时点存量快照），跨期相加等于把同一批货数很多次"
            "（把 30 天的现货库存加起来会得到一个 30 倍的库存金额）。"
            + _snapshot_hint(cols, col, keys[0] if len(keys) == 1 else (keys or None))
            + more
            + f"不看它就把「{col}」从 values= 里去掉。"
        )

    # ---- 比率列：解析分子分母（缺列在这里抛错，早于任何计算）----
    ratio_cols = []
    for col, spec in ratio_plan:
        num_col, den_col = _ratio_columns(col, spec, mapping, cols, keys)
        for c in (num_col, den_col):
            if not pd.api.types.is_numeric_dtype(df[c]):
                raise ReportKitError(
                    f"agg()：「{col}」的{'分子' if c == num_col else '分母'}列「{c}」不是数值列"
                    f"（dtype={df[c].dtype}），没法求和。"
                    f"先 df[{c!r}] = pd.to_numeric(df[{c!r}], errors='coerce') 再调。"
                )
        ratio_cols.append((col, num_col, den_col))

    for col in sum_cols:
        if not pd.api.types.is_numeric_dtype(df[col]):
            raise ReportKitError(
                f"agg()：「{col}」不是数值列（dtype={df[col].dtype}），sum 会把字符串首尾相接"
                "拼成一长串（不报错，但那不是合计）。"
                f"先 df[{col!r}] = pd.to_numeric(df[{col!r}], errors='coerce')，"
                f"或把「{col}」放进 by= 当分组维度。"
            )

    # ---- 真正聚合 ----
    work, group_keys = df, list(keys)
    if not group_keys:
        work = df.copy()
        work[_AGG_ALL_KEY] = "合计"
        group_keys = [_AGG_ALL_KEY]
    need = list(dict.fromkeys(sum_cols + [c for _, n, d in ratio_cols for c in (n, d)]))
    # min_count=1：整组都是空值时给 NaN，避免把没导数据当成销量为 0。
    sums = work.groupby(group_keys, dropna=False, sort=False)[need].sum(min_count=1)

    out = pd.DataFrame(index=sums.index)
    for col in vals:
        if col in sum_cols:
            out[col] = sums[col]
    ratio_scales = {}
    for col, num_col, den_col in ratio_cols:
        scale, _ = _ratio_scale(df, col, num_col, den_col)
        ratio_scales[col] = scale
        den = sums[den_col]
        out[col] = sums[num_col] / den.where(den != 0) * scale
    out = out[[c for c in vals]].reset_index()
    if _AGG_ALL_KEY in out.columns:
        out = out.drop(columns=[_AGG_ALL_KEY])

    # ---- 做了什么一律说出来：口径改写不能是静默的 ----
    if unknown:
        _stderr(
            f"[report_kit] agg()：{'、'.join(unknown)} 没有登记指标，按 sum 处理。"
            "如果它是比率 / 去重数 / 时点快照，**别用这个结果**——"
            "比率要分子分母各自求和再相除，去重数要回明细行 nunique，"
            "快照要先收敛到某一个快照日。"
            # 「没登记」这句话在注册表被截断时是**错的**（那一列可能已登记、只是没发过来），
            # 所以截断时必须当场声明，见 _metrics_truncated_note 的整段说明。
            + _metrics_truncated_note()
        )
    for col, num_col, den_col in ratio_cols:
        # 倍数写进同一句里：单位换算那句 stderr 在上面几行，只看这一句的话
        # 「gmv_wan 合计 ÷ qty_mid 合计」会被读成［未换算值］（差 10000 倍的客单价）。
        scale = ratio_scales.get(col, 1.0)
        times = f" ×{scale:g}（分子分母之间的单位换算）" if scale != 1.0 else ""
        _stderr(
            f"[report_kit] agg()：「{col}」是比率，已按「{num_col} 合计 ÷ {den_col} 合计"
            f"{times}」重算（不是对各行比率求平均）。"
        )
    return out


# ----------------------------------------------------------------------
# 表头语言：交付物的表头一律中文业务名
# ----------------------------------------------------------------------
#
# Excel 交付时自动翻译已知列，未知代码列名要求显式指定中文表头。

#: 内部列名 → 中文表头。**只收语义唯一、不会译歪的**：
#: 拿不准的（basis / scope / source / merged / partial 这类）刻意不放进来，
#: 让它走抛错那条路由模型按上下文起名——一个似是而非的中文表头比英文更糟，
#: 它会让读报告的人以为自己看懂了。带单位的列（gmv_wan 是万元、
#: avg_response_secs 是秒）把单位写进表头，不写单位的表头等于没口径。
COLUMN_LABELS = {
    # 时间
    "date": "日期", "month": "月份", "day": "日期", "week": "周",
    "shipped_date": "发货日期", "snapshot_date": "快照日期", "consult_time": "咨询时间",
    "period_start": "起始日期", "period_end": "结束日期", "biz_date": "业务日期",
    "ordered_at": "下单时间", "expect_arrive_at": "预计到货时间",
    # 主数据 / 维度
    "shop": "店铺", "channel": "店铺/渠道", "warehouse": "仓库", "warehouse_type": "仓库类型",
    "brand": "品牌", "category": "分类", "custom_category": "自定义品类",
    "category_big": "货品大类", "category_mid": "货品小类", "category_sub": "货品细分类",
    "cat1": "一级类目", "cat2": "二级类目", "cat3": "三级类目", "segment": "细分品类",
    "product_code": "货品编号", "product_name": "商品名称", "article_no": "货号",
    "sku": "SKU", "sku_code": "SKU编码", "sku_name": "SKU名称",
    "spu": "SPU", "spu_name": "SPU名称", "jd_sku": "京东SKU",
    "supplier_short": "供应商", "business_unit": "事业部",
    "order_no": "订单号", "online_order_no": "网店订单号", "po_no": "采购单号",
    # 销售 / 交易
    "sales": "销售额", "amount": "金额", "quantity": "数量", "qty": "数量",
    "orders": "订单数", "buyers": "成交客户数", "aov": "客单价", "unit_price": "件单价",
    "cost": "成本", "rank": "排名",
    # 2026-09-21 对话表格产物补充（系统表格产物工具行键，
    # 逐个核过全仓同名列都是同一个意思）：`lines` 只在 get_sales_summary / ERP 销售明细出现（ERP 销售明细的行数）；
    # `gross_margin_pct` 是 `margin_rate(as_pct=True)` 的百分数；`margin_note` 在工具与
    # `erp.metrics` 两处都是同一句 MARGIN_REVERSED_NOTE。
    # ⚠️ `gross_profit` **刻意不收**：`erp.metrics`（页面口径 / erp_combo 数据集）里它是
    # **毛额口径**（发货额−发货成本、不扣退货，与 net_profit 并列），而销售汇总口径里却是扣了
    # 退货之后的 amount−cost——同一个列名两个相反的意思，正是本表头部那条原则要挡的。
    # 对话表格里那一列的中文名（「净毛利」）是**那个工具的口径事实**，挂在
    # 对应表格产物的 `label_overrides` 上，不进这张通用表。
    "lines": "明细行数", "gross_margin_pct": "毛利率(%)", "margin_note": "毛利率说明",
    # 流量 / 转化
    "visitors": "访客数", "uv": "访客数", "pv": "浏览量", "uv_value": "UV价值",
    "search_exposure": "搜索曝光量", "search_clicks": "搜索点击量",
    "exposure_count": "曝光次数", "exposure_people": "曝光人数",
    "add_cart_qty": "加购件数", "add_cart_buyers": "加购人数", "add_cart_amount": "加购金额",
    # 推广
    "plan_id": "计划ID", "plan_name": "推广计划", "unit_id": "单元ID", "unit_name": "推广单元",
    "impressions": "展现量", "clicks": "点击量", "spend": "花费",
    "direct_orders": "直接订单数", "direct_amount": "直接成交额",
    "indirect_orders": "间接订单数", "indirect_amount": "间接成交额",
    "total_orders": "总订单数", "total_amount": "总成交额",
    # 2026-09-21 同上：`ad_spend` 是网店日表的推广花费（`get_netshop_performance` 与 `rows_netshop_rows`
    # 数据集同一列）；`roi` 译成缩写本身，只去掉「代码列名」的样子、不替它下口径定义。
    "ad_spend": "推广花费", "roi": "ROI",
    # 库存 / 库龄
    "stock_value": "库存金额", "age_days": "库龄天数", "bucket": "库龄分桶",
    "on_hand_qty": "现货数量", "available_qty": "可用数量", "available_amount": "可用金额",
    "purchase_in_transit": "采购在途", "sellable_days": "可售天数", "out_30d": "近30天出库",
    # 客服
    "cs_name": "客服", "cs_group": "客服分组", "customer": "顾客", "cid": "会话ID",
    "avg_response_secs": "平均响应时长(秒)", "duration_min": "会话时长(分钟)",
    "customer_msgs": "顾客消息数", "cs_msgs": "客服消息数",
    "satisfaction": "满意度", "consult_type": "咨询类型", "skill_group": "技能组",
    # 市场
    "gmv_wan": "GMV(万元)", "own_gmv_est_wan": "自有GMV估算(万元)",
    "own_gmv_real_wan": "自有真实销额(万元)", "market_share": "市场份额",
    "avg_price": "均价", "brands": "品牌数", "covered_days": "覆盖天数",
    # 展示物料（商品媒体元数据，来自 `get_netshop_sku_attributes` / `get_netshop_product_detail`）：只用于展示，不参与任何计算
    "thumb_b64": "图片", "item_url": "商详链接", "image_missing": "缺图",
    "is_own": "是否自有店铺",
}

#: 「这个表头是代码里的列名」的判据。三条任一命中：
#: ① 含下划线（snake_case 只可能来自代码）；② 纯 ASCII 且小写字母开头的标识符
#: （month / sessions / sku / avgResponse）；③ **含中文却又用下划线拼**
#: （「估算销售额_元」，见 `_code_like_header` 里的注释）。
#: 反过来**不会误伤**的几类：带中文的（「销售额(万元)」）、全大写缩写（SKU / GMV / ROI）、
#: 大写开头的专有名词（Bosch / Top 10）、日期与数字（2026-07）——报表里这几类都合法。
_IDENT_HEADER_RE = _re.compile(r"[a-z][A-Za-z0-9]*")
#: 中日韩表意文字（含扩展 A 与兼容区）。判「这个表头里有中文」用，比 `not isascii()` 准：
#: 「«x»」「→」这类符号同样不是 ASCII，但它们不是中文，不该走中文那条判据。
_CJK_RE = _re.compile(r"[㐀-䶿一-鿿豈-﫿]")


def _code_like_header(text):
    t = str(text or "").strip()
    if not t:
        return False
    core = t.replace(" ", "")
    if not t.isascii():
        # 含中文却用下划线拼单位/限定语：「估算销售额_元」「转化率_%」「访客数_估算」。
        # 2026-07-31 报告 #［已脱敏］ 实测：被这道闸打回两次之后，模型学到的是「加个中文字就行」
        # ——那几个表头含中文、`isascii()` 为 False，从前直接放行。根因是原来的报错文案
        # 只说「要中文业务名」，没说单位怎么写，于是它拿下划线接着拼。
        # 判据刻意写窄：**必须同时**含中文与下划线才算。中文业务表头本来就不该出现 `_`
        # （单位写在圆括号里：「销售额(万元)」），而纯中文、中文+括号+百分号、
        # 「SKU」「Top 10」「2026-07」这些一律不沾——一条开始乱叫的检查的结局是被人整个关掉。
        return "_" in core and bool(_CJK_RE.search(core))
    if "_" in core:
        return True
    return bool(_IDENT_HEADER_RE.fullmatch(core))


def _vocab_label(name):
    """词表查一个列名（原样 → 小写），查不到回 None。

    **两档共用这一个查法**：严格档 `_resolve_headers` 与软档 `column_label`
    对同一个列名必须给出同一个中文名（对拿用例 `test_report_kit.ColumnLabelSoftTests`），
    查法各写一份的话，哪天一边加了「去空格」另一边没加，两处表头就静默分叉。
    """
    return COLUMN_LABELS.get(name) or COLUMN_LABELS.get(name.lower())


def column_label(name):
    """列名 → 给人看的表头（**软档**：译不出就原样返回，从不抛错）。

    与 `_resolve_headers`（严格档，交付物出口）同一张词表、同一个查法（`_vocab_label`）：
    词表命中 → 中文；已是中文 / 不像代码列名 / 词表里没有 → 原样。

    给**小特对话里的表格产物**用（2026-09-21，契约
    `<内部规范路径>` 2.2）：
    `assistant.service._table_artifact_from_rows` 与 `assistant.tools._sandbox_artifacts`
    经 `from sandbox import report_kit` 调它，把结果写进产物的 `labels`。
    **为什么是软档**：聊天是兜底场景，一张表译不全不该拖垮整轮回答——严格档的「当场抛错
    逼模型起名」只在交付物出口有意义（模型当轮还能改）；对话里那张表是工具现成返回的，
    没有人能当场去改它的列名。
    """
    text = str(name)
    return _vocab_label(text) or text


#: 报错文案里的正例。给模型看**长什么样**比讲规则管用（#［已脱敏］ 就是只被讲了规则）。
_HEADER_GOOD_EXAMPLES = "「销售额(万元)」「询单转化率(%)」「平均响应时长(秒)」"


def _resolve_headers(columns, explicit, where, skip=()):
    """列名 → 中文表头。显式映射优先，其次词表；仍是代码列名的**抛错**。

    `explicit` 是调用方传的 `columns={"conv_rate": "询单转化率"}`（原列名 → 表头）。
    `skip` 是**展示列**的原列名（image_col / link_col）：它们的值是 data URI 与 URL，
    根本不是给人读的数据列，表头由 kit 自己接管（见 `_media_plan`），不该被这道闸拦下。
    """
    mapping = {}
    for k, v in (explicit or {}).items():
        mapping[str(k)] = str(v)
    skip = {str(s) for s in (skip or ()) if s is not None}
    out, auto, bad, bad_zh = [], [], [], []
    for col in columns:
        name = str(col)
        if name in mapping:
            out.append(mapping[name])
            continue
        label = _vocab_label(name)
        if label:
            out.append(label)
            if label != name:  # 「SKU→SKU」这种没改动的不必报，噪声会把真提醒盖掉
                auto.append(f"{name}→{label}")
            continue
        if name not in skip and _code_like_header(name):
            # 两类分开报：改法不一样（前者要起个中文名，后者只要把 `_单位` 换成 `(单位)`）
            (bad_zh if _CJK_RE.search(name) else bad).append(name)
        out.append(name)
    if bad or bad_zh:
        parts = []
        if bad:
            parts.append(
                f"还是代码里的列名：{'、'.join(bad[:12])}{'…' if len(bad) > 12 else ''}"
            )
        if bad_zh:
            parts.append(
                f"用下划线拼了单位/限定语：{'、'.join(bad_zh[:12])}"
                f"{'…' if len(bad_zh) > 12 else ''}"
            )
        raise ReportKitError(
            f"{where}的表头{'；'.join(parts)}（共 {len(bad) + len(bad_zh)} 个）。"
            f"交付物是给人看的，表头一律**中文业务名 + 圆括号里的单位**，正例：{_HEADER_GOOD_EXAMPLES}"
            "——单位不要用下划线拼（「估算销售额_元」不合格，写成「估算销售额(元)」；"
            "「转化率_%」写成「转化率(%)」），也不要留 month / sessions / conv_rate 这种内部列名"
            "（2026-07-31 报告 #［已脱敏］ 的明细 xlsx 就有 4 个 sheet 是这么倒出去的，用户当场提了；"
            "#［已脱敏］ 被打回后改成「估算销售额_元」，同样不合格）。"
            "两条改法：① 传 columns={'conv_rate': '询单转化率', 'sessions': '接待会话数'}；"
            "② 上一步就 df.rename(columns={...}) 好再交过来。"
            "（数据集的常见列名已内置词表会自动译，这几个是自己算出来的中间列名，只能你来起名）"
        )
    if auto:
        _stderr(
            f"[report_kit] ℹ️ 已按内置词表把 {len(auto)} 个内部列名译成中文表头："
            + "、".join(auto[:8]) + ("…" if len(auto) > 8 else "")
            + "。单位或口径需要写得更清楚（万元 / 仅含所选店铺 / 去重人数）就自己传 columns={原名: 表头}。"
        )
    return out


# ----------------------------------------------------------------------
# 图文表格：SKU / SPU 的缩略图与商详链接
# ----------------------------------------------------------------------
#
# 2026-07-31 连跑的 5 个报告任务（#［已脱敏］~#［已脱敏］）交付物里 SKU/SPU 全是**裸编码**：0 张商品图、
# 0 个可点击链接。交付要求：SKU/SPU 须配图并支持点击跳转。
# 沙箱没有公网、也没挂 media，缩略图由商品主数据媒体列（`thumb_b64`）以 base64 data URI 带进来。
# 跳转目标只有京东商详（`item.jd.com/<sku>.html`，来自系统 `get_netshop_sku_attributes` / `get_netshop_product_detail` 元数据），
# 沙箱侧只认 http(s) 开头的 URL，其余一律不出链接。

#: 缩略图边长（px）。
CELL_IMG_PX = 56
#: **整份交付物的图片体积预算**（字节）。一张 64px 缩略图 base64 后约 5KB。
#: 按 sheet 和段落顺序累计字节，预算只许调小，用尽后只保留链接。
IMAGE_BUDGET_BYTES = 3_000_000


class _ImageBudget:
    """整份文档的图片预算账本：按 sheet / 段 出现顺序计费，用尽之后一律只出链接。

    **一旦用尽就不再让后面的表出图**（而不是「这张太大跳过、下一张小的还能出」）：
    stderr 的说法是「自第 k 张带图表格起只给链接」，那句话只有在单调的口径下才成立；
    跳着砍的话读的人看到的是「有图、没图、又有图」，既解释不了也复现不了。
    """

    def __init__(self, limit):
        self.limit = int(limit)
        self.used = 0
        self.tables = 0          # 到目前为止**带图片列**的表有几张（不含没有 image_col 的）
        self.cut_at = 0          # 从第几张带图表格开始降级（0 = 一张都没降级）

    def take(self, nbytes):
        """给下一张带图表格计费；返回它还出不出图。"""
        self.tables += 1
        if self.cut_at or self.used + nbytes > self.limit:
            if not self.cut_at:
                self.cut_at = self.tables
            return False
        self.used += nbytes
        return True

    def note(self, where):
        """预算用尽时给人 / 给模型看的那一句（stderr 同一份文案）。"""
        return (f"图片预算 {self.limit / 1_000_000:.1f}MB 已用尽，"
                f"自{where}第 {self.cut_at} 张带图表格起只给链接不出图")
#: xlsx 里可点击单元格的字体色（照 netshop/weekly_report.py 的 FONT_SKU_LINK：
#: 微软雅黑 10 号 + 1155CC + 下划线，那是本系统 SKU 明细表用了半年的样式）。
XLSX_LINK_FONT_COLOR = "1155CC"
XLSX_LINK_FONT_NAME = "微软雅黑"
#: 缺图时的占位（`image_missing=True` 的行 `thumb_b64` 就是空串）。
#: 出占位符而不是留空白格：空白格分不清「这个 SKU 没图」还是「这一列写漏了」。
IMAGE_PLACEHOLDER = "无图"

#: 合法的内联图片值。只认 base64 的 data URI —— 见上面的约束 ②。
_DATA_URI_RE = _re.compile(r"^data:image/[A-Za-z0-9.+-]+;base64,")
#: 「这一格就是链接里的那个编码」的判据：≥6 位的纯字母数字，且**整段**出现在 URL 里。
#: 写窄是刻意的：短值（"1"、"A"）几乎必然能在任意 URL 里找到，把链接挂错列比不挂更糟。
_CODE_CELL_RE = _re.compile(r"^[A-Za-z0-9]{6,}$")
#: 空值的几种字面形态。
_EMPTY_TEXTS = ("", "nan", "none", "na", "<na>", "nat", "-", "—", "null")
#: 不出图时仍要抽验多少行的图片列（传错列名/传了外链要照样报错，不能只在小表上生效）。
_IMG_VALIDATE_ROWS = 20
#: 认「哪一列是编码列」时最多扫多少行。认列只需要少量样本，逐行扫几十万行纯属浪费。
_ANCHOR_SCAN_ROWS = 200

# ---- 带图表格的列序（2026-09-17，契约 `<内部规范路径>` 第一节）----

#: 「这一列是商品名」的原列名（rename 之前、与 `columns=` 的键同一套命名）。大小写不敏感。
NAME_COLS = ("name", "sku_name", "spu_name", "product_name", "follow_sku_name", "item_name",
             "商品名", "商品名称", "商品")
#: 「这一列是商品名」的中文表头（`columns=` 显式给名或词表译出来之后的那个名字）。
NAME_HEADERS = ("商品名", "商品名称", "商品", "SKU名称", "SPU名称")


def _col_index(cols, name, where, role, required=True):
    """原列名 → 列下标。名字不在表里就**抛错**。

    静默失效在这里的表现是「图片凭空消失」：模型传了 `image_col="thumb"`（真名叫
    `thumb_b64`），表照样渲染、一张图都没有、一句话都不报——与项目里
    「取数参数写错必须报错，绝不能变成一张空表」是同一类问题。

    `required=False` 只用在一个地方：`excel(image_col=...)` 这种**给整本工作簿兜底**的传法
    ——一本工作簿里常常只有 SKU 那个 sheet 有图，别的 sheet 没这一列是正常的。
    写在某个 sheet / 某一段上的仍然必须存在（那是点名要图，找不到就是写错了）。
    """
    if name in (None, ""):
        return None
    target = str(name)
    for i, c in enumerate(cols):
        if str(c) == target:
            return i
    if not required:
        return None
    raise ReportKitError(
        f"{where} 的 {role}={target!r} 不是这张表里的列名。"
        f"现有列：{'、'.join(str(c) for c in cols[:20])}{'…' if len(cols) > 20 else ''}。"
        f"注意 {role} 传的是**原列名**（rename 之前、与 columns= 的键同一套命名）；"
        "图与链接来自授权导出的商品媒体列 thumb_b64 / item_url——"
        "可通过 `get_netshop_sku_attributes` / `get_netshop_product_detail` 或 "
        "`start_pi_dataset_export` / `run_pandas_analysis` 读取；"
        "两种环境都**没有 datasets(...) 这个函数**。先按 sku 关联好媒体列再传。"
    )


def _blank_text(v):
    """这一格算不算「空」。

    `_BLANK` 要单独判：xlsx 那条路的取值函数 `_xl_cell` 把 NaN / ±inf 换成了 `_BLANK`
    哨兵对象，它 `str()` 出来是 `<blank>`、还是个真值——不认它的话，一行没有图的
    DataFrame 会撞进 `_img_src` 的「不是内联图片」抛错。
    """
    if v is None or v is _BLANK:
        return True
    return str(v).strip().lower() in _EMPTY_TEXTS


def _img_src(value, where):
    """图片单元格取值 → data URI；缺图返回 ""。非 data: 的值一律**抛错**。"""
    if _blank_text(value):
        return ""
    text = str(value).strip()
    if _DATA_URI_RE.match(text):
        return text
    head = text[:60] + ("…" if len(text) > 60 else "")
    if text.lower().startswith(("http://", "https://", "//")):
        raise ReportKitError(
            f"{where} 的 image_col 拿到的是**外链**（{head!r}）："
            "报告要在内网、断网、转发到钉钉之后都能看，外链图床一律打不开，交出去就是一片裂图。"
            "图片只能用授权商品媒体数据中的 thumb_b64（已经是 base64 data URI），"
            "沙箱没有网络也下不到图——别把 image_url / cached_image 传进来。"
        )
    raise ReportKitError(
        f"{where} 的 image_col 拿到 {head!r}，不是内联图片："
        "这一列必须是商品媒体数据中的 thumb_b64（形如 'data:image/png;base64,...'）。"
        "缺图的行那一格是空串，会自动显示成占位符，不用你自己填。"
    )


def _link_url(value):
    """链接单元格取值 → http(s) URL；其余（空、相对路径、javascript:）一律当没有链接。"""
    if _blank_text(value):
        return ""
    text = str(value).strip()
    if text.lower().startswith(("http://", "https://")):
        return text
    return ""


#: 原列名只叫 `name` 的列，只在**带图片或链接**的表里算商品名（审计 LA-07）：
#: 商品媒体表里的商品名列就叫 name（merge 进来的正是它），但计划 / 店铺 / 关键词表里的 name 是别的名字。
_BARE_NAME_COL = "name"


def _name_col(cols, columns, skip, media=True):
    """商品名列的下标（按原列序取第一个命中的）；认不出返回 None。

    两套命名都认：原列名命中 `NAME_COLS`，或**将要显示的表头**命中 `NAME_HEADERS`。
    表头在这里现算（显式 `columns=` 优先、其次词表），**不抛错**——中文表头那道闸
    仍由 `_resolve_headers` 在原来的位置抛，报错先后与改造前一致。
    `media=False`（表上没有认出图片列也没有链接列）时，裸 `name` 不算（见 `_BARE_NAME_COL`）。
    """
    explicit = {str(k): str(v) for k, v in (columns or {}).items()}
    names = {n.lower() for n in NAME_COLS}
    if not media:
        names.discard(_BARE_NAME_COL)
    for ci, col in enumerate(cols):
        if ci in skip:
            continue
        raw = str(col)
        head = explicit.get(raw) or COLUMN_LABELS.get(raw) or COLUMN_LABELS.get(raw.lower()) or raw
        if raw.strip().lower() in names or head.strip() in NAME_HEADERS:
            return ci
    return None


def _column_order(ncols, plan):
    """原列下标的**输出顺序**（已去掉 `drop` 里的列）；返回 None = 原样逐格照出。

    只有真的带了图片列或链接列（`img` / `link` 至少一个认出来了）才重排：
    一张普通表的列序一个字都不动（向后兼容，契约第五节 7）。None 而不是 `range(ncols)`：
    `(columns, rows)` 形态允许行比表头长，原样照出那条路从前就是逐格 enumerate 的。
    """
    drop = plan["drop"]
    if plan["img"] is None and plan["link"] is None:
        return None
    head = []
    for ci in (plan["img"], plan["anchor"], plan["name"]):
        if ci is not None and ci not in drop and ci not in head:
            head.append(ci)
    return head + [ci for ci in range(ncols) if ci not in drop and ci not in head]


def _media_plan(cols, rows, image_col, link_col, where, soft=(), budget=None, columns=None):
    """把 `image_col` / `link_col` 归一成「每行的图与链接 + 链接挂在哪一列 + 列序」的计划。

    列序（`order`，原列下标的输出顺序）：带图片列或链接列时固定为
    **图片 → 编码列（anchor）→ 商品名列（`_name_col`）→ 其余列按原序**，认不出的那一项跳过；
    两样都没有时原序不动。`columns` 只用来认商品名列的中文表头（见 `_name_col`）。

    链接挂在哪一列（`anchor`）：找**值出现在该行 URL 里**的那一列，也就是 SKU 编码列。
    为什么不直接把 URL 那一列显示出来：一整列 `https://item.jd.com/<SKU>.html`
    在报表里没有阅读价值、还把表撑宽；而 xlsx 里浮在单元格上的**图片不是超链接**
    （Excel 点图片不会跳转），所以「点 SKU 编码开商详」是 xlsx 唯一的跳转入口——
    netshop/weekly_report.py 的 SKU 明细表用的正是这个做法（`code_cell.hyperlink = url`
    + FONT_SKU_LINK）。找不到这样一列时**保留** URL 列并渲染成「商详」，
    宁可多一列也不能把链接弄丢。
    """
    img = _col_index(cols, image_col, where, "image_col", "image_col" not in soft)
    link = _col_index(cols, link_col, where, "link_col", "link_col" not in soft)
    urls = [_link_url(r[link]) if link is not None and link < len(r) else "" for r in rows]

    # 图片按「整份交付物的字节预算」判（`IMAGE_BUDGET_BYTES`），不再按行数砍。
    # 这里还留一道**单表硬顶**：一张表自己就吃满整份预算时当场停手，别先把几十 MB 的
    # data URI 拼进内存再由上层扔掉（几十万行明细 + image_col 就是这个形态）。
    srcs, img_bytes, over_single = [], 0, False
    if img is not None:
        cap = budget.limit if budget is not None else IMAGE_BUDGET_BYTES
        for r in rows:
            src = _img_src(r[img], where) if img < len(r) else ""
            img_bytes += len(src)
            if img_bytes > cap:
                over_single = True
                break
            srcs.append(src)
    with_images = img is not None and not over_single
    if with_images and budget is not None:
        with_images = budget.take(img_bytes)
    if img is not None and not with_images:
        # 不出图也要**校验前几行**：传错列（image_url 而不是 thumb_b64）时，
        # 二十万行的明细表同样该在这里报错，而不是等到图真出得来那天才发现。
        for r in rows[:_IMG_VALIDATE_ROWS]:
            if img < len(r):
                _img_src(r[img], where)
        srcs = []       # 几十万条 data URI 全留在内存里就是白白多占几百 MB
    if over_single:
        _stderr(
            f"[report_kit] ℹ️ {where} 这一张表的缩略图就吃满了整份交付物的图片预算 "
            f"{IMAGE_BUDGET_BYTES / 1_000_000:.1f}MB（{len(rows)} 行），"
            "**图片整列略去、只留可点击的链接**（一张 64px 缩略图 base64 后约 5KB，"
            "带满图可能导致工作簿过大）。"
            "要图就先截到 Top N（df.head(200)）再交，全量明细单独出一张不带图的表。"
        )
    elif img is not None and not with_images and budget is not None:
        _stderr(
            f"[report_kit] ℹ️ {where}：{budget.note('本工作簿')}，这张表**图片整列略去、"
            "只留可点击的链接**。要让它出图，就把排在它前面的图文表先收敛到 Top N。"
        )

    anchor = None
    if link is not None and any(urls):
        # 只用前 _ANCHOR_SCAN_ROWS 行**认列**（哪一列是编码列），认出来之后逐行照用：
        # 全表扫是 O(列数 × 行数)，几十万行的明细表光这一步就要好几秒。
        scan = min(len(rows), _ANCHOR_SCAN_ROWS)
        linked = sum(1 for u in urls[:scan] if u)
        for ci in range(len(cols)):
            if ci in (img, link):
                continue
            hit = 0
            for ri in range(scan):
                row = rows[ri]
                if not urls[ri] or ci >= len(row):
                    continue
                text = str(row[ci] or "").strip()
                if _CODE_CELL_RE.fullmatch(text) and text in urls[ri]:
                    hit += 1
            if hit and hit * 2 >= linked:   # 过半的有链接行都对得上，才认它是编码列
                anchor = ci
                break

    bad_links = sum(1 for ri, r in enumerate(rows)
                    if link is not None and link < len(r)
                    and not urls[ri] and not _blank_text(r[link]))
    if bad_links:
        _stderr(
            f"[report_kit] ⚠️ {where} 的 link_col 有 {bad_links} 行不是 http(s) 链接，这些行不出跳转。"
            "商详链接请直接用授权商品元数据（get_netshop_sku_attributes / get_netshop_product_detail）中的 item_url（非京东渠道那一列本来就是空的，"
            "全站只有京东有商详页），别自己拼字符串。"
        )
    drop = set()
    if link is not None and anchor is not None:
        # 编码列已经可点了，就不再让那条 URL 单独占一列；找不到编码列时留着当「商详」列
        # （宁可多一列，也不能把链接弄丢）。
        drop.add(link)
    if img is not None and not with_images:
        # 「只出链接不出图」= 整列略去，而不是留一列空格子或一列重复的「商详」。
        drop.add(img)
    plan = {"img": img, "link": link, "anchor": anchor, "srcs": srcs, "urls": urls,
            "with_images": with_images, "drop": drop, "img_bytes": img_bytes,
            "name": _name_col(cols, columns, {img, link, anchor} - {None},
                              media=img is not None or link is not None)}
    plan["order"] = _column_order(len(cols), plan)
    return plan


def _media_headers(headers, plan):
    """图片列 / 保留下来的链接列的表头由 kit 接管。

    它们是**展示列**（值是 data URI 与 URL），叫 `thumb_b64` / `item_url` 都不是给人读的；
    词表里已经把这两个名字译成「图片」「商详链接」，模型用别的名字时在这里兜底。
    """
    out = list(headers)
    if plan["img"] is not None and _code_like_header(out[plan["img"]]):
        out[plan["img"]] = "图片"
    if plan["link"] is not None and plan["link"] not in plan["drop"] \
            and _code_like_header(out[plan["link"]]):
        out[plan["link"]] = "商详"
    return out


def _resolve_image_budget(image_budget_bytes):
    """`image_budget_bytes=` 归一。**只许往小里调**（见 `IMAGE_BUDGET_BYTES` 的注释）。"""
    if image_budget_bytes is None:
        return IMAGE_BUDGET_BYTES
    try:
        n = int(image_budget_bytes)
    except (TypeError, ValueError):
        raise ReportKitError(
            f"image_budget_bytes={image_budget_bytes!r} 不是整数（单位是字节，"
            f"默认 {IMAGE_BUDGET_BYTES}）。"
        ) from None
    if n <= 0:
        raise ReportKitError(
            f"image_budget_bytes={image_budget_bytes!r} 要是正整数："
            "一张图都不想要就别传 image_col。"
        )
    if n > IMAGE_BUDGET_BYTES:
        raise ReportKitError(
            f"image_budget_bytes={n} 比默认预算 {IMAGE_BUDGET_BYTES} 还大："
            "这个参数**只许往小里调**。调大等于把体积闸关掉，而关掉的后果"
            "（钉钉发不动、内网打开卡住）要到交付那一刻才看得见；"
            "报告图确实需要更多字节，请改 report_kit.IMAGE_BUDGET_BYTES 那个常量并说清理由。"
        )
    return n


#: 交付 xlsx 的表头样式：与两份 xlsx 模板（周会数据报表 / 库存健康度月报）里
#: 手写了半年的那三行「表头 10 加粗白字、底色 4472C4、冻结表头行」一致。
XLSX_HEADER_FILL = "4472C4"
XLSX_HEADER_FONT_COLOR = "FFFFFF"
#: 列宽按内容估，中日韩字符按两个字符宽算，再夹到 [8, 48]。
XLSX_COL_WIDTH_MIN = 8
XLSX_COL_WIDTH_MAX = 48
#: 估列宽时最多看多少行——几十万行的明细表逐行量宽会比写文件本身还慢。
XLSX_WIDTH_SAMPLE_ROWS = 300
#: Excel 的 sheet 名硬限制（31 字符、五个非法字符），超了 openpyxl 直接抛异常。
_SHEET_NAME_BAD = _re.compile(r"[\[\]:*?/\\]")
#: Excel 单表行数硬上限（1,048,576，含表头）。超了写出来的文件 Excel 打不开。
XLSX_MAX_ROWS = 1_048_575
#: 标题横幅 / 副标题 / 分组小节行的样式。照报告 #［已脱敏］ 手搓那份的形态（那是 5 份产物里
#: 排版最好的一份）：第 1 行标题横幅、第 2 行口径说明、空一行、再是表头。
XLSX_TITLE_FILL = "1F3864"
XLSX_TITLE_FONT_SIZE = 13
XLSX_SUBTITLE_FONT_COLOR = "595959"
XLSX_SECTION_FILL = "D9E2F3"
#: sheet 字典形态里认得的键。写错一个字（"subTitle"）就是「排版没生效、也不报错」，
#: 所以未知键**当场抛错**——同 `tools._sandbox_norm_params` 那条规矩。
_SHEET_KEYS = ("title", "subtitle", "data", "sections", "columns", "number_formats",
               "image_col", "link_col")
_SECTION_KEYS = ("title", "data", "columns", "number_formats", "image_col", "link_col")
#: 这两个参数写在 excel() 上时只是「整本工作簿的兜底」，没有那一列的 sheet 自动跳过
#: （一本工作簿里通常只有 SKU 那个 sheet 有图）。见 `_col_index(required=)`。
_ALL_SOFT = frozenset({"image_col", "link_col"})


def _load_safe_cell():
    """优先从同包相对路径 `./common/xlsx_safe.py` 加载 `safe_cell`（不依赖 `sys.path` 预装顶层 `common` 包）。"""
    local_xlsx_safe = os.path.join(os.path.dirname(os.path.abspath(__file__)), "common", "xlsx_safe.py")
    if os.path.isfile(local_xlsx_safe):
        import importlib.util as _ilu
        spec = _ilu.spec_from_file_location("deliverable_spec_xlsx_safe", local_xlsx_safe)
        if spec is not None and spec.loader is not None:
            mod = _ilu.module_from_spec(spec)
            spec.loader.exec_module(mod)
            fn = getattr(mod, "safe_cell", None)
            if callable(fn):
                return fn
    try:
        from sandbox.xlsx_safe import safe_cell  # type: ignore[no-redef]
        return safe_cell
    except ImportError:
        from xlsx_safe import safe_cell  # type: ignore[no-redef]
        return safe_cell


def excel(path, sheets, index=False, columns=None, freeze_header=True,
          image_col=None, link_col=None, image_budget_bytes=None) -> str:
    """把一批表写成交付用的 xlsx，返回写入的路径。

        report_kit.excel(os.path.join(output_dir, "客服质检月报_明细.xlsx"), {
            "月度指标": 月度df,                      # DataFrame / [{列:值}] / (columns, rows)
            "客服明细": 客服df,
        }, columns={"conv_rate": "询单转化率", "sessions": "接待会话数"})

    排版（标题横幅 / 口径说明 / 分组小节 / 数字格式）
    ==============================================
    sheet 的值除了「一张表」，还可以是一个 **dict**：

        report_kit.excel(path, {
            "核心指标": {
                "title": "周会数据报表 - 核心指标周维度对比",   # 第 1 行标题横幅
                "subtitle": "口径：ERP 发货口径，仅含所选店铺", # 第 2 行灰色说明
                "sections": [                                  # 竖着拼进同一个 sheet
                    {"title": "【全渠道销售(ERP发货口径)】", "data": 全渠道df},
                    {"title": "【京东自营店】", "data": 自营df},
                ],
                "number_formats": {"销售额(万元)": "#,##0.00", "询单转化率(%)": "0.00%"},
            },
            "SKU明细": {"data": sku_df, "image_col": "thumb_b64", "link_col": "item_url"},
            "原始明细": 明细df,      # 老写法（值直接是 DataFrame）一字不改地继续工作
        })

    认得的键就上面这些（`title` / `subtitle` / `data` / `sections` / `columns` /
    `number_formats` / `image_col` / `link_col`），写错一个字当场报错。
    `sections` 里每段可以自带 `columns` / `number_formats` / `image_col` / `link_col`，
    不写就继承 sheet 级的。`number_formats` 的键**原列名与译好的中文表头都认**，
    值就是 Excel 的格式串（`#,##0` 千分位、`#,##0.00` 两位小数、`0.0%` 百分比）。

    为什么补这套：报告 #［已脱敏］（周会数据报表）**整份都没用 report_kit**，直接
    `openpyxl.Workbook()` 手搓了 12 个 sheet，于是中文表头那道闸一次都没跑到——
    但反直觉的是，它那份的排版是 5 份产物里最好的（就是上面这个形态）。
    根因不是模型不听话，是 `excel()` 只会平铺 DataFrame、做不了这种排版，
    它只能自己伸手。所以这里把它要的能力补上，而不是禁止手搓。

    SKU / SPU 的 sheet 带图 + 可点击
    ==============================
    `image_col="thumb_b64"` 嵌缩略图、`link_col="item_url"` 给 SKU 编码单元格写超链接
    （蓝色下划线，照 netshop/weekly_report.py 的 FONT_SKU_LINK）。**Excel 里浮在单元格上的
    图片不是超链接**（点图片不会跳转），所以「点 SKU 编码开商详」是 xlsx 唯一的跳转入口；
    写在 `excel(image_col=)` 上是**整本工作簿的兜底**（没有这一列的 sheet 自动跳过，
    一个 sheet 都没用上会在 stderr 提醒）；写在某个 sheet / 某一段上则必须存在，
    找不到当场报错——那是点名要图，静默无图查不出来。
    图片走**整本工作簿自己的一份**体积预算 `image_budget_bytes`
    （默认 `IMAGE_BUDGET_BYTES`，**只许往小里调**），按 sheet / 段出现顺序计费：
    用尽之后的表整列只出链接不出图，并在 stderr 说明。

    几个刻意的取舍：
    - **数值原样写**，要按展示口径收敛就在 pandas 里 round 好再传。
    - **NaN / ±inf 写成空格子**并在 stderr 报一句它们落在哪几列：Excel 里一个
      `nan` 字样比空格子更难解释，而「有多少个空、在哪几列」模型当轮就该知道
      （分母为 0 或 join 没对上，是线上最常见的两种成因）。
    - **只有表头没有数据的 sheet 只警告不抛错**：固定结构的月报里「本期没有退货」
      是真实情况；但**全部 sheet 都是空的**直接抛错——那份工作簿等于没交。
    """
    if not str(path or "").lower().endswith((".xlsx", ".xlsm")):
        raise ReportKitError(f"excel(path=) 要以 .xlsx 结尾，拿到 {path!r}")
    if not isinstance(sheets, dict) or _is_single_sheet_spec(sheets):
        # 单张表 / 单个排版 dict 直接传进来也收（`{"data": df, "title": ...}` 这种形态
        # 与「{sheet名: 表}」长得一样，靠 _is_single_sheet_spec 区分）。
        sheets = {"明细": sheets}
    if not sheets:
        raise ReportKitError("excel(sheets=) 是空的：至少给一个 {sheet名: 表}")

    # 先把所有 sheet 归一并校验完，再动 openpyxl —— 校验中途抛错时不能留下半本工作簿
    # （write_only 的 Workbook 一旦 create_sheet 就开了临时文件，中途 raise 会在 GC 时
    # 吐一堆 "I/O operation on closed file"，把真正的报错淹掉）。
    # 每次调用都是一本新工作簿，所以预算账本也是新的（不带任何跨调用的状态）。
    budget = _ImageBudget(_resolve_image_budget(image_budget_bytes))
    defaults = {"columns": columns, "number_formats": None,
                "image_col": image_col, "link_col": link_col}
    ready, empty_sheets, blanks, used_names = [], [], {}, set()
    media_used = set()      # 顶层的 image_col / link_col 至少在一个 sheet 上真的用上了没有
    for raw_name, data in sheets.items():
        name = _sheet_name(raw_name, used_names)
        spec = _sheet_spec(data, defaults, f"excel() 的 sheet「{name}」")
        sections, total_rows, body_rows = [], 0, 0
        nf_keys, nf_hit = set(), set()
        for si, sec in enumerate(spec["sections"]):
            where = f"excel() 的 sheet「{name}」" + (f"第 {si + 1} 段" if len(spec["sections"]) > 1 else "")
            cols, rows, total = _normalize_table(sec["data"], index=index)
            plan = _media_plan(cols, rows, sec["image_col"], sec["link_col"], where,
                               soft=sec["soft"], budget=budget, columns=sec["columns"])
            media_used |= {r for r, key in (("image_col", "img"), ("link_col", "link"))
                           if plan[key] is not None}
            heads = _resolve_headers(cols, sec["columns"], where + "里",
                                     skip=(sec["image_col"], sec["link_col"]))
            heads = _media_headers(heads, plan)
            # 展示列（图片 / 链接）不计进 NaN 统计：缺图有自己的占位与说明，
            # 混进「分母为 0 或 join 没对上」那条提醒里只会把真问题盖掉。
            skip_cols = {plan["img"], plan["link"]} - {None}
            for row in rows:
                for ci, v in enumerate(row):
                    if v is _BLANK and ci not in skip_cols:
                        head = heads[ci] if ci < len(heads) else f"第{ci + 1}列"
                        blanks[head] = blanks.get(head, 0) + 1
            rows = [[None if v is _BLANK else v for v in row] for row in rows]
            fmts, nf_used = _number_formats(cols, heads, sec["number_formats"], where)
            nf_keys |= {str(k) for k in (sec["number_formats"] or {})}
            nf_hit |= nf_used
            sections.append({"title": sec["title"], "heads": heads, "rows": rows,
                             "plan": plan, "fmts": fmts})
            body_rows += total
            total_rows += total + 1 + (1 if sec["title"] else 0)  # 表头 +（小节标题）
        total_rows += (1 if spec["title"] else 0) + (1 if spec["subtitle"] else 0)
        if nf_keys - nf_hit:
            # 键写错的表现是「那一列没格式」，静默得连线索都没有——报一句，但不抛错：
            # sheet 级的 number_formats 本来就可能覆盖多段里的列，键写全比写准更常见。
            _stderr(
                f"[report_kit] ⚠️ sheet「{name}」的 number_formats 有键没对上任何一列："
                + "、".join(sorted(nf_keys - nf_hit)[:8])
                + "。键可以写原列名，也可以写译好的中文表头（两套都认），别写错字。"
            )
        if body_rows == 0:
            empty_sheets.append(name)
        if total_rows > XLSX_MAX_ROWS:
            # Excel 自己的硬上限是 1,048,576 行；超了 openpyxl 照写不误，交出去的是一个
            # **打不开**的文件（比少几行难查得多）。数据集上限最大 300,000 行，
            # 正常路径撞不到这里，撞到多半是 merge 出了笛卡尔积。
            raise ReportKitError(
                f"excel() 的 sheet「{name}」要写 {total_rows:,} 行（含标题与表头），"
                f"超过 Excel 的 {XLSX_MAX_ROWS:,} 行上限："
                "先确认是不是 merge 成了笛卡尔积；确实要交这么多明细就按维度拆成多个 sheet，"
                "或者只交聚合结果 + 一份 csv。"
            )
        ready.append((name, spec, sections))
    # 顶层传法允许「这张表没这一列就跳过」，代价是列名写错也不吭声——所以一个 sheet 都没用上时
    # 必须喊一句，否则表现就是「图片功能像没生效一样」，而模型完全看不出为什么。
    for role, given in (("image_col", image_col), ("link_col", link_col)):
        if given and role not in media_used:
            _stderr(
                f"[report_kit] ⚠️ excel({role}={given!r}) 在**所有** sheet 里都找不到这一列，"
                "整本工作簿都没有图/链接。列名写的是 rename 之前的原列名吗？"
                "图与链接来自授权商品媒体元数据中的 thumb_b64 / item_url 两列。"
            )
    if len(empty_sheets) == len(sheets):
        raise ReportKitError(
            f"excel(path={os.path.basename(str(path))!r}) 的 {len(sheets)} 个 sheet 全都只有表头、"
            "一行数据都没有：先确认取数那一步真的有数据（print(len(df))），别交一本空工作簿。"
        )

    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    safe_cell = _load_safe_cell()

    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook(write_only=True)  # 明细表可能几十万行，普通模式会把整本工作簿吃进内存
    head_font = Font(bold=True, color=XLSX_HEADER_FONT_COLOR)
    head_fill = PatternFill("solid", fgColor=XLSX_HEADER_FILL)
    head_align = Alignment(horizontal="center", vertical="center")
    title_font = Font(bold=True, size=XLSX_TITLE_FONT_SIZE, color=XLSX_HEADER_FONT_COLOR)
    title_fill = PatternFill("solid", fgColor=XLSX_TITLE_FILL)
    sub_font = Font(size=10, color=XLSX_SUBTITLE_FONT_COLOR, italic=True)
    sec_font = Font(bold=True)
    sec_fill = PatternFill("solid", fgColor=XLSX_SECTION_FILL)
    link_font = Font(name=XLSX_LINK_FONT_NAME, size=10,
                     color=XLSX_LINK_FONT_COLOR, underline="single")
    keep_bufs = []          # 缩略图的 BytesIO 必须活到 wb.save()，否则写出去是坏图
    img_failed = 0

    def _styled(ws, value, font=None, fill=None, align=None, fmt=None, link=None):
        # 公式注入中和（IF-06，2026-09-02）：**所有**落格的值都经过这一个函数，
        # 所以闸挂在这里就等于覆盖了整份 xlsx（表头 / 小节标题 / 明细 / 链接文字）。
        # 值来自模型写的报告与库里的自由文本，以 `= + - @` 开头会在收件人的
        # Excel/WPS 里被解析成公式或 DDE；数值/日期一个字节不动（safe_cell 的语义）。
        # 判据只有同包 `./common/xlsx_safe.py` 的 `safe_cell` 一份，不许在这里另写。
        cell = WriteOnlyCell(ws, value=safe_cell(value))
        if font is not None:
            cell.font = font
        if fill is not None:
            cell.fill = fill
        if align is not None:
            cell.alignment = align
        if fmt:
            cell.number_format = fmt
        if link:
            cell.hyperlink = link
        return cell

    for name, spec, sections in ready:
        ws = wb.create_sheet(name)
        # 各段的列数可以不一样（分组小节常常一段五列一段三列），列宽取各段的最大值。
        per_section = [_col_widths(s["heads"], s["rows"], s["plan"]) for s in sections]
        width_cols = max((len(w) for w in per_section), default=1)
        widths = [XLSX_COL_WIDTH_MIN] * width_cols
        for ws_widths in per_section:
            for ci, w in enumerate(ws_widths):
                widths[ci] = max(widths[ci], w)
        for ci, width in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(ci)].width = width

        # 冻结窗格必须在 append 之前设：write_only 是流式写 XML，sheetView 先落盘，
        # 写完再改一个字段都不会进文件（实测 freeze_panes 静默失效）。所以第一段的
        # 表头在第几行得先算出来：标题 + 副标题 + 空行 +（小节标题）。
        head_row = (1 + (1 if spec["title"] else 0) + (1 if spec["subtitle"] else 0)
                    + (1 if (spec["title"] or spec["subtitle"]) else 0)
                    + (1 if sections and sections[0]["title"] else 0))
        if freeze_header:
            ws.freeze_panes = f"A{head_row + 1}"

        r = 1
        # 标题横幅：write_only 的 worksheet **没有 merge_cells**，所以按
        # netshop/weekly_report.py 里那个块头的做法——首格写字、后面几格只上底色，
        # 视觉上就是一条横幅（也不影响后面按列取数）。
        if spec["title"]:
            ws.append([_styled(ws, spec["title"], title_font, title_fill)]
                      + [_styled(ws, None, None, title_fill) for _ in range(width_cols - 1)])
            r += 1
        if spec["subtitle"]:
            ws.append([_styled(ws, spec["subtitle"], sub_font)])
            r += 1
        if spec["title"] or spec["subtitle"]:
            ws.append([])   # 空行：标题区与表格之间要有呼吸，#［已脱敏］ 那份就是这么排的
            r += 1

        for si, s in enumerate(sections):
            if si:
                ws.append([])
                r += 1
            # 输出列序（`_media_plan` 的 `order`）：图片 → 编码 → 商品名 → 其余。
            heads = [s["heads"][ci] for ci in _out_cols(s["plan"], len(s["heads"]))]
            if s["title"]:
                ws.append([_styled(ws, s["title"], sec_font, sec_fill)]
                          + [_styled(ws, None, None, sec_fill) for _ in range(len(heads) - 1)])
                r += 1
            ws.append([_styled(ws, h, head_font, head_fill, head_align) for h in heads])
            if si == 0 and r != head_row:   # 上面那个预先算出来的行号必须与真正写到的一致
                raise ReportKitError(f"内部错误：sheet「{name}」表头行算成 {head_row}，实际写在 {r}")
            r += 1
            plan, fmts = s["plan"], s["fmts"]
            anchor = plan["anchor"]
            for ri, row in enumerate(s["rows"]):
                src = plan["srcs"][ri] if plan["with_images"] and ri < len(plan["srcs"]) else ""
                url = plan["urls"][ri] if ri < len(plan["urls"]) else ""
                # 行高必须在 append **之前**设：write_only 模式是流式写 XML，
                # 行一旦写出去再改 row_dimensions 不会落到文件里（实测静默无效）。
                if src:
                    ws.row_dimensions[r].height = CELL_IMG_PX * 0.78
                cells, col = [], 0
                for ci in _out_cols(plan, len(row)):
                    v = row[ci] if ci < len(row) else None     # 短行补空格占位，不错位（审计 LA-09）
                    col += 1
                    if ci == plan["img"]:
                        cells.append(_styled(ws, None if src else IMAGE_PLACEHOLDER))
                        if src:
                            buf = _xl_image(src)
                            if buf is None:
                                img_failed += 1
                            else:
                                ws.add_image(buf[0], f"{get_column_letter(col)}{r}")
                                keep_bufs.append(buf[1])
                    elif ci == plan["link"] or (ci == anchor and url):
                        # 链接列（没找到编码列时保留的那一列）显示「商详」；
                        # 编码列则显示编码本身、点它开商详。
                        text = "商详" if ci == plan["link"] else v
                        cells.append(_styled(ws, text, link_font, link=url or None))
                    else:
                        # ⚠️ **没有数字格式的那一支曾经绕过 `_styled`**（2026-09-02 自查抓到）：
                        # 第一版 IF-06 只把闸挂在 `_styled` 里，而这里 `else v` 是**未打格式的
                        # 文本列**的主路径——也就是最可能装着人写的自由文本（备注 / 商品名 /
                        # AI 标注写回的细分品类）的那些列，恰恰一个都没过闸。
                        # 「闸装在够不着的位置」在本仓有判例（rows_market_ranking_entries.scope 那道闸写在
                        # 数据依赖早退的后面，空库下用例照样绿）。所以这一支显式 safe_cell。
                        cells.append(_styled(ws, v, fmt=fmts.get(ci)) if fmts.get(ci)
                                     else safe_cell(v))
                ws.append(cells)
                r += 1
    wb.save(path)
    if img_failed:
        _stderr(
            f"[report_kit] ⚠️ 有 {img_failed} 张缩略图解不开、没能嵌进 xlsx（其余照常写）。"
            "图片只能用商品媒体元数据中的 thumb_b64 原样传，别自己拼 / 截断 base64 串。"
        )
    if empty_sheets:
        _stderr(
            f"[report_kit] ⚠️ xlsx 里这些 sheet 只有表头没有数据：{'、'.join(empty_sheets)}。"
            "本期确实没有这类数据就在口径说明里写明原因（别让人以为是漏导了）；"
            "不是的话回去看那一步的筛选条件。"
        )
    if blanks:
        top = sorted(blanks.items(), key=lambda kv: -kv[1])[:5]
        _stderr(
            f"[report_kit] ⚠️ 有 {sum(blanks.values())} 个格子是 NaN / ±inf，已写成空格子："
            + "、".join(f"「{k}」{v} 个" for k, v in top)
            + "。多半是分母为 0 或 join 没对上（左表有的行右表没有）——"
            "确认是「本来就没有」再交，别让空格子替你回答问题。"
        )
    return path


def _is_sheet_spec(value):
    """这个 dict 是「排版说明」还是「{sheet名: 表}」——靠 data / sections 两个键区分。"""
    return isinstance(value, dict) and any(k in value for k in ("data", "sections"))


def _is_single_sheet_spec(sheets):
    """`excel(sheets=)` 顶层这个 dict 是「单个排版字典」（→ 包成「明细」一张 sheet）吗。

    `_is_sheet_spec` 只看键名，于是 **sheet 恰好叫 `data` / `sections`** 的
    `{sheet名: 表}` 与单个排版字典长得一模一样（2026-09-21 表格产物审计 P3：对话表格标题叫
    「data」时 sheet 名变成「明细」）。消歧只多看一眼值：**`data` / `sections` 的值本身又是
    一个排版字典**时，外层一定是 `{sheet名: 排版字典}`——一个真的排版字典里，`data` 要是一张表、
    `sections` 要是列表，都不可能是另一个排版字典（那种写法今天走下去也是报错）。
    所以这一条只改变「原来会报错 / 被误认」的输入，存量写法（`{"data": df, "title": …}`、
    `{sheet名: df}`）判定一字不变。要稳稳地拿到「sheet 名 = 你给的名字」，就写显式形态
    `{名字: {"data": 表}}`。
    """
    if not _is_sheet_spec(sheets):
        return False
    return not any(_is_sheet_spec(sheets.get(k)) for k in ("data", "sections"))


def _reject_unknown(spec, allowed, where):
    """排版字典里的未知键**当场抛错**。

    写错一个字（`subTitle` / `rows` / `sheets`）的表现是「排版没生效但也不报错」，
    与项目里「未知参数名直接报错，不再原样传入 + 一句 warning」是同一条规矩。
    """
    bad = [str(k) for k in spec if k not in allowed]
    if bad:
        raise ReportKitError(
            f"{where} 的排版字典里有认不出来的键：{'、'.join(bad)}。"
            f"认得的只有 {'、'.join(allowed)}。"
        )


def _sheet_spec(data, defaults, where):
    """sheet 的值 → 归一后的 {title, subtitle, sections:[{title,data,columns,...}]}。

    老写法（值直接是 DataFrame / [{列:值}] / (columns, rows)）走「一段、无标题」这条路，
    行为一字不变——排版能力是**加**上来的，不能让存量报告的写法换个形态。
    """
    if not _is_sheet_spec(data):
        if isinstance(data, dict):
            raise ReportKitError(
                f"{where} 的值是个字典，却既没有 data 也没有 sections。"
                "sheet 的值要么直接是一张表（DataFrame / [{列:值}] / (columns, rows)），"
                "要么是排版字典：{'title': '标题横幅', 'subtitle': '口径说明', 'data': df} "
                "或 {'title': ..., 'sections': [{'title': '【分组小节】', 'data': df}, ...]}。"
            )
        return {"title": "", "subtitle": "",
                "sections": [dict(defaults, title="", data=data, soft=_ALL_SOFT)]}
    _reject_unknown(data, _SHEET_KEYS, where)
    base = {k: (defaults[k] if data.get(k) is None else data[k]) for k in defaults}
    # 「兜底」还是「点名」：写在 excel(image_col=) 上的是给整本工作簿的默认值，
    # 没这一列的 sheet 自动跳过；写在这个 sheet / 这一段上的必须存在。
    base_soft = {k for k in _ALL_SOFT if data.get(k) is None}
    raw_sections = data.get("sections")
    secs = []
    if data.get("data") is not None:
        secs.append(dict(base, title="", data=data["data"], soft=base_soft))
    if raw_sections is not None:
        if not isinstance(raw_sections, (list, tuple)) or not raw_sections:
            raise ReportKitError(
                f"{where} 的 sections 要是一个非空列表，每项形如 "
                "{'title': '【全渠道销售(ERP发货口径)】', 'data': df}。"
            )
        for i, sec in enumerate(raw_sections):
            spot = f"{where} 第 {i + 1} 段"
            if isinstance(sec, dict):
                _reject_unknown(sec, _SECTION_KEYS, spot)
                if sec.get("data") is None:
                    raise ReportKitError(f"{spot} 没有 data（每段都要有自己的表）。")
                secs.append({**{k: (base[k] if sec.get(k) is None else sec[k]) for k in base},
                             "title": str(sec.get("title") or ""), "data": sec["data"],
                             "soft": {k for k in base_soft if sec.get(k) is None}})
            else:
                secs.append(dict(base, title="", data=sec, soft=base_soft))
    if not secs:
        raise ReportKitError(f"{where} 的排版字典里 data 与 sections 都是空的：没有表可写。")
    return {"title": str(data.get("title") or ""),
            "subtitle": str(data.get("subtitle") or ""), "sections": secs}


def _number_formats(cols, heads, mapping, where):
    """{原列名或中文表头: Excel 格式串} → {列下标: 格式串}，外带「命中了哪些键」。

    两套命名都认：模型手里既有 rename 之前的列名，也有 `columns=` 译出来的表头，
    只认一套的话它每次得先猜自己在哪一侧（猜错就是那一列没格式、还不报错）。
    """
    if not mapping:
        return {}, set()
    if not isinstance(mapping, dict):
        raise ReportKitError(
            f"{where} 的 number_formats 要是字典，形如 "
            "{'销售额(万元)': '#,##0.00', '询单转化率(%)': '0.0%'}。"
        )
    out, used = {}, set()
    for ci, raw in enumerate(str(c) for c in cols):
        head = heads[ci] if ci < len(heads) else raw
        for key in (raw, head):
            if key in mapping:
                out[ci] = str(mapping[key])
                used.add(str(key))
                break
    return out, used


def _xl_image(src):
    """data URI → (openpyxl 图片对象, 保活用的 BytesIO)；解不开返回 None。

    单张坏图不该毁掉整份报表（netshop/weekly_report.py 的 SKU 明细表同样是 try/except），
    但**要计数**并在 stderr 汇报——静默跳过就是「这几行为什么没图」查不出来。
    BytesIO 必须由调用方保活到 `wb.save()`：openpyxl 是保存时才去读图片字节的。
    """
    import base64
    import io

    try:
        from openpyxl.drawing.image import Image as XLImage

        buf = io.BytesIO(base64.b64decode(src.split(",", 1)[1]))
        img = XLImage(buf)
    except Exception:   # noqa: BLE001  坏图的形态太多（截断的 base64 / PIL 不认的格式）
        return None
    img.width = img.height = CELL_IMG_PX
    return img, buf


def _sheet_name(raw, used):
    """sheet 名归一：去掉 Excel 不认的字符、截到 31 字符、重名加后缀。

    openpyxl 遇到非法名直接抛异常（一份跑了十分钟的报告就此白跑），
    重名则是**后写的覆盖先写的**——两种都比「悄悄改个名」贵。
    """
    name = _SHEET_NAME_BAD.sub("-", str(raw or "").strip()) or "Sheet1"
    name = name[:31]
    if name in used:
        base = name[:28]
        i = 2
        while f"{base}_{i}" in used:
            i += 1
        name = f"{base}_{i}"
        _stderr(f"[report_kit] ⚠️ sheet 名「{raw}」重复，已改成「{name}」（同名会互相覆盖）。")
    used.add(name)
    return name


def _out_cols(plan, width):
    """一张表**实际写出去**的原列下标，按输出顺序。

    带图 / 链接的表走 `_media_plan` 定下的 `order`；
    其余表原序不动、只去掉 `drop`（`order` 为 None 的那条路与改造前逐字相同）。
    """
    if plan and plan.get("order") is not None:
        return plan["order"]
    drop = plan["drop"] if plan else set()
    return [ci for ci in range(width) if ci not in drop]


def _col_widths(columns, rows, plan=None):
    """按表头与前几行内容估列宽（中日韩字符算两个字符宽），返回**实际写出去那几列**的宽，
    **按输出列序**（带图表格的图片列在第一列，列宽跟着新列序走）。

    图文列必须单独处理：一条 base64 data URI 量出来的「文本宽度」是几万，
    照常估的话那一列直接顶到 XLSX_COL_WIDTH_MAX，整张表被推到屏幕外。
    """
    img = plan["img"] if plan else None
    link = plan["link"] if plan else None
    widths = []
    for ci in _out_cols(plan, len(columns)):
        if ci >= len(columns):
            continue
        head = columns[ci]
        if ci == img:   # 图片列按缩略图宽度定死（Excel 列宽 ≈ 字符数，7px 一个字符）
            widths.append(round(CELL_IMG_PX / 7) + 2)
            continue
        w = _text_width(head)
        if ci != link:  # 保留下来的链接列显示的是「商详」两个字，不是那条 URL
            for row in rows[:XLSX_WIDTH_SAMPLE_ROWS]:
                if ci < len(row):
                    w = max(w, _text_width(row[ci]))
        widths.append(min(XLSX_COL_WIDTH_MAX, max(XLSX_COL_WIDTH_MIN, w + 2)))
    return widths


def _text_width(v):
    if v is None or v is _BLANK:
        return 0
    text = f"{v:,.4f}".rstrip("0").rstrip(".") if isinstance(v, float) else str(v)
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in text)


class _Blank:
    """NaN / ±inf 的占位：与「本来就是 None」区分开，好在 stderr 里报出它们落在哪几列。"""

    __slots__ = ()

    def __repr__(self):
        return "<blank>"


_BLANK = _Blank()


def _xl_cell(v):
    """xlsx 单元格取值：**保留原始数值**，只做「openpyxl 写得进去」的最小归一。
    """
    if v is None:
        return None
    if isinstance(v, bool) or isinstance(v, int) or isinstance(v, str):
        return v
    if isinstance(v, float):
        return _BLANK if (v != v or v in (float("inf"), float("-inf"))) else v
    tname = type(v).__name__
    if tname in ("NAType", "NaTType"):  # pandas 的 pd.NA / pd.NaT
        return _BLANK
    mod = (type(v).__module__ or "").split(".")[0]
    if mod in ("numpy", "pandas") and hasattr(v, "item"):
        try:
            return _xl_cell(v.item())  # np.int64 / np.float32 → 原生 Python 值
        except (ValueError, AttributeError):
            return str(v)
    if isinstance(v, _dt.datetime):
        # openpyxl 写不了带时区的 datetime（"Excel does not support timezones"）：
        # 数据集导出的时间列已经是本地朴素时间，这里只兜住模型自己造的带时区值。
        return v.replace(tzinfo=None) if v.tzinfo else v
    if isinstance(v, (_dt.date, _dt.time)):
        return v
    return str(v)


def _normalize_table(data, index=False):
    """将 DataFrame、Series、字典列表或 (columns, rows) 归一成 Excel 表格。"""
    mod = type(data).__module__ or ""
    if mod.startswith("pandas"):
        frame = data
        if hasattr(frame, "to_frame"):  # Series
            frame = frame.to_frame()
        if index:
            frame = frame.reset_index()
        columns = [str(c) for c in frame.columns]
        rows = [[_xl_cell(v) for v in row] for row in frame.itertuples(index=False, name=None)]
        return columns, rows, len(rows)
    if isinstance(data, tuple) and len(data) == 2:
        columns = [str(c) for c in data[0]]
        rows = [[_xl_cell(v) for v in r] for r in data[1]]
        return columns, rows, len(rows)
    if isinstance(data, list):
        if not data:
            return [], [], 0
        if isinstance(data[0], dict):
            columns, seen = [], set()
            for r in data:
                for k in r:
                    if k not in seen:
                        seen.add(k)
                        columns.append(str(k))
            rows = [[_xl_cell(r.get(c)) for c in columns] for r in data]
            return columns, rows, len(rows)
        return [], [[_xl_cell(v) for v in r] for r in data], len(data)
    raise ReportKitError("excel(data=) 需要 DataFrame / [{列:值}] / (columns, rows)")


def _stderr(line):
    """往 stderr 写一行（沙箱会把 stderr 原样回给模型，带 stderr_truncated 标记）。"""
    import sys

    sys.stderr.write(line + "\n")
