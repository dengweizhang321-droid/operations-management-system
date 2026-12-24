---
name: spu-color-naming
description: 优化京东自营店 / 京东 POP 店某个 SPU 下各 SKU 的「颜色名称」（京东销售属性，商详页选款式的那排按钮）时用：圈出 SPU 全部 SKU、按价格阶梯找出每档的区分卖点，默认最小改动（合规的原名一字不动，只改违规与缺失），统一成半角「|」分段并对齐长度（宽度<50，中文算 2），入仓 SKU 末尾追加「京仓直发」，出一套推荐命名 + 两页 xlsx（命名规划 / 命名规则说明，逐 SKU 写改了什么）。只出方案，不改京东后台；天猫不适用。
metadata:
  requires:
    bins:
    - python3
argument-hint: '[SPU/SKU编号]'
---

# 网店 SPU 颜色命名优化

## 零、适用范围与边界

- **适用**：用户给一个或几个 SPU（或给某个 SKU，让你找它所在的 SPU），要「优化 / 统一 / 规划颜色名称（款式名、规格名）」。店铺限**京东自营店与京东 POP 店**。
- **不适用**：天猫（没有「颜色名称」，只有销售属性 sale_attrs，规则不同——直说本技能不覆盖）；改商品标题、卖点、主图。
- **只出方案，不改京东后台**：系统没有写颜色名称的接口。**绝不说「已修改 / 已提交」**，结尾提醒用户到京东后台（自营走 VC，POP 走京麦）自己改。

## 一、取数

1. **圈 SKU**：调用 `get_netshop_sku_attributes`（结合 `lookup_erp_goods_by_jd_sku`）按 SPU 编码或 SKU 编码查询，用户给的是 SKU 时先查出它的 SPU，再按 SPU 查全量。
   **不许按编码前缀或标题关键词圈 SPU**。结果截断时先按下文导出完整属性数据集，从完整属性表取 SKU 列表。
   要看的列：`color_name`（**当前颜色名，以它为准，不看 sku_name 长标题**）、`sku_name`、`model`、`status`、`final_price`（到手价）/ `jd_price`、`product_attrs` / `short_title` / `selling_point`（找卖点和参数）、`shop`、`attrs_updated_at`。
2. **先说清当前颜色名截至哪天**：
   - 自营店：`attrs_updated_at` 来自亿美自动导入，正常是这几天。
   - POP 店：亿美停在 2026-07-06，而且颜色名优先取亿美——`attrs_updated_at` 早于一周就明说「系统里的颜色名可能不是后台现在的名字，请确认」；用户贴了最新名字，就以用户给的为准。
   - `color_name` 整列为空：说明该 SPU 没有颜色变体或源导出缺这一格，直说，**不要编一个「当前名」**。
3. **入仓与销量**：先调用 `describe_system_datasets` 核对对应数据集 ID 及 querySchema，再在 Agent 工作区调用 `start_pi_dataset_export` + `get_pi_dataset_export`（或 `request_codex_dataset` / `request_codex_domain_dataset`、`run_pandas_analysis`），一次一张表。按店分开处理，空表先核参数和筛选条件，权限不足或缺数就说明缺口，不换店、不猜：
   - 商品属性数据集（`rows_netshop_rows`，`dataset="product_master"` / `"yimei_sku"`，或 `get_netshop_sku_attributes`）：按本店该 SPU 的全部编码取全量。
   - 网店日表现数据集（`rows_netshop_rows`，`dataset="sku_daily"`）：按 `shop`、`sku` 与最近 30 天（昨天减 29 天至昨天）加总销量；没有行 = 商智明细里没有这个 SKU，不是卖了 0 件。
   - **只有自营店查询入仓监控**（`get_inventory_page_data(view="inbound")` 或导出 `rows_inventory_bulk_holds` / `rows_replenishment_plan_items`）：**有行的 SKU 就是入仓 SKU**（入仓判定的唯一出处，厂直 / 影分身已剔除）。自营未能核实入仓状态时先停下；POP 店没有入仓，全部按非入仓。

## 二、先分出三类 SKU

