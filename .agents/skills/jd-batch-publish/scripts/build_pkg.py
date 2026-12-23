"""照一份「发品描述」（JSON）出京东自营批量发品包：填表 + 整理图片文件夹 + 自检。

用法： python3 build_pkg.py <发品描述.json>

发品描述的写法见本技能 references/发品描述写法.md。要点：
- 表格在模板 xlsx 上做 XML 手术追加数据行，模板原有的表头、下拉校验、样式、隐藏页一个字节不动；
- 列用「字母:表头名」指（如 "F:标题"），名字与模板对不上当场报错；
- 给了 final_price（到手价）与 price_rule 就自动算 京东价 / 市场价 / 采购价，不用自己算；
- 主图 / 长图 / 透图一律出 PNG（主图、长图带透明的铺白底），商品详情保持原格式；
- 出完自动回读检查（同 verify_pkg.py），有问题退出码 1。改描述后重跑会整包重建。
"""
import json
import os
import re
import shutil
import sys
import zipfile
from decimal import Decimal, ROUND_FLOOR
from xml.sax.saxutils import escape

sys.dont_write_bytecode = True      # 不在技能目录里留 __pycache__（种子目录会被整个灌进技能库）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jdpub  # noqa: E402
import verify_pkg  # noqa: E402
from PIL import Image, ImageOps  # noqa: E402

TOP_KEYS = {"template", "out_dir", "pkg_name", "src_root", "price_rule", "common", "rows", "images", "notes"}
ROW_KEYS = {"spu", "sku", "final_price", "cost_ratio", "cols"}
RULE_KEYS = {"divisor", "round_to", "minus", "mkt_plus", "cost_ratio", "cost_digits"}
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
ITEM_KEYS = {"src", "resize", "crop", "split"}


class SpecError(Exception):
    pass


def calc_prices(final, rule, cost_ratio=None):
    """到手价 → (市场价, 京东价, 采购价)，与定价表（pricing/services.py）同一套算法。

    京东价 = 向下取整到 round_to（到手价 ÷ divisor）− minus；市场价 = 京东价 + mkt_plus；
    采购价 = 向下取整到 cost_digits 位小数（到手价 × cost_ratio），默认取整到元。
    """
    final = Decimal(str(final))
    step = Decimal(str(rule.get("round_to", 10)))
    jd = (final / Decimal(str(rule["divisor"])) / step).to_integral_value(ROUND_FLOOR) * step \
        - Decimal(str(rule.get("minus", 0)))
    market = jd + Decimal(str(rule.get("mkt_plus", 0)))
    ratio = cost_ratio if cost_ratio is not None else rule.get("cost_ratio")
    cost = None
    if ratio is not None:
        unit = Decimal(1).scaleb(-int(rule.get("cost_digits", 0)))
        cost = (final * Decimal(str(ratio))).quantize(unit, ROUND_FLOOR)

    def num(d):
        return None if d is None else (int(d) if d == int(d) else float(d))
    return num(market), num(jd), num(cost)


