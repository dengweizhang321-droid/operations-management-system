---
name: xlsx
description: 生成 Excel 明细表、做或改带公式的工作簿（.xlsx / .xlsm）、读改用户传来的表格时用：容器与纯 Python 环境使用 openpyxl / pandas 建表改表（仅在已安装 LibreOffice 的宿主机环境才可调用 scripts/recalc.py 重算公式缓存）。清洗脏表、csv / tsv 转 xlsx、读懂别人表里的公式也用它。交付物不是表格文件时不用。
license: Apache-2.0。改编自 Anthropic 的 xlsx 技能，许可见 LICENSE.txt，改动见 NOTICE
metadata:
  requires:
    bins:
    - python3
---

# Excel 工作簿：建表、公式与校验

> **运行环境边界（重要）**：AI 沙箱容器环境仅保证 Python 标准库 + `openpyxl` / `pandas` / `Pillow`，**未预装 LibreOffice（`soffice`）**。
> - **容器与纯 Python 环境直接可用**：`openpyxl` 读写 `.xlsx`/`.xlsm`、`scripts/symbol_rows.py`、以及通过相对路径引用 `../deliverable-spec/scripts/common/xlsx_safe.py` 防公式注入。
> - **仅限已装 LibreOffice 的宿主机运行**：`scripts/recalc.py`（公式缓存值重算）与 `scripts/office/soffice.py`（老格式 `.xls`/`.ods` 转换）。容器内无 LibreOffice 时用 `pandas`/Python 独立验算公式逻辑并在回复中如实说明未执行 LibreOffice 缓存重算，严禁谎称已重算。

下文的 `<本技能目录>` 是这份 `SKILL.md` 所在的目录（只读）。

## 零、先分清走哪条路

| 要做的事 | 用什么 |
| --- | --- |
| **纯数据明细表**：查出来的数排好版交出去，没有公式 | `openpyxl`，外部文本按文本写入，避免被当作公式 |
| **带公式的工作簿**：测算表、模板、让对方改输入看结果 | `openpyxl` 写 + `scripts/recalc.py` 重算（本技能） |
| **改用户传来的表**、读懂别人表里的公式 | `openpyxl`（本技能） |
| 批量读写大表 | `pandas` |

- 交付物底线见技能 `deliverable-spec`，SKU 明细带缩略图和商详链接。带公式的成品不要只读计算结果再覆盖原表。

## 一、文件放哪儿

- **交给人的文件只放本次的 `out/`，写绝对路径**（`out/` 与 `work/` 同级，见工作区说明）。cwd 是 `work/`，写相对的 `out/x.xlsx` 会落进
  `work/out/`、收不上去。中间文件留在 `work/`。
- 文件名用**中文业务名 + 时间范围**（如 `2026年8月定价测算.xlsx`）。
- `data/` 与用户附件**只读**。要改用户的表，先复制到 `out/` 再改；`recalc.py` 要原地写文件，只读目录里跑不了。
- 一件事写成 `work/` 里的一个 `.py` 再运行，别把整段代码塞进一条 `python3 -c` 命令。

## 二、每份交付物都要做到

- **表头用中文业务名 + 单位**（`销售额(元)`、`转化率(%)`），工作表名也用中文，不超过 31 个字符。内部列名不许出现。
- **数字要有格式**：千分位 `#,##0`、两位小数 `#,##0.00`、百分比 `0.0%`。百分比**存小数**（`0.15` 显示 15.0%，存 `15` 会显示 1500%）。
  年份与长编码（SKU、订单号）按文本写。**每个新公式格都要自己设 `number_format`**，不会自动推断。
- **涨红 `F5222D`、跌绿 `52C41A`**。
- **首行冻结**（`ws.freeze_panes = "A2"`，表头不在第 1 行就冻到表头下面）。
- 字体用默认即可；要指定中文字体用「微软雅黑」。
- **能写公式就别写死结果**：写 `=SUM(B2:B9)`，不要写 Python 算好的合计。假设值单独放有标签的单元格，公式引用它
  （`=B5*(1+$B$100)`，不写 `=B5*1.05`）；可能为 0 的分母加保护。
- **合计口径**：访客数这类去重人数不能跨天 / 跨店相加，比率不能直接求平均——写公式也一样。
  比率用同口径的分子、分母分别汇总后再相除。口径拿不准先核对，无法重算的数在表里注明。
- **每个假设和手填的数字都标来源**（批注或表尾说明列）：来自系统哪个数据、截止哪天，或「用户给的」。
- **做给别人填的模板**：写一句哪些格子能填（可填格用蓝字 `0000FF` + 黄底 `FFFF00`，公式格黑字），给一行示例。
  改现成文件时不要加示例行。
- **用户指定的表名、列名、公式照做**，不要换一套你觉得更好的。
- **改现有文件：照它原来的样式和惯例**，盖过本节其它条目；只写它留给人填的格子，原有公式不动。
- **取到 0 行先怀疑参数**（时间、店铺、编码写错），不要出一张空表并下结论「没有业务」。

## 三、系统数据和外来文本要防公式注入

商品名、买家备注、客服消息这类文本如果以 `=` `+` `-` `@` 开头，Excel 会当公式执行。**数据值一律过 `deliverable-spec/scripts/common/xlsx_safe.py` 的 `safe_cell` 再写**（不假设容器全局 `PYTHONPATH` 存在顶层 `common` 包），只有你自己写的公式直接赋值：

