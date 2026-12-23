"""回读一个成品发品包（不看发品描述，只看落在盘上的东西），没问题再压成 zip。

用法： python3 verify_pkg.py <包目录> <模板 xlsx 或模板目录> [--zip <输出 zip 绝对路径>]

查三样：
- 表格：XML 可解析、包内文件清单与模板一致、模板原有单元格 / 合并区 / 下拉校验 / 隐藏页没被动；
  数据行的必填、下拉、数值范围、长度、绿色列同 SPU 一致、市场价＞京东价≥采购价、销售属性不重复；
- 图片：目录只有「SPU/主图|长图|透图|商品详情」或「SPU/SKU/…」，张数 / 编号 / 格式 / 尺寸 / 单张 ≤3MB，
  每个 SKU 都找得到主图，表里的 SPU / SKU 标识与图片目录对得上；
- 包：顶层只有「批量发品图片文件夹」+ 一张 xlsx，没有隐藏文件。
有问题退出码 1 且**不压缩**；build_pkg.py 出完包会自动调一次这里的检查。
"""
import os
import sys
import xml.dom.minidom
import zipfile

sys.dont_write_bytecode = True      # 不在技能目录里留 __pycache__（种子目录会被整个灌进技能库）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jdpub  # noqa: E402


def read_rows(pkg_xlsx, tpl):
    """成品表的数据行 → [{列字母: 值}]，顺带核模板原有内容没被动。"""
    import openpyxl

    problems = []
    zp, zt = zipfile.ZipFile(pkg_xlsx), tpl.zip
    for n in zp.namelist():
        if n.endswith((".xml", ".rels")):
            try:
                xml.dom.minidom.parseString(zp.read(n))
            except Exception as e:  # noqa: BLE001
                problems.append("表格内部 %s 不是合法 XML：%s" % (n, e))
    if zp.namelist() != zt.namelist():
        problems.append("表格内部文件清单与模板不一致")
    else:
        touched = [n for n in zp.namelist()
                   if n not in (tpl.sheet_name, "xl/sharedStrings.xml") and zp.read(n) != zt.read(n)]
        if touched:
            problems.append("模板里这些部件被改动了（样式 / 隐藏页不该动）：%s" % touched)
    if problems:
        return [], problems
    wb, wt = openpyxl.load_workbook(pkg_xlsx), openpyxl.load_workbook(tpl.path)
    ws, wo = wb.worksheets[0], wt.worksheets[0]
    diff = [c.coordinate for row in wo.iter_rows() for c in row if ws[c.coordinate].value != c.value]
    if diff:
        problems.append("模板原有单元格被改动：%s" % diff[:20])
    if len(ws.merged_cells.ranges) != len(wo.merged_cells.ranges):
        problems.append("合并单元格数量变了")
    if len(ws.data_validations.dataValidation) != len(wo.data_validations.dataValidation):
        problems.append("下拉 / 数据校验数量变了")
    if [s.title for s in wb.worksheets] != [s.title for s in wt.worksheets] or \
            [s.sheet_state for s in wb.worksheets] != [s.sheet_state for s in wt.worksheets]:
        problems.append("工作表清单或隐藏状态变了")
    rows = []
    for r in range(tpl.data_row, ws.max_row + 1):
        row = {}
        for c in tpl.cols:
            v = ws.cell(r, c["idx"]).value
            if v is not None and v != "":
                row[c["col"]] = v
        if row:
            rows.append(row)
        else:
            problems.append("第 %d 行是空行（数据行中间不许留空行）" % r)
    return rows, problems