def plan_rows(spec, tpl):
    """发品描述 → [{列字母: 值}]（含自动填的 商品绑定 / sku标识 / 三个价格）。"""
    errs, rows = [], []

    def key_col(prefix):
        hit = tpl.by_key(prefix)
        if not hit:
            raise SpecError("模板里找不到机器键 %s 的列，这张模板的结构本技能不认识" % prefix)
        return hit[0]["col"]

    spu_col, sku_col = key_col("ProductBindColumn"), key_col("SkuIdentityColumn")
    rule = spec.get("price_rule") or {}
    if set(rule) - RULE_KEYS:
        errs.append("price_rule 里不认识的键：%s（只认 %s）" % (sorted(set(rule) - RULE_KEYS), sorted(RULE_KEYS)))
    for i, r in enumerate(spec.get("rows") or [], 1):
        if set(r) - ROW_KEYS:
            errs.append("rows 第 %d 条有不认识的键：%s" % (i, sorted(set(r) - ROW_KEYS)))
        if not r.get("spu") or not r.get("sku"):
            errs.append("rows 第 %d 条缺 spu / sku 标识" % i)
            continue
        row = {spu_col: str(r["spu"]), sku_col: str(r["sku"])}
        merged = dict(spec.get("common") or {})
        merged.update(r.get("cols") or {})
        for k, v in merged.items():
            try:
                col = tpl.resolve(k)
            except ValueError as e:
                errs.append("rows 第 %d 条：%s" % (i, e))
                continue
            if v is None or v == "":
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float, str)):
                errs.append("rows 第 %d 条 %s 的值要是字符串或数字，现在是 %r" % (i, k, v))
                continue
            if col["col"] in (spu_col, sku_col):
                errs.append("rows 第 %d 条：%s 由 spu / sku 字段决定，不要写进 cols" % (i, k))
                continue
            # 只有模板标了「整数 / 数字」校验的列写数字单元格；其余（下拉、文本、没挂校验的条形码 / 货号…）
            # 一律写成文本——13 位条码写成数字会变科学计数、前导 0 会丢。
            if isinstance(v, (int, float)) and col["rule"].get("type") not in ("whole", "decimal"):
                v = str(int(v)) if float(v) == int(v) else str(v)
            if isinstance(v, str) and CONTROL_RE.search(v):
                errs.append("rows 第 %d 条 %s 的值里有控制字符（多半是从别处粘贴带进来的不可见字符），删掉再跑" % (i, k))
                continue
            row[col["col"]] = v
        if r.get("final_price") is not None:
            if "divisor" not in rule:
                errs.append("rows 第 %d 条给了 final_price，但 price_rule 没给 divisor，算不出京东价" % i)
            else:
                market, jd, cost = calc_prices(r["final_price"], rule, r.get("cost_ratio"))
                for prefix, val in (("MarketPrice", market), ("WareJdprice", jd), ("CostPrice", cost)):
                    c = key_col(prefix)
                    if c not in row and val is not None:
                        row[c] = val
        rows.append(row)
    if not rows and not errs:
        errs.append("rows 是空的：至少要有一个 SKU")
    if errs:
        raise SpecError("\n".join(errs))
    return rows


# ───────────────────────── 表格：XML 手术 ─────────────────────────
def cell_xml(col, r, v, style):
    ref = "%s%d" % (col, r)
    if isinstance(v, (int, float)):
        return '<c r="%s" s="%d"><v>%s</v></c>' % (ref, style, repr(v)), None
    return None, (ref, style, v)


