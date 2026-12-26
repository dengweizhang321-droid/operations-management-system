# -*- coding: utf-8 -*-
"""京东（jcap）「拖动箭头填充拼图」的自动处理。

只做一种：jcap 2.8.6 的拖拽拼图（`data-v-1a5669b7` 那个组件）。页面结构（现场抓过）：

  `#main_img`  背景图，带一个白色描边的缺口（JPEG，275×170）
  `#slot_img`  拼图块（透明 PNG，65×170，绝对定位在 main 左上）
  `img.move-img` 箭头把手（48×48），向右拖 → slot 的 translateX 与鼠标位移 1:1
  `.slideTip`  文案「拖动箭头填充拼图」（同文案另有别的组件，一定要三个元素齐全才动手）

`captcha.Type` 是 `code_25_1`。提交给后端的 `list` 是 `[[dx, dy, dt], ...]`，所以位移、
纵向微抖与间隔都按轨迹发出（见 `build_track`）。

调用方式只有 :func:`try_solve`：同步 Playwright 的 Page，**在浏览器专属线程上调用**
（`session.py` 的 PW 线程）。返回一个短 dict：

    {"status": "solved" | "failed" | "not_found", "attempts": int, "detail": str}

`failed` 表示看到了这一种拼图但没通过（或结果等不到），调用方照旧转人工；
`not_found` 表示现在没有这一种拼图（别的滑块/点选验证不归这里管）。

⚠️ 2026-12-23 真账号实测：这道拼图过了以后，京东还会接着弹「请点击上图中的：」
（点选图标，模板 `jd_icon_assist.py` 负责）。本模块只做拼图；若图标那种也没过，
session.py 的 `_human_prompt` 会把文案判为 needs_human，停下交发起人。
"""
import base64
import random
import time
import urllib.parse

#: 松手后等判定文字的上限（秒）。
RESULT_WAIT_SEC = 7.0
#: ddddocr 1.6.1 的 slide_match 会带 confidence；低于这个值不拖（留着现场转人工）。
#: 2026-12-23 实测条纹背景的真题：正确峰 0.137、次峰 0.064（绝对分值低但峰很干净），
#: 所以门槛不能按「像不像 0.3」定；取 0.05，正确但低置信的那种也拖。
MIN_CONFIDENCE = 0.05
#: 失败后重新刷出下一题的上限（秒）。刷不出来就不再拖第二次。
REFRESH_WAIT_SEC = 4.0

#: 与现场 DOM 对拿过：实际命中的就是这个组件（见模块 docstring）。
_HANDLE_SELECTOR = "img.move-img, #slider, #slider-div"

_SUCCESS_TEXT = ("验证成功", "验证通过")
_FAIL_TEXT = ("没有对齐", "验证失败", "请再来一次", "请重试")

_STATE_JS = """(sel) => {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = window.getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden'
      && cs.opacity !== '0';
  };
  const main = document.querySelector('#main_img');
  const slot = document.querySelector('#slot_img');
  if (!visible(main) || !visible(slot)) return null;
  const handles = Array.from(document.querySelectorAll(sel || '')).filter(visible);
  if (!handles.length) return null;
  const h = handles[0];
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return {x: r.x, y: r.y, w: r.width, h: r.height};
  };
  return {
    main: {src: main.src, nw: main.naturalWidth, nh: main.naturalHeight, box: box(main)},
    slot: {src: slot.src, nw: slot.naturalWidth, nh: slot.naturalHeight, box: box(slot)},
    handle: {box: box(h)}
  };
}"""


_OCR = None


def _ocr():
    """进程里只建一次 ddddocr 实例（初始化会载模型）。延迟 import，别拖慢会话启动。"""
    global _OCR
    if _OCR is None:
        import ddddocr
        _OCR = ddddocr.DdddOcr(det=False, ocr=False, show_ad=False)
    return _OCR


