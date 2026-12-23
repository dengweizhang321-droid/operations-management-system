"""把用户传来的 zip（京麦模板包、设计素材包）解到指定目录。

用法： python3 unpack.py <目标目录> <zip> [<zip> …]

每个 zip 解到 <目标目录>/<zip 文件名去后缀>/。比系统 unzip 多做三件：
- Windows 压的包文件名是 GBK，直接解会乱码——没有 UTF-8 标记的名字整包判一次是 UTF-8 还是 GBK
  （哪种解出来的中文 / 英文数字占比高用哪种；「透图」的 GBK 字节恰好也是合法 UTF-8，不能先到先得）；
- 跳过 __MACOSX/、.DS_Store、Thumbs.db 这类垃圾文件；
- 拒绝绝对路径与 `..`（不许解到目标目录之外），解压总量超过 2GB 直接停。
"""
import os
import sys
import zipfile

JUNK = ("__MACOSX/", ".DS_Store", "Thumbs.db", "desktop.ini")
MAX_TOTAL = 2 * 1024 ** 3


OFFICE_EXTS = (".xlsx", ".xlsm", ".docx", ".pptx")     # 它们内部也是 zip，但不是「要解开的包」


def _plausible(s):
    """文件名里「像正常名字」的字符数：英文数字符号、汉字、中文标点、全角字符。"""
    return sum(1 for c in s if " " <= c <= "~" or "\u4e00" <= c <= "\u9fff"
               or "\u3000" <= c <= "\u303f" or "\uff00" <= c <= "\uffef")


def pick_encoding(infos):
    """整包没声明 UTF-8 的文件名用哪种编码还原：UTF-8 与 GBK 都试，取「像正常名字」的字符占比高的；持平取 UTF-8。"""
    raws = [i.filename.encode("cp437", "replace") for i in infos if not i.flag_bits & 0x800]
    best, best_score = None, -1.0
    for enc in ("utf-8", "gb18030"):
        try:
            names = [r.decode(enc) for r in raws]
        except UnicodeDecodeError:
            continue
        score = sum(_plausible(n) for n in names) / max(1, sum(len(n) for n in names))
        if score > best_score:
            best, best_score = enc, score
    return best


def real_name(info, enc):
    if info.flag_bits & 0x800 or enc is None:      # 已声明 UTF-8；或两种都解不开，原样用
        return info.filename
    return info.filename.encode("cp437", "replace").decode(enc)


def unpack(zpath, dest_root):
    stem = os.path.splitext(os.path.basename(zpath))[0]
    dest = os.path.join(dest_root, stem)
    os.makedirs(dest, exist_ok=True)
    base = os.path.realpath(dest)
    n = total = 0
    with zipfile.ZipFile(zpath) as z:
        declared = sum(i.file_size for i in z.infolist())
        if declared > MAX_TOTAL:
            raise SystemExit("%s 解开有 %.1f GB，超过 2GB 上限，没解。" % (zpath, declared / 1024 ** 3))
        enc = pick_encoding(z.infolist())
        for info in z.infolist():
            name = real_name(info, enc).replace("\\", "/")
            if any(j in name for j in JUNK):
                continue
            target = os.path.realpath(os.path.join(base, name))
            if target != base and not target.startswith(base + os.sep):
                raise SystemExit("%s 里有越界路径 %r，整包没解。" % (zpath, name))
            if name.endswith("/"):                 # 空目录也建出来（模板包自带的图片文件夹骨架）
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_TOTAL:
                        raise SystemExit("%s 实际解出的内容超过 2GB，已停。" % zpath)
                    out.write(chunk)
            n += 1
    print("%s → %s（%d 个文件，%.1f MB）" % (os.path.basename(zpath), dest, n, total / 1e6))
    return dest


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    for zp in sys.argv[2:]:
        if zp.lower().endswith(OFFICE_EXTS) or not zipfile.is_zipfile(zp):
            print("%s 不是要解的压缩包，跳过（单张图片 / xlsx 不用解，直接用原路径）" % zp)
            continue
        unpack(zp, sys.argv[1])