def write_xlsx(tpl, rows, dst):
    z = tpl.zip
    sheet = tpl.sheet_xml
    # 京东模板（POI 生成）的文本都在共享字符串表里；没有这张表的 xlsx 改写内联字符串。
    shared = "xl/sharedStrings.xml" in z.namelist()
    sst = head = None
    count = uniq = 0
    if shared:
        sst = z.read("xl/sharedStrings.xml").decode("utf-8")
        head = re.search(r"<sst\b[^>]*>", sst).group(0)
        m_count, m_uniq = re.search(r'\bcount="(\d+)"', head), re.search(r'uniqueCount="(\d+)"', head)
        n_si = len(re.findall(r"<si\b", sst))
        uniq = int(m_uniq.group(1)) if m_uniq else n_si
        count = int(m_count.group(1)) if m_count else uniq
        if n_si != uniq or "</sst>" not in sst:
            raise SpecError("模板共享字符串表的条数与声明不一致，这张模板可能被别的软件改存过，请重新从京麦下载")
    if sheet.count("</sheetData>") != 1 or re.search(r'<row r="%d"' % tpl.data_row, sheet):
        raise SpecError("模板第 %d 行已经有内容，不是空模板" % tpl.data_row)
    new_si, idx_of, out = [], {}, []
    for n, row in enumerate(rows):
        r = tpl.data_row + n
        cells = []
        for col in sorted(row, key=jdpub.col_idx):
            v, style = row[col], tpl.by_col[col]["style"]
            xml, s = cell_xml(col, r, v, style)
            if xml is None:
                text = str(s[2])
                keep = ' xml:space="preserve"' if text != text.strip() or "\n" in text else ""
                if not shared:
                    xml = '<c r="%s" t="inlineStr" s="%d"><is><t%s>%s</t></is></c>' % (s[0], s[1], keep, escape(text))
                else:
                    if text not in idx_of:
                        idx_of[text] = uniq + len(new_si)
                        new_si.append("<si><t%s>%s</t></si>" % (keep, escape(text)))
                    xml = '<c r="%s" t="s" s="%d"><v>%d</v></c>' % (s[0], s[1], idx_of[text])
                    count += 1
            cells.append(xml)
        out.append('<row r="%d">%s</row>' % (r, "".join(cells)))
    if shared:
        new_head = re.sub(r'\bcount="\d+"', 'count="%d"' % count, head)
        new_head = re.sub(r'uniqueCount="\d+"', 'uniqueCount="%d"' % (uniq + len(new_si)), new_head)
        sst = sst.replace(head, new_head, 1).replace("</sst>", "".join(new_si) + "</sst>")
    sheet = sheet.replace("</sheetData>", "".join(out) + "</sheetData>")
    last = tpl.data_row + len(rows) - 1
    dim = re.search(r'<dimension ref="([A-Z]+\d+):([A-Z]+)(\d+)"/>', sheet)
    if dim:
        sheet = sheet.replace(dim.group(0), '<dimension ref="%s:%s%d"/>' % (dim.group(1), dim.group(2), last), 1)
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in z.infolist():
            data = z.read(info.filename)
            if shared and info.filename == "xl/sharedStrings.xml":
                data = sst.encode("utf-8")
            elif info.filename == tpl.sheet_name:
                data = sheet.encode("utf-8")
            zout.writestr(info.filename, data)


# ───────────────────────── 图片 ─────────────────────────
def flatten(im):
    bg = Image.new("RGBA", im.size, "white")
    bg.alpha_composite(im.convert("RGBA"))
    return bg.convert("RGB")


def add(notes, text):
    if text not in notes:
        notes.append(text)