def _src_bytes(page, src):
    """data: URL 直接解码；http(s) 用页面同一条请求上下文带 cookie 拿。"""
    src = str(src or "")
    if src.startswith("data:"):
        head, _, data = src.partition(",")
        if ";base64" in head.lower():
            return base64.b64decode(data)
        return urllib.parse.unquote_to_bytes(data)
    resp = page.request.get(src)
    if not resp.ok:
        raise RuntimeError(f"图片 HTTP {resp.status}")
    return resp.body()


def _read_state(frame):
    """读一次当前 frame 里的这套拼图；不是这一种 / 不可见 / 没加载完 → None。"""
    try:
        st = frame.evaluate(_STATE_JS, _HANDLE_SELECTOR)
    except Exception:  # noqa: BLE001 — frame 在导航 / 被替换
        return None
    if not isinstance(st, dict):
        return None
    main, slot, handle = st.get("main"), st.get("slot"), st.get("handle")
    try:
        if int(main["nw"]) <= 0 or int(main["nh"]) <= 0:
            return None
        if int(slot["nw"]) <= 0 or int(slot["nh"]) <= 0:
            return None
        for k in ("w", "h"):
            if float(main["box"][k]) <= 0 or float(slot["box"][k]) <= 0:
                return None
            if float(handle["box"][k]) <= 0:
                return None
    except (KeyError, TypeError, ValueError):
        return None
    return st


def _find(page):
    """在所有 frame 里找第一套可见的 JD 拖拽拼图。返回 (frame, state) 或 (None, None)。"""
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001
        return None, None
    for frame in frames:
        st = _read_state(frame)
        if st is not None:
            return frame, st
    return None, None


def _frame_offset(frame):
    """frame 内 getBoundingClientRect 的坐标 → 主 frame 视口坐标（鼠标用的那套）。"""
    if frame.parent_frame is None:
        return 0.0, 0.0
    try:
        fb = frame.frame_element().bounding_box()
    except Exception:  # noqa: BLE001
        return 0.0, 0.0
    if not fb:
        return 0.0, 0.0
    return float(fb["x"]), float(fb["y"])


def _outcome_text(text):
    """只看文案判结果：solved / failed / ""。页面正文可能混着别的内容，用关键词认。"""
    s = str(text or "")
    if any(t in s for t in _SUCCESS_TEXT):
        return "solved"
    if any(t in s for t in _FAIL_TEXT):
        return "failed"
    return ""


def _page_text(page):
    out = []
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001
        return ""
    for frame in frames:
        try:
            t = frame.evaluate("() => (document.body && document.body.innerText || '').slice(0, 1200)")
            if t:
                out.append(str(t))
        except Exception:  # noqa: BLE001
            pass
    return "\n".join(out)


def locate_offset(slot_png, bg_png, slot_w, slot_h):
    """ddddocr 定位缺口：返回背景图原始像素下的「slot 左上角应移到哪」(x0, y0)。

    ddddocr 1.6.1 返回的 ``target`` 是**模板中心**（``max_loc + 模板宽//2``），不是左上角，
    也不带 alpha 裁剪（1.6.1 换了实现，旧版文档里的 ``target_x/target_y`` 现在是中心）。
    所以 ``x0 = target[0] - slot_w // 2``。京东 `#slot_img` 与 `#main_img` 同顶对齐 →
    拼图块只横向移动，y0 必须是 0 附近，偏了就说明匹配到别处了，返回 None 交给人工。
    """
    res = _ocr().slide_match(slot_png, bg_png, simple_target=False)
    if not isinstance(res, dict):
        return None
    center = res.get("target") or []
    try:
        cx, cy = float(center[0]), float(center[1])
    except (IndexError, TypeError, ValueError):
        return None
    x0 = int(round(cx)) - int(slot_w) // 2
    y0 = int(round(cy)) - int(slot_h) // 2
    conf = res.get("confidence")
    if conf is not None and float(conf) < MIN_CONFIDENCE:
        return None
    return x0, y0


