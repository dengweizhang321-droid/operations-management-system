"""表格导出的公式注入中和：**全仓唯一一份** `safe_cell`。

由来（2026-09-02 对抗审查 IF-06）：全仓 `escape_formula` / `_safe_cell` /
写侧 `startswith("=")` / 前缀单引号 / `quotePrefix` **零命中**——也就是说，
页面上任何一个人能键入的自由文本（竞品备注、对标组名、网店配置、7 类映射的 value 列、
库房组组名……），以及**从导入文件带进来的**商品标题、AI 标注写回的细分品类，
都会原样落进导出的 xlsx / csv 单元格。收到文件的人用 Excel/WPS 打开、点一次
「启用」，`=cmd|' /C calc'!A1` 这一族就在他机器上执行了——而这些文件的信任来源是
「我们自己系统导出的」，人点「是」的概率远高于收到一封陌生邮件。

**判据不是「有没有转义」，是「转义只有一份」**：13 个导出站点各写各的必然漏，
所以这里只提供一个函数，各站点改调它（`common/test_xlsx_safe.py` 里有扫描棘轮）。

### 中和手法：前置一个半角单引号

以 `= + - @` 以及 Tab / CR 开头的**字符串**前面加 `'`。Excel/WPS/LibreOffice 见到
前导单引号一律按「这是文本」处理，不再解析成公式或 DDE。数值型（int / float /
Decimal / date / bool / None）**一个字节都不动**——它们本来就不可能是公式。

### 两条刻意的边界

- **看起来就是个数的字符串不加引号**（`"-12.5"` / `"+3"` / `"1e5"`）。
  导出里真的有一批「数被存成了字符串」的列（映射表的 value、定价表的手填列），
  给它们加前导引号会让整列在 Excel 里变成左对齐的文本、还多一个看得见的 `'`
  ——那是一次**每天都会发生**的显示劣化，换来的安全收益是零（纯数字构不成公式）。
  判据是 `float()` 解得出来且不含空白/下划线。
- **真需要写公式的地方不要调这个函数**。本仓今天只有一处（定价表导出的商品链接列，
  `pricing/importers.py` 写的是纯文本 URL，不是 `=HYPERLINK`），所以没有豁免清单；
  以后真要写公式，**在调用点上写清楚为什么**，别去改这个函数。

### 两个入口

- openpyxl：`safe_cell(v)` / `safe_row(seq)` / `safe_append(ws, seq)`。
- pandas / xlsxwriter / csv：`safe_frame(df)`（object 列逐格过）与 `safe_row`。
  沙箱 `report_kit` 与 `assistant.tools` 的导出站点走同一个函数（D 组收口）。
"""

from __future__ import annotations

#: 会让 Excel / WPS / LibreOffice 把整格当成公式或 DDE 起点的首字符。
#: `\t` 与 `\r` 在 CSV 里能把一格拆成两格，后半截又回到这四个字符里，所以一起收。
FORMULA_LEAD_CHARS = ("=", "+", "-", "@", "\t", "\r", "\n")
#: 前导空白之后跟着的公式起手字符（深审 F-08）：`" =1+1"` / `"\n=1+1"` 在部分电子表格软件里编辑回车后照样求值。
_FORMULA_AFTER_SPACE = ("=", "+", "-", "@")

#: 中和用的前缀。**不是 openpyxl 的 `quotePrefix` 样式**：样式只活在 xlsx 里，
#: 而同一份数据还会走 csv / 沙箱产物两条路，那两条路上样式不存在。前缀单引号是
#: 三种消费端（Excel / WPS / LibreOffice）与三种格式（xlsx / csv / xlsm）都认的唯一写法。
QUOTE_PREFIX = "'"


def _looks_numeric(text):
    """`"-12.5"` / `"+3"` / `"1e5"` 这种「数被存成了字符串」的格 → True。

    只有纯数字才放行：`float()` 解得出来、且不含空白与下划线
    （`float("1_0")` 在 Python 里是 10，但在 Excel 里不是数——这里要的是
    「Excel 也会把它当数」的那一族，所以判据比 `float()` 严）。
    """
    if not text or any(ch.isspace() or ch == "_" for ch in text):
        return False
    try:
        float(text)
    except (TypeError, ValueError):
        return False
    return True


def is_formula_lead(value):
    """这一格按今天的规则会不会被中和。扫描棘轮与用例用它，别在业务里判完再自己加引号。"""
    if not isinstance(value, str) or not value:
        return False
    stripped = value.lstrip()
    if stripped != value and stripped.startswith(_FORMULA_AFTER_SPACE):
        # 前导空白 + 公式起手（深审 F-08）；「 -12.5」这种空白后是纯数的不算。
        return not _looks_numeric(stripped)
    if not value.startswith(FORMULA_LEAD_CHARS):
        return False
    return not _looks_numeric(value)


def safe_cell(value):
    """一格的值 → 落格前中和过的值。**非字符串原样返回**（含 None / 数值 / 日期）。

    幂等：已经带前导 `'` 的字符串不会再加第二个（`'` 本身不在 `FORMULA_LEAD_CHARS` 里）。
    """
    if is_formula_lead(value):
        return QUOTE_PREFIX + value
    return value


def safe_row(row):
    """一行的值 → 逐格 `safe_cell`。返回 list（入参是 tuple / 生成器都行）。"""
    return [safe_cell(v) for v in row]


def safe_append(ws, row):
    """`ws.append(row)` 的替身。openpyxl 的普通 worksheet 与 write-only 都能用。"""
    ws.append(safe_row(row))
    return ws


def safe_frame(df, *, columns=None):
    """pandas DataFrame → 逐格中和过的**副本**（原 df 不动）。

    只过 object dtype 的列（数值 / 日期列不可能是公式，过一遍纯属浪费）；
    `columns` 给了就只过这几列。pandas 不在时抛 ImportError——调用方本来就得有它。
    """
    out = df.copy()
    targets = columns if columns is not None else [
        c for c in out.columns if out[c].dtype == "object"
    ]
    for col in targets:
        if col in out.columns:
            out[col] = out[col].map(safe_cell)
    return out