def process(item, src_root, kind):
    """一个来源条目 → ([(PIL 图或 None, 原文件路径, 输出格式)], 说明)。None = 原样复制。"""
    if isinstance(item, str):
        item = {"src": item}
    if not isinstance(item, dict) or not item.get("src") or set(item) - ITEM_KEYS:
        raise SpecError("图片条目要写成 \"路径\" 或 {\"src\": 路径, \"resize\"/\"crop\"/\"split\": …}，现在是 %r" % (item,))
    p = item["src"] if os.path.isabs(item["src"]) else os.path.join(src_root, item["src"])
    if not os.path.isfile(p):
        raise SpecError("找不到图片 %s" % p)
    try:
        im = Image.open(p)
        im.load()
    except Exception as e:  # noqa: BLE001
        raise SpecError("%s 打不开（不是图片或文件损坏）：%s" % (item["src"], str(e)[:80]))
    fmt, notes, changed = im.format, [], False
    if fmt == "GIF" and (item.get("crop") or item.get("split") or item.get("resize") or kind != "商品详情"):
        raise SpecError("%s 是 GIF：只能原样放进商品详情，不支持裁切 / 缩放，也不能做主图 / 长图 / 透图" % item["src"])
    if jdpub.exif_rotated(im):                 # 手机图 / 个别导出软件：像素是躺着的，靠 EXIF 标记转正
        im, changed = ImageOps.exif_transpose(im), True
        add(notes, "按 EXIF 方向转正")
    alpha = jdpub.has_alpha(im)
    if im.mode not in ("RGB", "RGBA") and fmt != "GIF":
        # 调色板 / 灰度 / CMYK 等统一成 RGB(A) 再处理：调色板直接缩放没有抗锯齿，CMYK 存不成 PNG
        if im.mode == "CMYK":
            add(notes, "CMYK 转 RGB（颜色可能有偏差）")
            changed = True
        im = im.convert("RGBA" if alpha else "RGB")
    pieces = [im]
    if item.get("crop"):
        y0, y1 = item["crop"][0], (item["crop"][1] if len(item["crop"]) > 1 and item["crop"][1] else im.height)
        if not (0 <= y0 < y1 <= im.height):
            raise SpecError("%s 的 crop %s 超出图片高度 %d" % (item["src"], item["crop"], im.height))
        pieces, changed = [im.crop((0, y0, im.width, y1))], True
        add(notes, "截取 y=%d~%d" % (y0, y1))
    if item.get("split"):
        base, ys = pieces[0], [0] + sorted(item["split"]) + [pieces[0].height]
        if any(b <= a for a, b in zip(ys, ys[1:])):
            raise SpecError("%s 的 split %s 要在 0 与图高 %d 之间且递增" % (item["src"], item["split"], base.height))
        pieces, changed = [base.crop((0, a, base.width, b)) for a, b in zip(ys, ys[1:])], True
        add(notes, "在 y=%s 处切成 %d 张" % ("、".join(str(y) for y in sorted(item["split"])), len(pieces)))
    if item.get("resize"):
        w, h = item["resize"]
        for q in pieces:
            if abs(q.width * h - q.height * w) > max(q.width, q.height, w, h):      # 只容 1 像素以内的取整误差
                raise SpecError("%s 是 %d×%d，resize 到 %d×%d 会变形（只许等比缩放）" % (item["src"], q.width, q.height, w, h))
            if w > q.width:
                add(notes, "⚠ 是放大（%d→%d），会发虚" % (q.width, w))
        pieces, changed = [q.resize((w, h), Image.LANCZOS) for q in pieces], True
        add(notes, "缩到 %d×%d" % (w, h))
    out = []
    for q in pieces:
        if kind in ("主图", "长图"):
            touched = changed or fmt != "PNG"
            if alpha:
                q, touched = flatten(q), True
                add(notes, "铺白底")
            if fmt != "PNG":
                add(notes, "转 PNG")
            out.append((q if touched else None, p, "PNG"))
        elif kind == "透图":
            if not alpha:
                add(notes, "⚠ 没有透明像素，不像透图")
            touched = changed or fmt != "PNG"
            out.append((q.convert("RGBA") if touched else None, p, "PNG"))
        else:   # 商品详情：保持原格式；不认的格式转 JPG
            keep = fmt if fmt in ("JPEG", "PNG", "GIF") else "JPEG"
            if keep != fmt:
                add(notes, "%s 转 JPG" % fmt)
            out.append((q if (changed or keep != fmt) else None, p, keep))
    return out, "；".join(notes)


def save(im, src, fmt, dst_noext):
    ext = {"PNG": ".png", "JPEG": ".jpg", "GIF": ".gif"}[fmt]
    dst = dst_noext + ext
    if im is None:
        shutil.copyfile(src, dst)
    elif fmt == "PNG":
        im.save(dst, "PNG", optimize=True)
    else:
        (flatten(im) if jdpub.has_alpha(im) else im.convert("RGB")).save(dst, "JPEG", quality=95, subsampling=0, optimize=True)
    return dst


def build_images(spec, pkg, log):
    src_root = spec.get("src_root") or "."
    seen = set()
    for block in spec.get("images") or []:
        if set(block) - {"to", "from"} or not block.get("to") or not block.get("from"):
            raise SpecError("images 每条要有 to（目标目录）和 from（来源清单），现在是 %r" % (block,))
        spu, sku, kind = jdpub.image_dir_kind(block["to"])
        if kind not in jdpub.RULES:
            raise SpecError("目标目录 %s：本技能只整理 主图 / 长图 / 透图 / 商品详情（搜索主图、资质文件等不放）" % block["to"])
        rel = "/".join(x for x in (spu, sku, kind) if x)
        if rel in seen:
            raise SpecError("目标目录 %s 在 images 里出现了两次，合成一条" % rel)
        seen.add(rel)
        d = os.path.join(pkg, jdpub.IMG_ROOT, *[x for x in (spu, sku, kind) if x])
        os.makedirs(d)
        n = 0
        for item in block["from"]:
            pieces, note = process(item, src_root, kind)
            for im, src, fmt in pieces:
                n += 1
                dst = save(im, src, fmt, os.path.join(d, str(n)))
                log.append(("%s/%s" % (rel, os.path.basename(dst)),
                            os.path.relpath(src, src_root) + ("  〔%s〕" % note if note else "")))


