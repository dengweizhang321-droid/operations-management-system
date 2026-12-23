"""列出素材目录里每张图的格式、尺寸、大小、是否透明，并标出它能直接放进哪类目录、要不要处理。

用法： python3 scan_images.py <素材目录> [<素材目录> …] [--sheet <输出目录>]

加 --sheet 另出「缩略图总览」（每张 12 格、格子下标着编号，编号对应的文件打印在清单里）：
先看总览认出每张图是什么，再只打开要读字的那几张（带价主图、参数图、证书、详情参数屏），不必几十张逐张开。

「可放」一列只按尺寸判（主图 = 1:1 方图、长图 = 3:4、透图 = 带透明的方图、详情 = 宽 ≥480）；
图里**画的是什么**（带价主图 / 参数图 / 证书 / 别的型号的参数表）脚本看不出来，要逐张打开看。
"""
import os
import sys

sys.dont_write_bytecode = True      # 不在技能目录里留 __pycache__（种子目录会被整个灌进技能库）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import jdpub  # noqa: E402
from PIL import Image, ImageOps  # noqa: E402


def classify(w, h, alpha):
    fits, todo = [], []
    if w == h:
        if alpha:
            fits.append("透图")
        fits.append("主图")
        if w > 1500:
            todo.append("边长 %d > 1500，放主图要缩（resize）" % w)
        if w < 480:
            todo.append("边长 %d < 480，太小不能用" % w)
    elif w * 4 == h * 3:
        fits.append("长图")
        if h > 1500:
            todo.append("高 %d > 1500，要缩到 750×1000 之类" % h)
    else:
        fits.append("详情")
        if w < 480:
            todo.append("宽 %d < 480，不能做详情" % w)
        if h > 1500:
            todo.append("高 %d > 1500，做详情要在留白处切开（split）" % h)
    return fits, todo


FONTS = ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
         "/System/Library/Fonts/PingFang.ttc", "/System/Library/Fonts/STHeiti Medium.ttc")


def contact_sheets(paths, out_dir, cols=4, rows=3, cell=380):
    """把图拼成总览图：每格一张缩略图，下面标「#编号 尺寸」。返回生成的文件。"""
    from PIL import ImageDraw, ImageFont

    font = None
    for f in FONTS:
        if os.path.exists(f):
            font = ImageFont.truetype(f, 20)
            break
    font = font or ImageFont.load_default()
    os.makedirs(out_dir, exist_ok=True)
    made, per = [], cols * rows
    for start in range(0, len(paths), per):
        chunk = paths[start:start + per]
        sheet = Image.new("RGB", (cols * (cell + 16) + 16, ((len(chunk) - 1) // cols + 1) * (cell + 52) + 16), "#d9d9d9")
        draw = ImageDraw.Draw(sheet)
        for i, p in enumerate(chunk):
            x, y = 16 + (i % cols) * (cell + 16), 16 + (i // cols) * (cell + 52)
            with Image.open(p) as im:
                im = ImageOps.exif_transpose(im)
                size = im.size
                im = im.convert("RGBA")
                im.thumbnail((cell, cell), Image.LANCZOS)
                tile = Image.new("RGBA", (cell, cell), "white")       # 透明图垫浅灰棋盘太花，直接垫白 + 细边
                tile.alpha_composite(im, ((cell - im.width) // 2, (cell - im.height) // 2))
            sheet.paste(tile.convert("RGB"), (x, y))
            draw.rectangle([x, y, x + cell - 1, y + cell - 1], outline="#8c8c8c")
            draw.text((x + 2, y + cell + 6), "#%d  %d×%d" % (start + i + 1, size[0], size[1]), fill="black", font=font)
        dst = os.path.join(out_dir, "总览_%02d.jpg" % (start // per + 1))
        sheet.save(dst, "JPEG", quality=85)
        made.append(dst)
    return made


def main(dirs, sheet_dir=None):
    n = 0
    listed = []
    for d in dirs:
        print("== %s" % d)
        for root, subdirs, files in os.walk(d):
            subdirs[:] = sorted(s for s in subdirs if s != "__MACOSX")
            for f in sorted(files):
                if f.startswith(".") or not f.lower().endswith(jdpub.IMAGE_EXTS):
                    continue
                p = os.path.join(root, f)
                try:
                    with Image.open(p) as im:
                        fmt, mode = im.format, im.mode
                        alpha, rotated = jdpub.has_alpha(im), jdpub.exif_rotated(im)
                        w, h = ImageOps.exif_transpose(im).size if rotated else im.size
                except Exception as e:  # noqa: BLE001 — 坏图只报不停
                    print("  %s  ✗ 打不开：%s" % (os.path.relpath(p, d), e))
                    continue
                size = os.path.getsize(p)
                fits, todo = classify(w, h, alpha)
                if rotated:
                    todo.append("带 EXIF 旋转标记（尺寸按转正后算，出包时自动转正）")
                if mode == "CMYK":
                    todo.append("CMYK 印刷色（出包转成 RGB，颜色可能有偏差，最好请设计导出 RGB）")
                if size > jdpub.MAX_IMAGE_BYTES:
                    todo.append("%.1f MB 超过单张 3MB（要 resize 缩小，方图一般缩到 800×800）" % (size / 1e6))
                n += 1
                listed.append(p)
                print("  #%-3d %-44s %-4s %5d×%-5d %7.1f KB %s 可放:%s%s" % (
                    n, os.path.relpath(p, d), fmt, w, h, size / 1024, "透明" if alpha else "    ",
                    "/".join(fits), ("  ⚠ " + "；".join(todo)) if todo else ""))
    print("共 %d 张图" % n)
    if sheet_dir and listed:
        for f in contact_sheets(listed, sheet_dir):
            print("总览图：%s" % f)


if __name__ == "__main__":
    args = sys.argv[1:]
    sheet = None
    if "--sheet" in args:
        i = args.index("--sheet")
        sheet = args[i + 1]
        del args[i:i + 2]
    if not args:
        raise SystemExit(__doc__)
    main(args, sheet)