| 类别 | 怎么认 | 怎么处理 |
| --- | --- | --- |
| **不动** | 权益 / 福利 / 引流 / 赠品 / 定金 / 补差 SKU：到手价远低于同 SPU 整机（如 0.1 元、59 元），或名字里有 福利 / 特权 / 壕礼 / 赠品 / 定金 / 补差 | 原样照抄，建议名写「（不调整）」，备注写原因 |
| **照常命名但备注** | 下柜 SKU（以后可能重新上柜） | 照常给名，备注「下柜」 |
| **需人工定维度** | 同 SPU 里 SKU 之间只差外观颜色 / 图案（如马卡龙蓝 / 蒂芙尼绿），或区分点只在主图上（适用人数、外观结构），文本字段里找不到 | **不猜**：单独列出来，问用户按什么维度命名，或写进待核对 |

## 三、设计命名

1. **排价格阶梯**：按到手价从低到高排（POP 没有到手价，用京东价，并在说明页写清用的是哪个价）。逐档写出「这一档比上一档多了什么」：容量 / 水量 / 功率 / 刀距 / 过滤级别 / 几开几温 / 结构 / 材质 / 控制方式。
   **贵的 SKU 必须说出比便宜的多了什么**——这是整套命名的主线，也是判断当前名要不要改的依据。
2. **改动幅度：默认最小改动**。当前颜色名往往是人工定过稿、已经上线的，**合规的词原样保留，只改下面这些**：
   - 分隔符不是半角 `|`；含营销词或极限词；宽度 ≥ 50；同 SPU 内重名；
   - 缺规格数字（容量 / 水量 / 功率 / 刀距 / 人数…）；同 SPU 内单位写法不统一；各 SKU 段的顺序不一致；
   - 入仓 SKU 没有「京仓直发」段、或发货标签放在了别的段上；非入仓 SKU 带了发货标签；
   - 按第 1 步看，贵的 SKU 看不出比便宜的多了什么。
   **不许同义替换**：「升级侧切口」不改成「带侧切口」，「切鲜肉软蔬菜」不改成「切肉软蔬菜」。没有上面这些问题的名字**一个字不动**。
   每个 SKU 的备注都要写**改了什么、为什么**（如「仅分隔符 丨→|」「末尾追加京仓直发」「删营销词『新品钜惠』」），一个字没改就写「不变」。
   只有当前名为空、乱码、或整个 SPU 杂乱到没法逐条修时，才按第 3 步整体重写，并在说明页写明为什么重写。
3. **需要重写 / 补段时的统一格式**（同一个 SPU 内所有 SKU 一样）：
   - 3~4 段，**半角 `|` 分隔，`|` 两边不留空格**；每段讲的维度、段的顺序所有 SKU 一致（入仓 SKU 另在末尾追加一段，见第 4 步）。
   - 顾客比档位先看的规格数字必须出现；「刀距」「容量」这类名词可以省（写 3.5mm、11L 即可）。SPU 靠规格分档时，规格放第一段。
   - 同 SPU 内单位写法统一（L/h 与 L/H、升与 L 只选一种；3.5mm 不写 3.5MM）。
4. **京仓直发（只有自营入仓 SKU 加）**：在这个 SPU 的统一格式**后面追加一段「京仓直发」**。所以入仓 SKU 比非入仓 SKU **多一段、长 9 个宽度，这是预期的**；**不许用它顶掉任何卖点段**。
   - 原名把发货标签放在别的段上的（「京东仓八仓直发」「京仓速发」「京东仓直发」等）：那一段换回**同价位非入仓 SKU 对应段的卖点**（找不到就写进待核对，不要编），标签挪到末尾统一写「京仓直发」。
   - 追加后宽度 ≥ 50：先缩短卖点措辞（意思不能变），还不行就写进待核对。POP 店不加。
5. **硬规则**（改过的和没改的都要满足）：
   - **宽度 < 50**：中文与全角字符算 2，半角字母、数字、符号算 1（= Excel LENB）。对齐比的是**不含京仓直发段的部分**，最长与最短差目标 ≤ 4；做不到（多半是保留了原名）就在说明页写原因。
   - **同 SPU 内不许重名**。两个 SKU 起出同一个名字，说明区分维度还没找到，回第二节。
   - **不编卖点、不编参数**：名字里每个词都要能在当前颜色名、sku_name、model、product_attrs、short_title、selling_point 里找到依据。拿不准的数字（商详没单列的参数）照写，但备注标「请核对」。
   - 当前颜色名与标题的规格数字对不上时，**以当前颜色名为准**，备注点名冲突。
   - 删掉会过期的营销词（新品钜惠 / 店长推荐 / 旗舰新款 / 爆款 / 热卖 / 限时 / 特惠）；不用广告法极限词（最 / 第一 / 顶级 / 极致 / 首选 / 唯一 / 100% / 国家级）。
   - 为了对齐可以缩字（「一开一常温」缩成「一开常温」），但缩完意思不能变。