def main(spec_path):
    with open(spec_path, encoding="utf-8") as f:
        spec = json.load(f)
    if set(spec) - TOP_KEYS:
        raise SpecError("发品描述里不认识的键：%s（只认 %s）" % (sorted(set(spec) - TOP_KEYS), sorted(TOP_KEYS)))
    for k in ("template", "out_dir", "pkg_name", "rows", "images"):
        if not spec.get(k):
            raise SpecError("发品描述缺 %s" % k)
    if not os.path.isabs(spec["out_dir"]):
        raise SpecError("out_dir 要写绝对路径")
    if "/" in spec["pkg_name"] or spec["pkg_name"].startswith("."):
        raise SpecError("pkg_name 是包目录名，不能带 / 或以 . 开头")
    xlsx = jdpub.find_xlsx(spec["template"])
    tpl = jdpub.Template(xlsx)
    rows = plan_rows(spec, tpl)
    pkg = os.path.join(spec["out_dir"], spec["pkg_name"])
    # 先在旁边的临时目录里出，全部出完才换掉旧包：中途出错（图片路径写错、坏图…）不会把上一版好包删掉。
    tmp = pkg + ".building"
    if os.path.exists(tmp):
        shutil.rmtree(tmp)
    os.makedirs(tmp)
    log = []
    try:
        build_images(spec, tmp, log)
        write_xlsx(tpl, rows, os.path.join(tmp, os.path.basename(xlsx)))
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    if os.path.exists(pkg):
        shutil.rmtree(pkg)
    os.rename(tmp, pkg)

    print("图片映射（成品 ← 来源）：")
    for a, b in log:
        print("  %-30s ← %s" % (a, b))
    print("表格（%d 行）：" % len(rows))
    for c in tpl.cols:
        vals = [r.get(c["col"]) for r in rows]
        if all(v is None for v in vals):
            continue
        uniq = list(dict.fromkeys(vals))
        shown = repr(uniq[0]) if len(uniq) == 1 else " / ".join("" if v is None else str(v) for v in vals)
        width = ""
        if c["rule"].get("lenb"):
            width = "  〔宽度 %s〕" % "/".join(str(jdpub.lenb(v)) for v in uniq if v is not None)
        print("  %-3s %s：%s%s" % (c["col"], c["name"], shown, width))
    empty = ["%s:%s" % (c["col"], c["name"]) for c in tpl.cols if all(r.get(c["col"]) is None for r in rows)]
    print("留空的列：%s" % "、".join(empty))
    print("回读检查：")
    problems, _rows, counts = verify_pkg.verify(pkg, xlsx, show=lambda s: None)
    for k, n in counts.items():
        print("  %s %d 张" % (k, n))
    total = sum(os.path.getsize(os.path.join(r, f)) for r, _d, fs in os.walk(pkg) for f in fs)
    print("包目录：%s（%.1f MB）" % (pkg, total / 1e6))
    if problems:
        print("问题（%d）：" % len(problems))
        for p in problems:
            print("  ✗ " + p)
        return 1
    print("问题：无。下一步：python3 verify_pkg.py <包目录> <模板> --zip <out 目录下的 zip 绝对路径>")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    try:
        sys.exit(main(sys.argv[1]))
    except (SpecError, ValueError) as e:
        print("发品描述有问题，没有出包（上一版包如果有，原样还在）：\n%s" % e)
        sys.exit(2)
