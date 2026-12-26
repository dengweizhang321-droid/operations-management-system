# -*- coding: utf-8 -*-
"""京东（jcap）「请点击上图中的：」图标点选验证的自动处理。

只做一种：jcap 2.8.6 的 `data-v-16d99039`（captchaType=2，点选 icon）。
现场结构：

  `#cpc_img`              275×170 的 JPEG 主图
  `.cpc-img-overlay`      盖在主图上的点击层（点一下它就把 x/y 交给 checkCaptcha）
  `#captcha_dom .tip_pic` 108×36 的提示图，目标图标就在里面
  `.tip_text`             「请点击上图中的：」

**只点一下**：这个组件没有「确定」按钮——click handler 里直接调 checkCaptcha；
`{ht, wt, x, y}` 的 x/y 是相对主图（overlay）的 CSS 像素。

识别思路（参考 cv-cat/JdApis 的 `solve_click`）：用随包的 U2NetP 对提示图做显著性
分割，把目标图标抠出来（带 mask），再在主图上按 0.70~1.40 做多尺度带 mask 的模板匹配。
置信度不过 / 定位不到就**不点**，交给人工。模型与出处见
`jd_icon_assets/README.md`。

调用方式只有 :func:`try_solve`：同步 Playwright 的 Page，在 `session.py` 的 PW 线程
上调用。返回同 slider 的短 dict：`{"status": "solved"|"failed"|"not_found",
"attempts": int, "detail": str}`。
"""
import os
import random
import time

import numpy as np

from jd_slider_assist import _frame_offset, _outcome_text, _page_text, _src_bytes

#: 松手点击后等判定的上限（秒）。
RESULT_WAIT_SEC = 7.0
#: 失败后等下一题刷出的上限（秒）。
REFRESH_WAIT_SEC = 4.0
#: 模板匹配的接收线（参考实现 0.72；真样图实测 0.977）。
MIN_SCORE = 0.72

_MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "jd_icon_assets", "u2netp.onnx")
_SESSION = None

_STATE_JS = """() => {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = window.getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden' && cs.opacity !== '0';
  };
  const img = document.querySelector('#cpc_img');
  const overlay = document.querySelector('.cpc-img-overlay');
  const tip = document.querySelector('#captcha_dom .tip_pic');
  if (!visible(img) || !visible(overlay) || !visible(tip)) return null;
  const text = document.body ? (document.body.innerText || '') : '';
  if (text.indexOf('请点击上图中的') < 0 && text.indexOf('請點擊上圖中的') < 0) return null;
  if (!img.naturalWidth || !img.naturalHeight) return null;
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return {x: r.x, y: r.y, w: r.width, h: r.height};
  };
  return {
    img: {src: img.src, nw: img.naturalWidth, nh: img.naturalHeight, box: box(img)},
    overlay: {box: box(overlay)},
    tip: {src: tip.src, nw: tip.naturalWidth, nh: tip.naturalHeight, box: box(tip)}
  };
}"""


def _session():
    """进程里只建一次 onnxruntime 会话（加载 4.4 MB 的 u2netp）。"""
    global _SESSION
    if _SESSION is None:
        import onnxruntime as ort
        _SESSION = ort.InferenceSession(_MODEL_PATH, providers=["CPUExecutionProvider"])
    return _SESSION


def _saliency(tip_bgr):
    """U2NetP 对提示图做显著目标分割，返回与 tip 同尺寸的 0..1 概率图。"""
    import cv2

    rgb = cv2.cvtColor(tip_bgr, cv2.COLOR_BGR2RGB)
    resized = cv2.resize(rgb, (320, 320), interpolation=cv2.INTER_LANCZOS4).astype(np.float32)
    resized /= max(float(resized.max()), 1e-6)
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    tensor = ((resized - mean) / std).transpose(2, 0, 1)[None].astype(np.float32)
    sess = _session()
    pred = sess.run(None, {sess.get_inputs()[0].name: tensor})[0][:, 0]
    pred = np.squeeze(pred)
    pred -= float(pred.min())
    pred /= max(float(pred.max()), 1e-6)
    return cv2.resize(pred.astype(np.float32), (tip_bgr.shape[1], tip_bgr.shape[0]),
                      interpolation=cv2.INTER_LANCZOS4)


