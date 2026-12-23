"""京东自营「批量发品」包的共用库：读模板结构、图片规则、字符宽度。

只给本目录下的几个脚本 import，不单独运行。读模板用 openpyxl（只读分析），
写表格一律走 XML 手术（见 build_pkg.py），不经 openpyxl 重存——模板是京东后台用 POI 生成的，
重存会丢隐藏页、下拉校验与样式。
"""
import os
import re
import warnings
import zipfile

warnings.filterwarnings("ignore")

IMG_ROOT = "批量发品图片文件夹"
#: 绿色底色 = 同一商品绑定（SPU）下各行必须一致（模板使用说明第 9 条）。
GREEN = "E2F0D9"
#: 图片规则（京东批量发品模板说明）。目录名: (最少张, 最多张, 允许格式, 尺寸判据, 人话)
RULES = {
    "主图": (1, 10, ("PNG", "JPEG"), lambda w, h: w == h and 480 <= w <= 1500,
           "1:1 方图，边长 480~1500，≤10 张"),
    "长图": (0, 10, ("PNG", "JPEG"), lambda w, h: w * 4 == h * 3 and 480 <= w <= 1500 and 480 <= h <= 1500,
           "3:4 竖图（如 750×1000），≤10 张"),
    "透图": (0, 1, ("PNG",), lambda w, h: w == h and w >= 480,
           "1:1 方图 PNG，只许 1 张"),
    "商品详情": (0, 50, ("JPEG", "PNG", "GIF"), lambda w, h: w >= 480 and h <= 1500,
             "宽 ≥480、高 ≤1500，≤50 张"),
}
#: 主图 / 长图 / 透图一律出 PNG（2026-11-28 用户定）；商品详情保持原格式。
PNG_DIRS = ("主图", "长图", "透图")
MAX_IMAGE_BYTES = 3_000_000
EXT_OF = {"JPEG": (".jpg", ".jpeg"), "PNG": (".png",), "GIF": (".gif",)}
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff")


def has_alpha(im):
    """有没有透明像素。调色板 PNG / GIF 的透明色、RGB 的色键透明（`transparency` 信息）也算。"""
    if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
        return im.convert("RGBA").getchannel("A").getextrema()[0] < 255
    return False


def exif_rotated(im):
    """带「需要旋转 / 翻转才是正的」EXIF 方向标记（手机拍的、个别导出软件的图）。"""
    try:
        return im.getexif().get(0x0112, 1) not in (0, 1)
    except Exception:  # noqa: BLE001 — 坏 EXIF 当没有
        return False


def lenb(s):
    """= Excel LENB（中文环境）：汉字与全角符号算 2，半角算 1。"""
    return sum(1 if ord(c) < 128 else 2 for c in str(s))


