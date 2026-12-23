"""读京东批量发品模板的结构：每一列叫什么、必不必填、能填什么。填表之前先跑它。

用法： python3 inspect_template.py <模板 xlsx 或解包后的模板目录>
       python3 inspect_template.py <模板> --col AI AU        # 只看这几列的完整下拉选项与表头说明

输出每列一行：列字母、表头名（= 发品描述里列键「字母:表头名」的后半段）、必填、层级
（SPU 一致 = 绿色列，同一商品绑定下各行必须相同）、能填什么（下拉选项 / 数值范围 / 长度）、机器键。
给的是目录时，另列出模板包自带的图片文件夹骨架与说明文件（pdf 用 pdftotext 读）。
"""
import os
import re
import sys

sys.dont_write_bytecode = True      # 不在技能目录里留 __pycache__（种子目录会被整个灌进技能库）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jdpub  # noqa: E402


def describe(rule, full=False):
    if not rule:
        return "自由填写"
    t = rule["type"]
    if t == "list":
        opts = rule.get("options")
        if opts is None:
            return "下拉（选项在公式 %s 里，脚本读不出，照模板里的下拉填）" % rule.get("formula")
        if full or len(opts) <= 40:
            return "下拉：" + "、".join(opts)
        return "下拉：" + "、".join(opts[:25]) + "…共 %d 项（看全部：加参数 --col 列字母）" % len(opts)
    if t in ("whole", "decimal"):
        lo, hi = rule.get("min"), rule.get("max")
        rng = "%s~%s" % ("" if lo is None else ("%g" % lo), "" if hi is None or hi >= 2147483647 else ("%g" % hi))
        return ("整数 " if t == "whole" else "数字 ") + (rng if rng != "~" else "")
    if t == "textLength":
        return "文本，≤%d 字" % int(rule["max"]) if rule.get("max") is not None else "文本"
    if t == "custom":
        if "max_len" in rule:
            unit = "字符（汉字算 2）" if rule["lenb"] else "字"
            lo, hi = rule["min_len"], rule["max_len"]
            if hi is None:
                return "文本，必填"
            return "文本，%s%d %s" % ("%d~" % lo if lo else "≤", hi, unit)
        return "自定义校验 %s" % rule.get("formula")
    return t


def main(path, only=None):
    xlsx = jdpub.find_xlsx(path)
    t = jdpub.Template(xlsx)
    if only:
        for letter in only:
            c = t.by_col.get(letter.upper())
            if c is None:
                raise SystemExit("模板没有 %s 列" % letter)
            print("%s:%s  %s\n  表头说明：%s\n  %s" % (c["col"], c["name"], "必填" if c["required"] else "选填",
                                                c["hint"] or "无", describe(c["rule"], full=True)))
        return
    print("模板文件：%s（成品表格要沿用这个文件名）" % os.path.basename(xlsx))
    print("工作表：%s；数据从第 %d 行开始；共 %d 列" % (t.title, t.data_row, len(t.cols)))
    for name, vals in t.hidden_sheets:
        print("隐藏页 %s：%s（模板标识，脚本不会动它）" % (name, vals))
    print()
    print(t.notes.strip())
    print()
    print("列 | 表头名 | 必填 | 层级 | 能填什么 | 表头说明 | 机器键")
    prev = None
    for c in t.cols:
        group = " / ".join(c["path"][:-1])
        name = c["name"] + ("  〔%s〕" % group if group else "")
        level = "SPU一致" if c["spu_level"] else ("销售属性" if c["sale_prop"] else "")
        what = describe(c["rule"])
        m = re.search(r"multiSelect-(\d+)", c["key"])
        if m and int(m.group(1)) > 1 and prev is not None and prev["rule"] == c["rule"]:
            what = "同上一列（多选的第 N 个选项，不用就留空）"
        hint = c["hint"] if len(c["hint"]) <= 70 else c["hint"][:70] + "…"
        print("%-3s| %s | %s | %s | %s | %s | %s" % (
            c["col"], name, "必填" if c["required"] else "", level, what, hint, c["key"]))
        prev = c
    req = [("%s:%s" % (c["col"], c["name"])) for c in t.cols if c["required"]]
    print()
    print("必填列（%d）：%s" % (len(req), "、".join(req)))
    sale = [("%s:%s" % (c["col"], c["name"])) for c in t.by_key("VenderCategoryValue")]
    print("销售属性列（同一 SPU 多个 SKU 时靠它们区分，组合不许重复）：%s" % "、".join(sale))
    if os.path.isdir(path):
        print()
        print("模板包里的其它内容：")
        for root, dirs, files in os.walk(path):
            dirs[:] = sorted(d for d in dirs if d != "__MACOSX")
            rel = os.path.relpath(root, path)
            for f in sorted(files):
                if f.startswith(".") or os.path.join(root, f) == xlsx:
                    continue
                print("  文件 %s" % os.path.join(rel, f))
            if not files and not dirs:
                print("  空目录 %s/" % rel)


if __name__ == "__main__":
    args = sys.argv[1:]
    only = None
    if "--col" in args:
        i = args.index("--col")
        only = args[i + 1:]
        args = args[:i]
    if len(args) != 1 or (only is not None and not only):
        raise SystemExit(__doc__)
    main(args[0], only)