def _hist_intersection(a, b):
    """两个 masked-pixel 数组的 8×8×8 BGR 直方图相交度（0..1）。"""
    ha = np.histogramdd(a.reshape(-1, 3), bins=(8, 8, 8), range=((0, 256),) * 3)[0]
    hb = np.histogramdd(b.reshape(-1, 3), bins=(8, 8, 8), range=((0, 256),) * 3)[0]
    total = float(ha.sum()) or 1.0
    return float(np.minimum(ha, hb).sum() / total)


def locate_click_point(main_png, tip_png):
    """从提示图里抠目标图标，再在主图里找到它。返回主图像素坐标的 dict 或 None。

    参考 cv-cat/JdApis 的 solve_click：U2NetP 对提示图做显著性 → 取最大连通域 →
    带 mask 的多尺度 TM_CCORR_NORMED。**但只取 CCORR 最高分会错**：2026-12-23
    实测一张「紫夜湖 + 5 个卡通」的题，鸟的提示图 CCORR 把同形的小羊也打到 0.969
    （鸟 0.972），点羊失败。于是把前几名候选做第二判据——mask 内 8×8×8 BGR
    直方图相交（鸟 0.453 vs 羊 0.330）——用 ``ccorr * (0.55 + 0.45 * hist)``
    重排；同一张题上鸟 .733 vs 羊 .677，再点就过。

    返回的 ``x/y`` 是主图原图像素坐标的匹配框中心，还得按 ``box.w / naturalWidth``
    换算成 overlay 的 CSS 像素再点。``score`` 是重排前的 CCORR 最高分（可审计），
    ``rank_score`` 是重排后的分。
    """
    import cv2

    image = cv2.imdecode(np.frombuffer(main_png, np.uint8), cv2.IMREAD_COLOR)
    tip = cv2.imdecode(np.frombuffer(tip_png, np.uint8), cv2.IMREAD_COLOR)
    if image is None or tip is None:
        return None
    sal = _saliency(tip)
    threshold = max(0.25, float(sal.max()) * 0.35)
    binary = (sal >= threshold).astype(np.uint8)
    count, labels, stats, _ = cv2.connectedComponentsWithStats(binary, 8)
    candidates = []
    for index in range(1, count):
        x, y, width, height, area = map(int, stats[index])
        if area < 12 or width < 3 or height < 3:
            continue
        candidates.append((float(sal[labels == index].sum()), x, y, width, height))
    if not candidates:
        return None
    _, x, y, width, height = max(candidates)
    padding = 2
    x = max(0, x - padding)
    y = max(0, y - padding)
    width = min(tip.shape[1] - x, width + 2 * padding)
    height = min(tip.shape[0] - y, height + 2 * padding)
    template = tip[y:y + height, x:x + width]
    mask = (sal[y:y + height, x:x + width] >= threshold).astype(np.uint8) * 255

    # 每个尺度取前几个峰（不只取全局最大）——不然次高候选没机会被重排。
    peaks = []
    for scale in np.linspace(0.70, 1.40, 15):
        scaled_w = max(4, int(round(width * float(scale))))
        scaled_h = max(4, int(round(height * float(scale))))
        if scaled_w >= image.shape[1] or scaled_h >= image.shape[0]:
            continue
        scaled = cv2.resize(template, (scaled_w, scaled_h), interpolation=cv2.INTER_CUBIC)
        scaled_mask = cv2.resize(mask, (scaled_w, scaled_h), interpolation=cv2.INTER_NEAREST)
        scores = cv2.matchTemplate(image, scaled, cv2.TM_CCORR_NORMED, mask=scaled_mask)
        scores = np.nan_to_num(scores, nan=-1.0, posinf=-1.0, neginf=-1.0)
        flat = np.argsort(scores.ravel())[::-1][:1000]
        taken = []
        for fi in flat:
            yy, xx = divmod(int(fi), scores.shape[1])
            if any(abs(xx - tx) < 6 and abs(yy - ty) < 6 for tx, ty in taken):
                continue
            taken.append((xx, yy))
            peaks.append((float(scores[yy, xx]), xx + scaled_w / 2.0, yy + scaled_h / 2.0,
                          float(scale), scaled_w, scaled_h))
            if len(taken) >= 4:
                break
    if not peaks:
        return None
    peaks.sort(key=lambda p: p[0], reverse=True)
    clusters = []
    for p in peaks:
        if any(abs(p[1] - c[1]) <= 10 and abs(p[2] - c[2]) <= 10 for c in clusters):
            continue
        clusters.append(p)
        if len(clusters) >= 8:
            break

    best = None
    for score, cx, cy, scale, sw, sh in clusters:
        if score < MIN_SCORE:
            continue
        lx = int(round(cx - sw / 2.0))
        ly = int(round(cy - sh / 2.0))
        if lx < 0 or ly < 0 or lx + sw > image.shape[1] or ly + sh > image.shape[0]:
            continue
        patch = image[ly:ly + sh, lx:lx + sw].astype(np.float32)
        tmpl = cv2.resize(template, (sw, sh), interpolation=cv2.INTER_CUBIC).astype(np.float32)
        mm = cv2.resize(mask, (sw, sh), interpolation=cv2.INTER_NEAREST) > 0
        if not mm.any():
            continue
        hist = _hist_intersection(tmpl[mm], patch[mm])
        rank_score = score * (0.55 + 0.45 * hist)
        if best is None or rank_score > best["rank_score"]:
            best = {"x": round(float(cx), 2), "y": round(float(cy), 2),
                    "score": round(score, 4), "rank_score": round(rank_score, 4),
                    "hist": round(hist, 4), "scale": scale}
    if best is None:
        return None
    return best