def col_idx(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


def col_letter(n):
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def clean(v):
    """表头单元格 → 名字：取第一行、去掉必填星号。"""
    return str(v or "").split("\n")[0].strip().lstrip("*").strip()


def find_xlsx(path):
    """模板可以给 xlsx 本身，也可以给解包后的目录（取里面唯一的那张发品表）。"""
    if os.path.isfile(path):
        return path
    hits = []
    for root, _dirs, files in os.walk(path):
        if "__MACOSX" in root:
            continue
        hits += [os.path.join(root, f) for f in files
                 if f.lower().endswith(".xlsx") and not f.startswith(("~", "."))]
    if len(hits) != 1:
        raise SystemExit("在 %s 下找到 %d 张 xlsx（要恰好 1 张发品模板）：%s" % (path, len(hits), hits))
    return hits[0]


def sheet_member(z):
    """第一张工作表在 zip 里的成员名（照 workbook.xml 的关系找，不假定是 sheet1.xml）。"""
    wb = z.read("xl/workbook.xml").decode("utf-8")
    rels = z.read("xl/_rels/workbook.xml.rels").decode("utf-8")
    first = re.search(r"<sheet\b[^>]*/>", wb).group(0)
    rid = re.search(r'r:id="([^"]+)"', first).group(1)
    for rel in re.findall(r"<Relationship\b[^>]*/>", rels):
        if re.search(r'Id="%s"' % re.escape(rid), rel):
            target = re.search(r'Target="([^"]+)"', rel).group(1)
            return target.lstrip("/") if target.startswith("/xl/") else "xl/" + target
    raise SystemExit("workbook.xml.rels 里找不到第一张工作表")


def _formula_limits(f, letter, row):
    """模板常见的自定义校验公式 → (最小宽度, 最大宽度, 是否按 LENB 算)。认不出返回 None。"""
    f = (f or "").replace(" ", "").replace("$", "")
    cell = "%s%d" % (letter, row)
    m = re.fullmatch(r"LENB\(%s\)<=(\d+)" % cell, f)
    if m:
        return (0, int(m.group(1)), True)
    m = re.fullmatch(r"AND\(LENB\(%s\)>=(\d+),LENB\(%s\)<=(\d+)\)" % (cell, cell), f)
    if m:
        return (int(m.group(1)), int(m.group(2)), True)
    if re.fullmatch(r"LEN\(%s\)>0" % cell, f):
        return (1, None, False)
    return None


class Template:
    """一张发品模板的结构：数据起始行、每列的表头 / 机器键 / 必填 / 层级 / 校验 / 默认样式。"""

    def __init__(self, xlsx):
        import openpyxl

        self.path = xlsx
        self.zip = zipfile.ZipFile(xlsx)
        self.sheet_name = sheet_member(self.zip)
        self.sheet_xml = self.zip.read(self.sheet_name).decode("utf-8")
        wb = openpyxl.load_workbook(xlsx)
        ws = wb.worksheets[0]
        self.title = ws.title
        self.notes = str(ws["A1"].value or "")
        self.hidden_sheets = [(s.title, [c.value for row in s.iter_rows(max_row=3) for c in row if c.value is not None])
                              for s in wb.worksheets[1:]]
        # 机器键那一行（ProductBindColumn|||…）= 表头最后一行；数据从它下一行开始。
        self.key_row = None
        for r in range(1, min(ws.max_row, 30) + 1):
            if "ProductBindColumn" in str(ws.cell(r, 1).value or ""):
                self.key_row = r
        if not self.key_row:
            raise SystemExit("这张表不是京东批量发品模板：前 30 行里找不到机器键行（A 列应为 ProductBindColumn|||）")
        if ws.max_row > self.key_row:
            raise SystemExit("模板里已经有数据行（第 %d 行之后还有内容）。请用京麦新下载的空模板，"
                             "或先把数据行删掉再传。" % self.key_row)
        self.data_row = self.key_row + 1
        self.max_col = ws.max_column
        merged = {}
        for rng in ws.merged_cells.ranges:
            for r in range(rng.min_row, rng.max_row + 1):
                for c in range(rng.min_col, rng.max_col + 1):
                    merged[(r, c)] = (rng.min_row, rng.min_col)

        def top(r, c):
            return ws.cell(*merged.get((r, c), (r, c)))

        head_rows = list(range(2, self.key_row))
        validations = {}                      # 列字母 → (校验, 公式锚点列)。一条校验可以横跨多列
        for dv in ws.data_validations.dataValidation:
            ranges = re.findall(r"([A-Z]+)\d+(?::([A-Z]+)\d+)?", str(dv.sqref))
            if not ranges:
                continue
            anchor = ranges[0][0]
            for lo, hi in ranges:
                for i in range(col_idx(lo), col_idx(hi or lo) + 1):
                    validations[col_letter(i)] = (dv, anchor)
        styles = {}
        for c in re.findall(r"<col [^>]*/>", self.sheet_xml):
            lo = int(re.search(r'min="(\d+)"', c).group(1))
            hi = int(re.search(r'max="(\d+)"', c).group(1))
            s = re.search(r'style="(\d+)"', c)
            for i in range(lo, hi + 1):
                styles[i] = int(s.group(1)) if s else 0

        self.cols = []
        for c in range(1, self.max_col + 1):
            letter = col_letter(c)
            path, cells = [], []
            for r in head_rows:
                cell = top(r, c)
                if cell.value is not None and (not cells or cell.coordinate != cells[-1].coordinate):
                    cells.append(cell)
                    path.append(str(cell.value))
            if not path:
                continue
            leaf = cells[-1]
            fill = leaf.fill.fgColor.rgb if leaf.fill is not None and leaf.fill.fill_type else ""
            key = str(ws.cell(self.key_row, c).value or "")
            dv, anchor = validations.get(letter, (None, letter))
            rule = self._rule(dv, anchor)
            hint = " ".join(str(leaf.value).split("\n")[1:]).strip()
            if not rule:
                # 没挂数据校验、但表头写了长度上限的列（如商品名称「长度限90字符，1汉字=2字符」）照表头判。
                m = re.search(r"长度限(\d+)字符，1汉字=([12])字符", hint)
                if m:
                    rule = {"type": "custom", "error": "", "formula": "表头说明", "min_len": 0,
                            "max_len": int(m.group(1)), "lenb": m.group(2) == "2"}
            self.cols.append({
                "col": letter, "idx": c, "name": clean(path[-1]), "path": [clean(p) for p in path],
                "raw_path": path, "hint": hint, "key": key,
                # 绿色列 = 同一商品绑定下各行必须一致。销售属性列（款式 / 尺码 / 自定义）底色也是绿的，
                # 但它们正是用来区分同一 SPU 下各 SKU 的，不按「必须一致」判。
                "spu_level": str(fill).upper().endswith(GREEN) and not key.startswith("VenderCategoryValue"),
                "sale_prop": key.startswith("VenderCategoryValue"),
                "style": styles.get(c, 0), "rule": rule, "leaf_cell": leaf.coordinate,
            })
        self._mark_required()
        self.by_col = {c["col"]: c for c in self.cols}

    def _rule(self, dv, letter):
        if dv is None:
            return {}
        rule = {"type": dv.type, "error": dv.error or ""}
        if dv.type == "list":
            f = (dv.formula1 or "")
            rule["options"] = f.strip('"').split(",") if f.startswith('"') else None
            rule["formula"] = f
        elif dv.type in ("whole", "decimal", "textLength"):
            def num(x):
                try:
                    return float(x)
                except (TypeError, ValueError):
                    return None
            a, b, op = num(dv.formula1), num(dv.formula2), dv.operator or "between"
            if op == "between":
                rule["min"], rule["max"] = a, b          # 模板里「不小于 200」也会写成 between 200 与空
            elif op in ("greaterThanOrEqual", "greaterThan"):
                rule["min"], rule["min_excl"] = a, op == "greaterThan"
            elif op in ("lessThanOrEqual", "lessThan"):
                rule["max"], rule["max_excl"] = a, op == "lessThan"
            elif op == "equal":
                rule["min"] = rule["max"] = a
            else:                                        # notBetween / notEqual：模板里没见过，不判
                rule["unknown_op"] = op
        elif dv.type == "custom":
            lim = _formula_limits(dv.formula1, letter, self.data_row)
            rule["formula"] = dv.formula1
            if lim:
                rule["min_len"], rule["max_len"], rule["lenb"] = lim
        return rule

    def _mark_required(self):
        """必填：叶子表头带 *；叶子都不带而上级带 * 时继承上级（多选组只要求第 1 个选项）。"""
        groups = {}
        for c in self.cols:
            if len(c["raw_path"]) > 1:
                groups.setdefault(tuple(c["raw_path"][:-1]), []).append(c)
        for c in self.cols:
            own = c["raw_path"][-1].startswith("*")
            if len(c["raw_path"]) == 1:
                c["required"] = own
                continue
            sib = groups[tuple(c["raw_path"][:-1])]
            if any(s["raw_path"][-1].startswith("*") for s in sib):
                c["required"] = own
            else:
                parent_star = c["raw_path"][-2].startswith("*")
                m = re.search(r"multiSelect-(\d+)", c["key"])
                c["required"] = parent_star and (not m or m.group(1) == "1")

    def by_key(self, prefix):
        """机器键以 prefix 开头的列（如 MarketPrice / WareJdprice / CostPrice / VenderCategoryValue）。"""
        return [c for c in self.cols if c["key"].startswith(prefix)]

    def resolve(self, spec_key):
        """发品描述里的列键「字母:表头名」→ 列。名字对不上当场报错（防列位记串）。"""
        if ":" not in spec_key:
            raise ValueError("列键要写成「字母:表头名」（如 F:标题），现在是 %r" % spec_key)
        letter, name = spec_key.split(":", 1)
        letter, name = letter.strip().upper(), name.strip().lstrip("*")
        col = self.by_col.get(letter)
        if col is None:
            raise ValueError("模板没有 %s 列（%r）" % (letter, spec_key))
        if name != col["name"]:
            raise ValueError("%s 列的表头是「%s」，不是「%s」——列位对错了，重新对照 inspect_template.py 的输出"
                             % (letter, col["name"], name))
        return col

    def check_value(self, col, v):
        """按模板自带的数据校验判一个值；返回问题文字或 None。"""
        rule = col["rule"]
        if not rule:
            return None
        t = rule["type"]
        if t == "list":
            opts = rule.get("options")
            if opts is not None and str(v) not in opts:
                return "不在下拉选项里（可选：%s）" % "、".join(opts[:40])
        elif t in ("whole", "decimal"):
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                return "要填数字（不带引号），现在是 %r" % (v,)
            if t == "whole" and int(v) != v:
                return "要填整数，现在是 %r" % (v,)
            return _range_problem(v, rule, "")
        elif t == "textLength":
            why = _range_problem(len(str(v)), rule, "长度 %d " % len(str(v)))
            if why:
                return why
        elif t == "custom" and "max_len" in rule:
            n = lenb(v) if rule["lenb"] else len(str(v))
            unit = "字符（汉字算 2）" if rule["lenb"] else "字"
            if rule["min_len"] and n < rule["min_len"]:
                return "长度 %d 小于下限 %d %s" % (n, rule["min_len"], unit)
            if rule["max_len"] is not None and n > rule["max_len"]:
                return "长度 %d 超过上限 %d %s" % (n, rule["max_len"], unit)
        return None


def _range_problem(v, rule, lead):
    lo, hi = rule.get("min"), rule.get("max")
    if lo is not None and (v < lo or (rule.get("min_excl") and v == lo)):
        return "%s%s %g" % (lead, "必须大于" if rule.get("min_excl") else "小于下限", lo)
    if hi is not None and (v > hi or (rule.get("max_excl") and v == hi)):
        return "%s%s %g" % (lead, "必须小于" if rule.get("max_excl") else "大于上限", hi)
    return None


def image_dir_kind(rel_dir):
    """图片目录（相对「批量发品图片文件夹」）→ (SPU 标识, SKU 标识或 None, 目录种类)。"""
    parts = [p for p in rel_dir.replace("\\", "/").split("/") if p]
    if len(parts) == 2:
        return parts[0], None, parts[1]
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    raise ValueError("图片目录要写成「SPU标识/主图」或「SPU标识/SKU标识/主图」，现在是 %r" % rel_dir)


def check_image_dir(path, kind, bad, show=None):
    """查一个成品图片目录：张数、连续编号、格式与扩展名一致、尺寸、单张 ≤3MB。返回张数。"""
    from PIL import Image

    lo, hi, fmts, ok, human = RULES[kind]
    files = sorted(f for f in os.listdir(path))
    hidden = [f for f in files if f.startswith(".")]
    for f in hidden:
        bad.append("隐藏文件 %s" % os.path.join(path, f))
    files = [f for f in files if not f.startswith(".")]
    try:
        files.sort(key=lambda f: int(f.split(".")[0]))
        nums = [int(f.split(".")[0]) for f in files]
    except ValueError:
        bad.append("%s 里的文件名要是 1、2、3… 的数字：%s" % (path, files))
        return len(files)
    if nums != list(range(1, len(files) + 1)):
        bad.append("%s 编号不连续：%s" % (path, nums))
    if not (lo <= len(files) <= hi):
        bad.append("%s 有 %d 张，规则是 %s" % (path, len(files), human))
    for f in files:
        p = os.path.join(path, f)
        size = os.path.getsize(p)
        try:
            with Image.open(p) as im:
                im.load()
                fmt, (w, h) = im.format, im.size
                alpha, rotated = has_alpha(im), exif_rotated(im)
        except Exception as e:  # noqa: BLE001 — 不是图片 / 文件损坏：报问题，不让整个检查崩掉
            bad.append("%s：不是图片或文件已损坏（%s）" % (p, str(e)[:80]))
            continue
        why = []
        if rotated:
            why.append("带 EXIF 旋转标记（看图软件会把它转个方向显示，用 build_pkg.py 重出会自动转正）")
        if fmt not in fmts:
            why.append("格式 %s 不允许" % fmt)
        elif not f.lower().endswith(EXT_OF.get(fmt, ())):
            why.append("扩展名与真实格式 %s 不一致" % fmt)
        if kind in ("主图", "长图") and fmt != "PNG":
            why.append("主图 / 长图要出 PNG")
        if kind in ("主图", "长图") and alpha:
            why.append("带透明像素（主图 / 长图要铺白底）")
        if not ok(w, h):
            why.append("尺寸 %d×%d 不合规（%s）" % (w, h, human))
        if size > MAX_IMAGE_BYTES:
            why.append("%.2f MB 超过单张 3MB" % (size / 1e6))
        if why:
            bad.append("%s：%s" % (p, "；".join(why)))
        if show is not None:
            show("  %-28s %-4s %4d×%-4d %8.1f KB%s" % (
                os.path.join(os.path.basename(path), f), fmt, w, h, size / 1024, "  ✗ " + "；".join(why) if why else ""))
    return len(files)