def check_rows(rows, tpl):
    problems = []
    if not rows:
        return ["表里没有数据行"]

    def one(prefix):
        hit = tpl.by_key(prefix)
        return hit[0]["col"] if hit else None

    spu_col, sku_col = one("ProductBindColumn"), one("SkuIdentityColumn")
    mkt, jd, cost = one("MarketPrice"), one("WareJdprice"), one("CostPrice")
    sale = [c["col"] for c in tpl.by_key("VenderCategoryValue")]
    seen, by_spu = set(), {}
    for i, row in enumerate(rows):
        where = "第 %d 行（%s/%s）" % (tpl.data_row + i, row.get(spu_col), row.get(sku_col))
        for c in tpl.cols:
            v = row.get(c["col"])
            tag = "%s %s:%s" % (where, c["col"], c["name"])
            if v is None:
                if c["required"]:
                    problems.append("%s 必填，现在是空的" % tag)
                continue
            why = tpl.check_value(c, v)
            if why:
                problems.append("%s = %r：%s" % (tag, v, why))
        ident = (row.get(spu_col), row.get(sku_col))
        if ident in seen:
            problems.append("%s 商品绑定 + sku标识 重复" % where)
        seen.add(ident)
        by_spu.setdefault(row.get(spu_col), []).append(row)
        if mkt and jd and cost and all(isinstance(row.get(k), (int, float)) for k in (mkt, jd, cost)):
            if not (row[mkt] > row[jd] >= row[cost]):
                problems.append("%s 价格要满足 市场价＞京东价≥采购价，现在是 %s / %s / %s"
                                % (where, row[mkt], row[jd], row[cost]))
    for spu, rs in by_spu.items():
        for c in tpl.cols:
            if c["spu_level"] and len({rs_[c["col"]] if c["col"] in rs_ else None for rs_ in rs}) > 1:
                problems.append("SPU %s 的 %s:%s 是绿色列，各行必须一致，现在是 %s" % (
                    spu, c["col"], c["name"], [r.get(c["col"]) for r in rs]))
        if len(rs) > 1 and sale:
            combos = [tuple(r.get(k) for k in sale) for r in rs]
            if any(not any(cb) for cb in combos):
                problems.append("SPU %s 有多个 SKU，每行都要填销售属性（%s 至少一个）来区分" % (
                    spu, "、".join("%s:%s" % (k, tpl.by_col[k]["name"]) for k in sale)))
            elif len(set(combos)) != len(combos):
                problems.append("SPU %s 有 SKU 的销售属性组合重复：%s" % (spu, combos))
    return problems


def check_images(pkg, rows, tpl, show=None):
    """图片文件夹。返回 (问题清单, {目录: 张数})。"""
    problems, counts = [], {}
    root = os.path.join(pkg, jdpub.IMG_ROOT)
    if not os.path.isdir(root):
        return ["包里没有「%s」目录" % jdpub.IMG_ROOT], counts
    spu_col = tpl.by_key("ProductBindColumn")[0]["col"]
    sku_col = tpl.by_key("SkuIdentityColumn")[0]["col"]
    want = {}
    for r in rows:
        want.setdefault(str(r.get(spu_col)), []).append(str(r.get(sku_col)))
    have = sorted(d for d in os.listdir(root) if not d.startswith("."))
    for d in have:
        if d not in want:
            problems.append("图片目录 %s 在表里没有对应的商品绑定" % d)
    for spu, skus in want.items():
        base = os.path.join(root, spu)
        if not os.path.isdir(base):
            problems.append("表里的商品绑定 %s 没有图片目录" % spu)
            continue
        for name in sorted(os.listdir(base)):
            p = os.path.join(base, name)
            if name.startswith("."):
                problems.append("隐藏文件 %s" % p)
            elif not os.path.isdir(p):
                problems.append("%s 不该直接放文件（图片要放进 主图 / 长图 / 透图 / 商品详情）" % p)
            elif name in jdpub.RULES:
                counts["%s/%s" % (spu, name)] = jdpub.check_image_dir(p, name, problems, show)
            elif name in skus:
                for sub in sorted(os.listdir(p)):
                    q = os.path.join(p, sub)
                    if sub in jdpub.RULES and os.path.isdir(q):
                        counts["%s/%s/%s" % (spu, name, sub)] = jdpub.check_image_dir(q, sub, problems, show)
                    else:
                        problems.append("%s：SKU 目录下只认 主图 / 长图 / 透图 / 商品详情" % q)
            else:
                problems.append("%s：既不是 主图 / 长图 / 透图 / 商品详情，也不是表里 %s 的 sku标识（%s）"
                                % (p, spu, "、".join(skus)))
        for sku in skus:
            if not counts.get("%s/主图" % spu) and not counts.get("%s/%s/主图" % (spu, sku)):
                problems.append("%s/%s 没有主图（SPU 层 主图/ 与 SKU 层 %s/主图/ 至少放一处）" % (spu, sku, sku))
    for k, n in counts.items():
        if n == 0:
            problems.append("空目录 %s（不用的目录直接不建）" % k)
    return problems, counts