def _read_state(frame):
    try:
        st = frame.evaluate(_STATE_JS)
    except Exception:  # noqa: BLE001 — frame 在导航 / 被替换
        return None
    if not isinstance(st, dict):
        return None
    try:
        img, tip, overlay = st["img"], st["tip"], st["overlay"]
        if int(img["nw"]) <= 0 or int(img["nh"]) <= 0:
            return None
        if float(img["box"]["w"]) <= 0 or float(img["box"]["h"]) <= 0:
            return None
        if float(overlay["box"]["w"]) <= 0 or float(overlay["box"]["h"]) <= 0:
            return None
        if float(tip["box"]["w"]) <= 0 or float(tip["box"]["h"]) <= 0:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return st


def _find(page):
    """所有 frame 里找第一张可见的「请点击上图中的：」。返回 (frame, state) / (None, None)。"""
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001
        return None, None
    for frame in frames:
        st = _read_state(frame)
        if st is not None:
            return frame, st
    return None, None


def _wait_outcome(page, url_before, deadline):
    """点击后等判定文字或弹窗消失；返回 solved / failed / pending。"""
    gone_at = None
    end = min(deadline, time.monotonic() + RESULT_WAIT_SEC)
    while time.monotonic() < end:
        time.sleep(0.2)
        out = _outcome_text(_page_text(page))
        if out == "failed":
            return "failed"
        if out == "solved":
            # 看到「验证成功」时弹窗/提示还在（“安全验证”“请点击上图中的”仍是可见文字）。
            # 要等它收掉再回 solved——否则 session._human_prompt 马上把残留文案又判成
            # needs_human，等于白过了。真页 0.3~1s 内收；给 2s，超时也按通过（提示已出）。
            close_end = min(end, time.monotonic() + 2.0)
            while time.monotonic() < close_end:
                _, st = _find(page)
                if st is None:
                    break
                time.sleep(0.1)
            return "solved"
        _, st = _find(page)
        if st is None:
            if gone_at is None:
                gone_at = time.monotonic()
            if page.url != url_before or time.monotonic() - gone_at > 1.2:
                return "solved"
        else:
            gone_at = None
    return "pending"