6. **风格参照**：读本技能目录下的 `references/历史命名案例.md`（历史定稿，学取舍，不照抄；**案例里的 SPU 以系统里当前的颜色名为准**，案例只说明当时为什么那么定）。

## 四、自检 + 出 xlsx（工作区 Python）

建议名是你定的文本（没改的原样照抄当前名），可以写成代码里的 dict；**其余一切（当前颜色名、价格、状态、销量、入仓）都从系统导出的 JSON / CSV 文件（或 `run_pandas_analysis` 注入的 `frames[...]`）读取，严禁手抄数字**。`pi-agent` 容器已预装 `openpyxl`、`XlsxWriter`、`pandas`、`Pillow`、`python-docx`、`python-pptx`、`lxml`、`reportlab`、`defusedxml`（未预装 `pyarrow`/`fastparquet` 等二进制列式存储库，也未预装 `soffice`/`libreoffice`、`pdftoppm`、`pdftotext`、`qpdf`、`pandoc`、`pypdf`、`pdfplumber`、`docx-js`、`pptxgenjs`、`jszip`）；本脚本统一使用 `openpyxl` 输出两页 `.xlsx`。
再用 `get_netshop_sku_attributes` / `get_netshop_product_detail` 取本店全部 SKU 的商品图与商详链接 URL 元数据（缺图的行留着不删）。
下面脚本的路径改用每次实际导出的 `.json` / `.csv` 文件绝对路径，单元格写入统一加载 `<deliverable-spec技能目录>/scripts/common/xlsx_safe.py`（相对本技能目录为 `../deliverable-spec/scripts/common/xlsx_safe.py`）防公式注入，交付目录填本轮工作区说明中的 `out/` 绝对路径。POP 店把监控表路径设为 None。