```python
import importlib.util
from pathlib import Path

_safe_path = Path("<deliverable-spec技能目录>/scripts/common/xlsx_safe.py")  # 相对本技能目录为 ../deliverable-spec/scripts/common/xlsx_safe.py
_spec = importlib.util.spec_from_file_location("xlsx_safe", _safe_path)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
safe_cell = _mod.safe_cell

ws.append([safe_cell(v) for v in row])          # 数据
ws["D2"] = "=B2*C2"                             # 自己的公式：不要过 safe_cell，否则变成文本
```

## 四、公式重算（仅限已安装 LibreOffice 的宿主机；容器内未预装）

openpyxl 写公式只存字符串、**没有缓存值**：不重算的话，`pandas`、`load_workbook(data_only=True)` 和部分无公式引擎预览器读到的都是空（桌面 Excel / WPS 打开时会自动重算）。

仅当宿主机环境已安装 LibreOffice 时，运行：

```bash
python3 <本技能目录>/scripts/recalc.py <xlsx 的绝对路径> [超时秒数，默认 30]
```

宿主机 LibreOffice 在一份**副本**上计算，只把算出来的值写回你的文件，然后打印 JSON：

- `status`：`success` 或 `errors_found`；`total_formulas`、`total_errors`；`error_summary` 列出出错的单元格
  （每类最多 100 个，超出看 `locations_truncated`，以 `total_errors` 为准）。
- **`errors_found` 时退出码也是 0**：看 JSON，不要看退出码。改掉点名的格子再跑，直到 `success`。
  认为某个错是原来就有的，要用 `data_only=True` 打开**原始**文件看那一格来证明。
- **只有 `error` 键、没有 `status` = 根本没重算**。AI 容器环境默认未预装 LibreOffice：此时在 Python / `pandas` 中用同一套公式逻辑独立验算并核对引用区间，如实向用户说明「容器内未安装 LibreOffice，公式已由 Python 独立验算，桌面 Excel 打开后自动刷新缓存值」，**绝不要**把没经 LibreOffice 重算的文件说成已完成重算。
- `not_computed`（`success` 时也要看）：LibreOffice 算不了的公式（没有的函数、引用别的工作簿）。这些格子保持原样，
  要等 Excel 打开才有值。依赖它们的公式会报 `#NAME?`，`IFERROR` 包着的会拿到兜底值——如实告诉用户。

**重算全绿只说明公式算得出来，不说明算对了**：范围差一行、引错一列，照样没有错误值。先写两三个公式、重算、
回读对一遍数，再铺开整张表。

```python
from openpyxl import load_workbook

wb = load_workbook(path, data_only=True)        # 只读值用；**这个对象千万别 save**，公式会全部变成常量
print(wb["测算"]["D2"].value)
```

交付前回读合计与关键指标，和你在 pandas 里独立算的数对一下；对不上先查公式。

## 五、选算得动的公式

- 优先 `SUMIFS` `COUNTIFS` `INDEX` `MATCH` `IFERROR` `SUMPRODUCT` 这类老函数。
- `TEXTJOIN` `CONCAT` `IFS` `SWITCH` `MAXIFS` `MINIFS` 能算，但公式里要写成 `_xlfn.TEXTJOIN(...)`，裸写是 `#NAME?`。
- **不要用** `XLOOKUP` `XMATCH` `SORT` `FILTER` `UNIQUE` `SEQUENCE`：这里的 LibreOffice 算不了。查找用 `INDEX`/`MATCH`，
  排序、筛选、去重在 Python 里做完再写值。
- 参数少给（`=ROUND(A1)`）重算不一定报错，Excel 打开时可能提示修复文件。

## 六、openpyxl 的坑

- 读一个测算模型要**打开两次**：默认拿公式串，`data_only=True` 拿缓存值。
- 合并区域只能写左上角那一格。
- `.xlsm` 要 `keep_vba=True`，否则宏丢失。
- 带空格的表名在跨表引用里要加引号：`='假设 输入'!$B$100`。
- **存用户的文件会丢东西**：文本框、形状、切片器、EMF/WMF 图片会没，带格式的批注变纯文本。动手前看一眼压缩包里
  有没有 `xl/drawings/` 的 `<xdr:sp `、`xl/slicers/`、`xl/threadedComments/`、`xl/media/*.emf|wmf`；有就先告诉用户。
- 单元格内局部加粗 / 斜体要 `rich_text=True` 才保得住。
- 新画的图表：`chart.roundedCorners = False`、图例与各标题的 `overlay = False`，有坐标轴的还要
  `chart.x_axis.delete = False`、`chart.y_axis.delete = False`，否则 Excel 可能不画轴或标题压住绘图区。
  用 `DateAxis` 时设 `chart.y_axis.crossAx = 500`。

## 七、读用户传来的表

- 先看有哪些工作表、表头在第几行、有没有合并和公式，再动手。
- Symbol / Wingdings 字体的文字，读出来是存储的字母、不是屏幕上的符号（`µg` 读成 `mg`）。引用单位或要改存这类文件前跑
  `python3 <本技能目录>/scripts/symbol_rows.py file.xlsx`，受影响的行以它打印的为准；没有就不用提。
- 老格式 `.xls` / `.ods`：容器环境未预装 LibreOffice，若用户上传 `.xls` 请提示其另存为 `.xlsx`/`.csv`；仅在已安装 LibreOffice 的宿主机环境可先转成 xlsx 再处理：

```bash
python3 <本技能目录>/scripts/office/soffice.py --headless --convert-to xlsx --outdir <work 的绝对路径> <原文件>
```

- 在已装 LibreOffice 的宿主机调起时只用上面两个脚本（带 `--headless --convert-to`），不要直接以 GUI 方式打开文档。

## 八、回话里写什么

文件名、口径与数据截止时间、重算结果（公式几个、错误几个、有没有算不了的格子）、哪些是假设值、没做到的部分。