def _click_point(page, frame, st, point, rng):
    """按原图坐标 × 显示缩放换算成 overlay 上的 CSS 坐标，鼠标点一下。"""
    img = st["img"]
    box = img["box"]
    scale = float(box["w"]) / float(img["nw"])
    ox, oy = _frame_offset(frame)
    x = ox + float(box["x"]) + float(point["x"]) * scale
    y = oy + float(box["y"]) + float(point["y"]) * scale
    page.mouse.move(x + rng.uniform(-18, 18), y + rng.uniform(-12, 12))
    time.sleep(rng.uniform(0.04, 0.10))
    page.mouse.move(x, y)
    time.sleep(rng.uniform(0.06, 0.14))
    page.mouse.click(x, y)
    return x, y


def _refresh(page, frame, old_src, deadline):
    """失败后等题目刷新（或点一下「刷新」）；返回 (frame, state) 或 (None, None)。"""
    end = min(deadline, time.monotonic() + REFRESH_WAIT_SEC)
    clicked = False
    while time.monotonic() < end:
        time.sleep(0.25)
        fr, st = _find(page)
        if st is not None and st["img"]["src"] != old_src:
            return fr, st
        if not clicked and time.monotonic() > end - REFRESH_WAIT_SEC + 1.2:
            clicked = True
            try:
                frame.evaluate("""() => {
                  const b = document.querySelector('#captcha_dom [aria-label="刷新"], #captcha_dom .jcap_refresh');
                  if (b) b.click();
                }""")
            except Exception:  # noqa: BLE001
                pass
    return None, None


def try_solve(page, *, wait_s=0.0, max_attempts=2, deadline=None, rng=None):
    """看到「请点击上图中的：」就定位图标点一下；没有就 ``not_found``。

    :param wait_s: 最多等多久让它出现（它是登录提交后异步弹的）
    :param max_attempts: 最多点几次（失败后等它换题或刷新后再点）
    :param deadline: ``time.monotonic()`` 的绝对上限
    """
    rng = rng or random
    started = time.monotonic()
    if deadline is None:
        deadline = started + wait_s + RESULT_WAIT_SEC + 3.0 * max(1, max_attempts)
    frame, st = _find(page)
    if frame is None and wait_s > 0:
        end = min(deadline, started + wait_s)
        while frame is None and time.monotonic() < end:
            time.sleep(0.25)
            frame, st = _find(page)
    if frame is None:
        return {"status": "not_found", "attempts": 0, "detail": ""}

    attempts = 0
    detail = ""
    while attempts < max(1, max_attempts) and time.monotonic() < deadline:
        attempts += 1
        try:
            main_png = _src_bytes(page, st["img"]["src"])
            tip_png = _src_bytes(page, st["tip"]["src"])
            point = locate_click_point(main_png, tip_png)
        except Exception as e:  # noqa: BLE001
            return {"status": "failed", "attempts": attempts,
                    "detail": f"京东点选图标识别异常：{type(e).__name__}"}
        if point is None:
            detail = "京东点选图标定位失败，未点击"
            break
        url_before = page.url
        _click_point(page, frame, st, point, rng)
        out = _wait_outcome(page, url_before, deadline)
        if out == "solved":
            return {"status": "solved", "attempts": attempts, "detail": "京东点选图标已通过"}
        if out == "pending":
            detail = "京东点选图标后等不到判定"
            break
        if attempts >= max_attempts:
            break
        old_src = st["img"]["src"]
        fr, nst = _refresh(page, frame, old_src, deadline)
        if fr is None:
            detail = "京东点选图标未通过，且没等到刷新"
            break
        frame, st = fr, nst
    return {"status": "failed", "attempts": attempts,
            "detail": detail or "京东点选图标未通过"}