```python
import base64, collections, importlib.util, io, re
from pathlib import Path
import pandas as pd
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Font

def load_table(p):
    path = Path(p)
    return pd.read_csv(path) if path.suffix.lower() == ".csv" else pd.read_json(path)

_safe_spec = importlib.util.spec_from_file_location(
    "xlsx_safe",
    Path("<deliverable-spec技能目录>/scripts/common/xlsx_safe.py"),
)
_safe_mod = importlib.util.module_from_spec(_safe_spec)
_safe_spec.loader.exec_module(_safe_mod)
safe_cell = _safe_mod.safe_cell

属性 = load_table("<rows_netshop_rows(product_master/yimei_sku) 导出的 json/csv>")
日销 = load_table("<rows_netshop_rows(sku_daily) 导出的 json/csv>")
物料 = load_table("<商品媒体元数据 json/csv，含 sku/thumb_b64/item_url>")
监控表路径 = "<rows_inventory_bulk_holds 或 get_inventory_page_data(inbound) 导出的 json/csv>"
交付目录 = Path("<本轮 out 绝对路径>")

建议 = {                      # 你给的最终名字；key = SKU 编码。一个字没改的也放进来（原样照抄）
    "100000000001": "盆式按键|面盆拆卸|3升和面团1-3斤",
    "100000000002": "数显定时|面盆拆卸|5升和面团2-6斤|京仓直发",   # 入仓：末尾追加
}
不调整 = {"100000000009": "权益SKU（0.1元），不参与命名"}   # 权益 / 引流 SKU 放这里，不放「建议」
备注 = {                      # 「建议」里每个 SKU 都要有：改了什么、为什么；没改写「不变」
    "100000000001": "仅分隔符 丨→|",
    "100000000002": "仅分隔符 丨→|；入仓，末尾追加京仓直发",
}
规则说明 = [                  # 第二页「命名规则说明」：(项目, 内容)
    ("SPU", "……（店铺：……）"),
    ("当前颜色名截至", "……"),
    ("改动幅度", "最小改动：……（整体重写时写明原因）"),
    ("统一格式", "……|……|……（半角|分隔；入仓SKU末尾追加|京仓直发）"),
    ("价格阶梯", "……"),
    ("京仓直发", "入仓SKU：……"),
    ("不调整", "……"),
    ("待核对", "……"),
]

def 宽度(s):                  # = Excel LENB：中文与全角算 2，半角算 1
    return sum(1 if ord(c) < 128 else 2 for c in str(s or ""))

a = 属性.drop_duplicates("sku").copy()
a["sku"] = a["sku"].astype(str)
销量 = 日销.assign(sku=日销["sku"].astype(str)).groupby("sku")["qty"].sum()
bm = load_table(监控表路径) if 监控表路径 is not None else None
入仓 = set(bm["jd_sku"].astype(str)) if bm is not None else set()
京仓 = "|京仓直发"
禁词 = ["新品钜惠", "店长推荐", "旗舰新款", "爆款", "热卖", "限时", "特惠",
        "最", "第一", "顶级", "极致", "首选", "唯一", "100%", "国家级"]
发货标签 = ["京仓", "京东仓", "八仓", "仓直发", "仓速发"]

def 归一(s):                  # 分隔符统一成半角 | 再比，「只改了分隔符」不算措辞变化
    return re.sub(r"\s*[丨|｜]\s*", "|", str(s or "")).strip()
当前名 = dict(zip(a["sku"], a["color_name"]))

问题 = []
全部 = set(a["sku"])
if 全部 - set(建议) - set(不调整):
    问题.append(f"漏了这些 SKU：{sorted(全部 - set(建议) - set(不调整))}")
if (set(建议) | set(不调整)) - 全部:
    问题.append(f"这些编码不在本 SPU：{sorted((set(建议) | set(不调整)) - 全部)}")
所属 = dict(zip(a["sku"], a["spu"]))
主体 = {}                     # 去掉入仓末尾「|京仓直发」之后的部分：段数与对齐按它比
for k, v in 建议.items():
    主体[k] = v[:-len(京仓)] if (k in 入仓 and v.endswith(京仓)) else v
    if not 备注.get(k):
        问题.append(f"{k} 备注没写改了什么（一个字没改就写「不变」）")
    if 宽度(v) >= 50:
        问题.append(f"{k} 宽度 {宽度(v)} ≥ 50：{v}")
    if "丨" in v or " |" in v or "| " in v:
        问题.append(f"{k} 分隔符要半角 | 且两边不留空格：{v}")
    if [w for w in 禁词 if w in v]:
        问题.append(f"{k} 含禁用词 {[w for w in 禁词 if w in v]}：{v}")
    if k in 入仓 and not v.endswith(京仓):
        问题.append(f"{k} 是入仓 SKU，末尾要追加「京仓直发」（追加，不顶掉卖点段）：{v}")
    if [w for w in 发货标签 if w in 主体[k]]:
        问题.append(f"{k} 发货标签只许出现在入仓 SKU 的末尾、统一写「京仓直发」：{v}")
    if 归一(当前名.get(k)) != 主体[k] and str(备注.get(k, "")).startswith(("不变", "仅分隔符")):
        问题.append(f"{k} 措辞其实改了（{归一(当前名.get(k))} → {主体[k]}），备注却写「{备注[k]}」：写清改了哪个词、为什么")
改词 = [k for k in 建议 if 归一(当前名.get(k)) != 主体[k]]
print(f"措辞有变化的 SKU {len(改词)} 个：{改词}（没有违规就不该改词，逐个确认理由写进了备注）")
for spu in sorted(set(所属.get(k) for k in 建议)):
    ks = [k for k in 建议 if 所属.get(k) == spu]
    重名 = [x for x, n in collections.Counter(建议[k] for k in ks).items() if n > 1]
    if 重名:
        问题.append(f"SPU {spu} 内重名：{重名}")
    if len({主体[k].count("|") for k in ks}) > 1:
        问题.append(f"SPU {spu} 各 SKU 段数不一致（不含京仓直发段）：{sorted({主体[k].count('|') + 1 for k in ks})}")
    宽 = [宽度(主体[k]) for k in ks]
    全宽 = [宽度(建议[k]) for k in ks]
    print(f"SPU {spu}：不含京仓段宽度 {min(宽)}~{max(宽)}（极差 {max(宽) - min(宽)}），整名宽度 {min(全宽)}~{max(全宽)}")

if 问题:
    print("\n".join(问题))
    raise SystemExit("自检没过：先改名再重跑，这一次没有写文件")
else:
    媒 = 物料.assign(sku=物料["sku"].astype(str)).drop_duplicates("sku").set_index("sku")
    a["排序价"] = a["final_price"].where(a["final_price"].fillna(0) > 0, a["jd_price"])
    a = a.sort_values(["spu", "排序价"])
    t = pd.DataFrame({
        "thumb_b64": a["sku"].map(媒["thumb_b64"]).fillna(""),
        "SKU编码": a["sku"],
        "SPU编码": a["spu"],
        "型号": a["model"],
        "到手价(元)": a["final_price"],
        "京东价(元)": a["jd_price"],
        "状态": a["status"],
        "入仓": a["sku"].map(lambda s: "入仓" if s in 入仓 else ""),
        "近30天销量(件)": a["sku"].map(销量),
        "当前颜色名": a["color_name"],
        "建议颜色名": a["sku"].map(lambda s: 建议.get(s, "（不调整）")),
        "宽度(中文算2)": a["sku"].map(lambda s: 宽度(建议[s]) if s in 建议 else None),
        "措辞有变化": a["sku"].map(lambda s: ("是" if s in 改词 else "否") if s in 建议 else ""),
        "改了什么 / 备注": a["sku"].map(lambda s: 不调整.get(s) or 备注.get(s, "")),
        "item_url": a["sku"].map(媒["item_url"]).fillna(""),
    })
    名字 = "SPU" + "_".join(sorted(a["spu"].astype(str).unique())) + "_颜色命名规划.xlsx"
    result = t.drop(columns=["thumb_b64", "item_url"])
    wb = Workbook()
    ws = wb.active
    ws.title = "颜色命名规划"
    ws.freeze_panes = "C2"
    ws.append(["商品图", *[safe_cell(c) for c in result.columns]])
    link_font = Font(name="微软雅黑", size=10, color="1155CC", underline="single")
    keep_bufs = []
    for idx, row_vals in enumerate(result.itertuples(index=False, name=None), start=2):
        图 = t["thumb_b64"].iloc[idx - 2]
        链接 = t["item_url"].iloc[idx - 2]
        ws.append([None if 图 else "缺图", *[safe_cell(v) for v in row_vals]])
        if 图:
            ws.row_dimensions[idx].height = 54
            buf = io.BytesIO(base64.b64decode(图.split(",", 1)[1]))
            keep_bufs.append(buf)
            img = XLImage(buf)
            img.width = img.height = 56
            ws.add_image(img, f"A{idx}")
        if 链接:
            code_cell = ws.cell(row=idx, column=2)
            code_cell.hyperlink = str(链接)
            code_cell.font = link_font
    for col_letter in ("F", "G"):
        for r_idx in range(2, len(result) + 2):
            ws[f"{col_letter}{r_idx}"].number_format = "#,##0.00"
    ws2 = wb.create_sheet("命名规则说明")
    ws2.append(["项目", "内容"])
    for k_item, v_item in 规则说明:
        ws2.append([safe_cell(k_item), safe_cell(v_item)])
    wb.save(交付目录 / 名字)
```