def verify(pkg, tpl_path, show=print):
    """返回 (问题清单, 数据行, 各图片目录张数)。"""
    tpl = jdpub.Template(jdpub.find_xlsx(tpl_path))
    problems = []
    top = sorted(os.listdir(pkg))
    xlsxs = [f for f in top if f.lower().endswith(".xlsx")]
    extra = [f for f in top if f != jdpub.IMG_ROOT and f not in xlsxs]
    if extra:
        problems.append("包顶层多了：%s（只能有「%s」和一张 xlsx）" % (extra, jdpub.IMG_ROOT))
    if len(xlsxs) != 1:
        return problems + ["包顶层要恰好一张 xlsx，现在是 %s" % xlsxs], [], {}
    if xlsxs[0] != os.path.basename(tpl.path):
        problems.append("表格文件名 %s 要沿用模板原名 %s" % (xlsxs[0], os.path.basename(tpl.path)))
    for root, _dirs, files in os.walk(pkg):
        problems += ["隐藏文件 %s" % os.path.join(root, f) for f in files if f.startswith((".", "~"))]
    rows, p1 = read_rows(os.path.join(pkg, xlsxs[0]), tpl)
    problems += p1
    if rows:
        problems += check_rows(rows, tpl)
    p2, counts = check_images(pkg, rows, tpl, show)
    problems += p2
    edit = tpl.by_key("WareEditor|EditType")
    if edit and rows:
        for spu in dict.fromkeys(str(r.get(tpl.by_key("ProductBindColumn")[0]["col"])) for r in rows):
            mine = [r for r in rows if str(r.get(tpl.by_key("ProductBindColumn")[0]["col"])) == spu]
            has_detail = any(k.startswith(spu + "/") and k.endswith("/商品详情") and n for k, n in counts.items())
            if any(r.get(edit[0]["col"]) == "图文编辑" for r in mine) and not has_detail:
                problems.append("SPU %s 的编辑方式填了「图文编辑」，但没有放商品详情图" % spu)
    prefix = os.path.join(os.path.abspath(pkg), "")
    problems = [p.replace(prefix, "").replace(os.path.join(pkg, ""), "") for p in problems]   # 路径只留包内相对部分
    return list(dict.fromkeys(problems)), rows, counts


def make_zip(pkg, dst):
    """包内顶层 = 批量发品图片文件夹/ + xlsx，不套包目录这一层（京麦下载的模板包就是这个结构）。"""
    if os.path.exists(dst):
        os.remove(dst)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    n = 0
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for root, dirs, files in os.walk(pkg):
            dirs.sort()
            rel = os.path.relpath(root, pkg)
            if rel != ".":
                z.writestr(rel.replace(os.sep, "/") + "/", b"")
            for f in sorted(files):
                arc = f if rel == "." else rel.replace(os.sep, "/") + "/" + f
                z.write(os.path.join(root, f), arc)
                n += 1
    return n, os.path.getsize(dst)


if __name__ == "__main__":
    args = sys.argv[1:]
    zip_to = None
    if "--zip" in args:
        i = args.index("--zip")
        zip_to = args[i + 1]
        del args[i:i + 2]
    if len(args) != 2:
        raise SystemExit(__doc__)
    problems, rows, counts = verify(args[0], args[1])
    print("数据行 %d 行；图片目录 %d 个、共 %d 张" % (len(rows), len(counts), sum(counts.values())))
    if problems:
        print("问题（%d）：" % len(problems))
        for p in problems:
            print("  ✗ " + p)
        sys.exit(1)
    print("问题：无")
    if zip_to:
        n, size = make_zip(args[0], zip_to)
        print("已压缩：%s（%d 个文件，%.1f MB）" % (zip_to, n, size / 1e6))
        if size > 50 * 1024 * 1024:
            print("⚠ 这份 zip 超过 50MB。系统对单个产物有大小上限（出厂 50MB，管理员可能已调大）："
                  "如果它没有出现在本轮产物里，就是超了上限——请管理员在「管理中心 → AI 参数」调大"
                  "「单个产物大小上限」后重跑这一步；zip 仍留在工作区里。")