def _css_delta(st, x0, y0):
    """背景图原始像素 → 页面 CSS 像素下的位移（含当前已经拖过的偏移）。

    页面把 main_img 缩放到 `box.w` 显示（现场 275→290，比 1 大），所以必须按
    `box.w / naturalWidth` 缩放。当前 slot 可能已经不在最左（上一轮拖歪过），
    用 rect 的现有左缘减掉就得到这一轮还要走的距离。
    """
    main = st["main"]
    scale = float(main["box"]["w"]) / float(main["nw"])
    target_x = x0 * scale
    current = float(st["slot"]["box"]["x"]) - float(main["box"]["x"])
    return target_x - current


def build_track(distance, rng=None):
    """纯函数：把 distance 像素拆成 [(dx, dy, delay_s), ...]。

    三次贝塞尔（P1/P2 随机偏置）+ smoothstep 采样：起步慢、中段快、收尾慢。
    x 单调不减且末点精确到 distance（京东的 list 末项就是位移答案，过冲再回落
    会被判未对齐）；y 只做小幅漂移；时间间隔 10~24ms 一拍，偶尔加个 30~70ms 的
    小停顿。**不保证通过**——只是把常见真人鼠标的形状参数化，判定仍由平台做。
    """
    rng = rng or random
    if distance <= 0:
        return []
    n = rng.randint(45, 90)
    x3 = float(distance)
    y3 = rng.uniform(-1.5, 1.5)
    x1 = x3 * rng.uniform(0.18, 0.30)
    y1 = rng.uniform(-6.0, 6.0)
    x2 = x3 * rng.uniform(0.72, 0.88)
    y2 = rng.uniform(-5.0, 2.0)
    track = []
    pause_at = {rng.randint(4, max(5, n // 3)), rng.randint(max(6, n // 3), max(7, 2 * n // 3))}
    for i in range(1, n + 1):
        s = i / n
        t = s * s * (3 - 2 * s)                 # smoothstep：两端密、中间快
        u = 1 - t
        x = u ** 3 * 0 + 3 * u * u * t * x1 + 3 * u * t * t * x2 + t ** 3 * x3
        y = u ** 3 * 0 + 3 * u * u * t * y1 + 3 * u * t * t * y2 + t ** 3 * y3
        delay = rng.uniform(0.010, 0.024)
        if i in pause_at and i < n:
            delay += rng.uniform(0.030, 0.070)
        track.append((x if i == n else round(x, 1), round(y, 1), delay))
    track[-1] = (x3, round(y3, 1), track[-1][2])
    return track


def _drag(page, frame, st, distance, deadline, rng):
    """按住箭头把手，按贝塞尔轨迹拖 distance CSS 像素，松手后等结果。"""
    hb = st["handle"]["box"]
    ox, oy = _frame_offset(frame)
    sx = ox + float(hb["x"]) + float(hb["w"]) * rng.uniform(0.42, 0.58)
    sy = oy + float(hb["y"]) + float(hb["h"]) * rng.uniform(0.42, 0.58)
    url_before = page.url

    # 先靠近再按下：不在把手上凭空出现一次 mousedown。
    page.mouse.move(sx - rng.uniform(35, 110), sy + rng.uniform(-24, 24))
    time.sleep(rng.uniform(0.05, 0.12))
    page.mouse.move(sx + rng.uniform(-1, 1), sy + rng.uniform(-1, 1))
    time.sleep(rng.uniform(0.08, 0.18))
    page.mouse.down()
    try:
        time.sleep(rng.uniform(0.09, 0.16))      # 按下后的停顿
        for dx, dy, delay in build_track(distance, rng):
            if time.monotonic() >= deadline:
                break
            page.mouse.move(sx + dx, sy + dy)
            time.sleep(delay)
        page.mouse.move(sx + distance, sy + rng.uniform(-0.8, 0.8))
        time.sleep(rng.uniform(0.04, 0.10))
    finally:
        page.mouse.up()
    return _wait_outcome(page, url_before, deadline)


def _wait_outcome(page, url_before, deadline):
    """松手后等平台判定。返回 solved / failed / pending。

    成功时 jcap 会显示 `验证成功`（langMap.code_13）随后关弹窗；失败时会显示
    「没有对齐，请再来一次」并重刷题目。**弹窗消失不是立刻当成成功**：只要没人
    显示失败、且隔一小会儿还不见它回来（或 URL 已经跳走），才按通过算。
    """
    gone_at = None
    end = min(deadline, time.monotonic() + RESULT_WAIT_SEC)
    while time.monotonic() < end:
        time.sleep(0.2)
        out = _outcome_text(_page_text(page))
        if out:
            return out
        _, st = _find(page)
        if st is None:
            if gone_at is None:
                gone_at = time.monotonic()
            if page.url != url_before or time.monotonic() - gone_at > 1.2:
                return "solved"
        else:
            gone_at = None
    return "pending"


def _refresh(page, frame, old_src, deadline):
    """失败后等题目刷新（或点一下「刷新」）；返回 (frame, state) 或 (None, None)。"""
    wanted = old_src
    end = min(deadline, time.monotonic() + REFRESH_WAIT_SEC)
    clicked = False
    while time.monotonic() < end:
        time.sleep(0.25)
        fr, st = _find(page)
        if st is not None and st["main"]["src"] != wanted:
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
    """看到京东「拖动箭头填充拼图」就试拖；没有就 ``not_found``。

    :param wait_s: 最多等多久让它出现（登录提交后它是异步弹的）
    :param max_attempts: 同一页面最多拖几次（失败后等它换题再拖，最多 2 次）
    :param deadline: ``time.monotonic()`` 的绝对上限（吃本步里的剩余预算）
    :param rng: 单测注入随机数；默认模块里的 ``random``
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
            bg = _src_bytes(page, st["main"]["src"])
            piece = _src_bytes(page, st["slot"]["src"])
            found = locate_offset(piece, bg, st["slot"]["nw"], st["slot"]["nh"])
        except Exception as e:  # noqa: BLE001
            return {"status": "failed", "attempts": attempts,
                    "detail": f"京东拼图取图/识别异常：{type(e).__name__}"}
        if found is None:
            return {"status": "failed", "attempts": attempts,
                    "detail": "京东拼图缺口识别不可信，未拖动"}
        x0, y0 = found
        if abs(y0) > 4:
            return {"status": "failed", "attempts": attempts,
                    "detail": "京东拼图缺口 y 对不上，未拖动"}
        try:
            distance = _css_delta(st, x0, y0)
        except Exception:  # noqa: BLE001
            return {"status": "failed", "attempts": attempts, "detail": "京东拼图位移换算失败"}
        max_i = float(st["main"]["box"]["w"]) - float(st["slot"]["box"]["w"])
        if distance <= 2 or distance > max_i + 2:
            return {"status": "failed", "attempts": attempts,
                    "detail": f"京东拼图位移越界（{distance:.1f}px）"}

        out = _drag(page, frame, st, distance, deadline, rng)
        if out == "solved":
            return {"status": "solved", "attempts": attempts, "detail": "京东拖动箭头填充拼图已通过"}
        if out == "pending":
            detail = "京东拼图松手后等不到判定"
            break
        if attempts >= max_attempts:
            break
        old_src = st["main"]["src"]
        fr, nst = _refresh(page, frame, old_src, deadline)
        if fr is None:
            detail = "京东拼图未通过，且没等到刷新"
            break
        frame, st = fr, nst
    return {"status": "failed", "attempts": attempts,
            "detail": detail or "京东拖动箭头填充拼图未通过"}