自检没过就改名重跑，**直到打印里没有问题行才算完成**；不许为了过自检去删检查项。

## 五、汇报格式

1. 一句话结论：几个 SKU、改了几个、不变几个、不参与几个（权益 / 引流）、宽度范围，以及当前颜色名截至哪天。
2. 表格：SKU / 到手价 / 入仓 / 当前颜色名 → 建议颜色名 / 宽度 / 改了什么（按价格从低到高；一个字没改的也列出来，写「不变」）。
   「措辞有变化」以代码算出来的那一列为准，**别自己数**；结论里「改了几个」指的是它为「是」的个数，只改分隔符 / 只追加京仓直发的不算改词、要分开说。
3. 统一格式与价格阶梯的卖点主线（两三行）。
4. **待核对**：拿不准的参数、名字和标题冲突的地方、需人工定维度的 SKU、POP 颜色名可能过期。
5. 提醒：这是方案，需要到京东后台（自营 VC / POP 京麦）自己改。

## 六、别做的事

- 不说「已修改」，不给「一键改名」的承诺。
- 不为改而改：没有违规的原名不做同义替换；参考案例里的旧写法不许拿来覆盖系统里当前的颜色名。
- 不拿 sku_name 长标题当当前颜色名；不按编码前缀圈 SPU。
- 用户给的是同一个系列的几个 SPU 时，可以共用一套格式（xlsx 里有 SPU 编码列）；**没让统一的 SPU 不要擅自拉齐**。
