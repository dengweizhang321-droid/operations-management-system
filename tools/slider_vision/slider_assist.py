# -*- coding: utf-8 -*-
"""天猫（阿里 NoCaptcha）「向右滑动验证」的自动处理。

**只做这一种**：`#nc_1_n1z` 把手 + `#nc_1_n1t` 轨道、拖到最右端的全文滑块。
它不是拼图缺口——没有背景图/缺口坐标可算，`ddddocr` 在这里没有用武之地。
天猫登录页（`loginmyseller.taobao.com` 的 `havanalogin` iframe）在账户密码提交后
可能弹这一条（`向右滑动验证`），也可能出现在别的 Tmall 页面上。

调用方式只有一个入口 :func:`try_solve`：同步 Playwright 的 ``Page``，
**必须在浏览器专属线程上调用**（`session.py` 的 PW 线程就是）。返回一个很短的
dict（不落页面文字、不带 URL / cookie）：

    {"status": "solved" | "failed" | "not_found", "attempts": int, "detail": str}

`status == "failed"` 表示**看到了滑块但没拖过**（或结果没等到），调用方要照旧
转人工（`needs_human`）；`not_found` 表示现在没有这一种滑块，调用方什么都不用做。

鼠标只走 Playwright `page.mouse`（下面其实是 CDP ``Input.dispatchMouseEvent``），
**不 dispatch 合成 JS 事件**：合成的 ``isTrusted === false``，而且 NoCaptcha 的
行为判定看的是可信输入事件。UA / 启动参数统一走 `pw_context`（默认已带 AutomationControlled），
本模块不在这里临时改指纹。
"""
import math
import random
import re
import time

HANDLE = "#nc_1_n1z"
TRACK = "#nc_1_n1t"
WRAPPER = "#nc_1_wrapper"

#: 一次拖动里按下的阶段目标时长（秒）与事件频率（次/秒）。
#: 公开实测的真人一次通过：258px / 0.764s / 34 次 move；取包住它的区间。
DRAG_SECONDS = (0.62, 1.05)
DRAG_RATE = (38.0, 58.0)
#: 松手后等 NoCaptcha 判定的上限（秒）。真页先显示「加载中...」，随后可能
#: 把 #nc_1_n1z 等节点整块换掉——**控件消失不是成功**，要靠文字/成功类认。
RESULT_WAIT_SEC = 10.0

_READ_JS = """() => {
  const h = document.querySelector('#nc_1_n1z');
  const t = document.querySelector('#nc_1_n1t');
  const w = document.querySelector('#nc_1_wrapper');
  if (!h || !t) return null;
  const hr = h.getBoundingClientRect();
  const tr = t.getBoundingClientRect();
  const wr = w ? w.getBoundingClientRect() : null;
  const cs = window.getComputedStyle(h);
  const visible = hr.width > 0 && hr.height > 0
    && cs.display !== 'none' && cs.visibility !== 'hidden';
  const bodyText = document.body && document.body.innerText
    ? document.body.innerText.slice(0, 300) : '';
  return {x: hr.x, y: hr.y, w: hr.width, h: hr.height, track_w: tr.width,
          wx: wr ? wr.x : 0, wy: wr ? wr.y : 0, ww: wr ? wr.width : 0,
          wh: wr ? wr.height : 0, visible: visible, text: bodyText,
          cls: String(h.className || '')};
}"""

_TMALL_SUCCESS_TEXT = ("验证通过", "验证成功", "验证完成")
_TMALL_FAIL_TEXT = ("验证失败", "点击框体重试", "点击重试", "click to retry", "something's wrong")
_ERROR_CODE_RE = re.compile(r"error\s*[:：]\s*([A-Za-z0-9_-]+)", re.IGNORECASE)


def _extract_error_code(text):
    """从「验证失败…(error:xxx)」里取失败码；没有就回空串。只取这个短标签，不回传整段文案。"""
    m = _ERROR_CODE_RE.search(str(text or ""))
    return m.group(1) if m else ""


def _read_widget(frame):
    """读一次当前 frame 里的 NoCaptcha 控件；不可见/没布局/不是这一种就回 None。

    ``getBoundingClientRect`` 在 iframe 里是 **frame 自己的视口坐标**，而
    ``page.mouse`` 吃的是主 frame 视口坐标——真天猫的滑块就在
    ``havanalogin`` / ``punish`` iframe 里，必须加上 iframe 的页面偏移。
    """
    try:
        st = frame.evaluate(_READ_JS)
    except Exception:  # noqa: BLE001 — frame 正在导航 / 被替换
        return None
    if not isinstance(st, dict) or not st.get("visible"):
        return None
    try:
        w, h, tw = float(st["w"]), float(st["h"]), float(st["track_w"])
        x, y = float(st["x"]), float(st["y"])
        wx, wy = float(st.get("wx") or 0), float(st.get("wy") or 0)
    except (KeyError, TypeError, ValueError):
        return None
    if w <= 0 or h <= 0 or tw - w <= 1:
        return None
    if frame.parent_frame is not None:
        try:
            fb = frame.frame_element().bounding_box()
        except Exception:  # noqa: BLE001
            return None
        if not fb:
            return None
        x += fb["x"]
        y += fb["y"]
        wx += fb["x"]
        wy += fb["y"]
    st.update(x=x, y=y, w=w, h=h, track_w=tw, wx=wx, wy=wy)
    return st


def _find(page):
    """在所有 frame 里找第一个可见的「向右滑动」控件。返回 (frame, state) 或 (None, None)。"""
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001
        return None, None
    for frame in frames:
        st = _read_widget(frame)
        if st is not None:
            return frame, st
    return None, None


def _outcome(st):
    """从控件文字/类名认 NoCaptcha 的结果：solved / failed / pending。"""
    text = (st.get("text") or "").casefold()
    cls = (st.get("cls") or "").casefold()
    return _outcome_text(text, cls)


def _outcome_text(text, cls=""):
    text = (text or "").casefold()
    cls = (cls or "").casefold()
    if any(t.casefold() in text for t in _TMALL_FAIL_TEXT):
        return "failed"
    # 真 nc.js 成功后把把手类名改成 ``nc_iconfont btn_ok``（没有 "success" 字样）。
    if (any(t.casefold() in text for t in _TMALL_SUCCESS_TEXT)
            or "success" in cls or "btn_ok" in cls):
        return "solved"
    return "pending"


def _frame_outcome_with_code(frame):
    """同 :func:`_frame_outcome`，另返回文案里的失败码（没有就 ``""``）。"""
    st = _read_widget(frame)
    if st is not None:
        out = _outcome(st)
        if out != "pending":
            return out, _extract_error_code(st.get("text"))
    try:
        text = frame.evaluate("() => document.body ? document.body.innerText.slice(0, 400) : ''")
    except Exception:  # noqa: BLE001
        text = ""
    return _outcome_text(str(text or "")), _extract_error_code(text)


def _frame_outcome(frame):
    """先看滑块控件，再看 frame 正文。

    真 NoCaptcha 失败时会把 `#nc_1_n1z` / 轨道整块从 DOM 换出去，只剩
    「验证失败，点击框体重试(error:...)」——这时只看控件会误判成“没了＝过了”。
    """
    return _frame_outcome_with_code(frame)[0]


def build_track(distance, rng=None):
    """纯函数：把 ``distance`` 像素的拖动拆成 [(dx, dy, delay_s), ...]。

    形状：smoothstep 缓动（慢起 → 中段快 → 收尾慢）+ y 轴小抖动 + 偶发
    20~70ms 微停顿；约四成概率在末尾多推一点（指针超过轨道终点时把手会被
    CSS 夹在末端，不会飞出去）。**不用来保证通过**——它只是把常见的真人
    鼠标形状参数化，能不能过由平台判。
    """
    rng = rng or random
    if distance <= 0:
        return []
    duration = rng.uniform(*DRAG_SECONDS)
    count = max(6, int(duration * rng.uniform(*DRAG_RATE)))
    overshoot = distance * rng.uniform(0.01, 0.12) if rng.random() < 0.4 else 0.0
    total = distance + overshoot
    phase = rng.uniform(0, math.tau)
    amp = rng.uniform(0.6, 3.0)
    track = []
    for i in range(1, count + 1):
        t = i / count
        ease = t * t * (3 - 2 * t)                      # smoothstep
        x = total * ease
        y = amp * math.sin(i / 5.0 + phase) + rng.uniform(-0.8, 0.8)
        delay = duration / count * rng.uniform(0.7, 1.3)
        if i < count and rng.random() < 0.04:
            delay += rng.uniform(0.02, 0.07)            # 偶发微停顿
        track.append((x, y, delay))
    track[-1] = (total, track[-1][1], track[-1][2])
    return track


def _approach(page, sx, sy, rng):
    """先随意晃到把手附近再落下指针（不在把手上直接凭空按下）。"""
    fx = sx - rng.uniform(60, 200)
    fy = sy + rng.uniform(-80, 80)
    page.mouse.move(fx, fy)
    time.sleep(rng.uniform(0.04, 0.12))
    steps = rng.randint(4, 8)
    for i in range(1, steps + 1):
        t = i / steps
        page.mouse.move(fx + (sx - fx) * t + rng.uniform(-3, 3),
                        fy + (sy - fy) * t + rng.uniform(-3, 3))
        time.sleep(rng.uniform(0.02, 0.07))
    page.mouse.move(sx, sy)
    time.sleep(rng.uniform(0.08, 0.28))


def _wait_after(page, frame, deadline, url_before=None):
    """松手后等判定。返回 ``(solved|failed|pending(超时), 失败码)``。

    真页松手先显示「加载中...」，然后要么成功文案 / btn_ok，要么把控件整块换掉
    并显示「验证失败，点击框体重试」。**不能把控件暂时不见当成功**。
    """
    end = min(deadline, time.monotonic() + RESULT_WAIT_SEC)
    while time.monotonic() < end:
        time.sleep(0.25)
        out, code = _frame_outcome_with_code(frame)
        if out != "pending":
            return out, code
        new_frame, new_st = _find(page)
        if new_frame is not None:
            frame = new_frame
            out = _outcome(new_st)
            if out != "pending":
                return out, _extract_error_code(new_st.get("text"))
            continue
        try:
            if frame.is_detached():
                return "solved", ""
        except Exception:  # noqa: BLE001
            pass
        if url_before is not None and page.url != url_before:
            return "solved", ""      # 过了验证后页面自己回跳
    return "pending", ""


def _attempt(page, frame, st, deadline, rng):
    """一次拖动；返回 ``(solved|failed|pending, 失败码)``。"""
    dist = st["track_w"] - st["w"]
    sx = st["x"] + st["w"] / 2.0
    sy = st["y"] + st["h"] / 2.0
    _approach(page, sx, sy, rng)
    track = build_track(dist, rng)
    if not track or time.monotonic() >= deadline:
        return "pending", ""
    page.mouse.down()
    down = True
    try:
        time.sleep(rng.uniform(0.04, 0.12))
        for dx, dy, delay in track:
            if time.monotonic() >= deadline:
                return "pending", ""
            page.mouse.move(sx + dx, sy + dy)
            if delay > 0:
                time.sleep(delay)
        time.sleep(rng.uniform(0.04, 0.16))
    finally:
        if down:
            page.mouse.up()
    return _wait_after(page, frame, deadline, getattr(page, "url", None))


def _retry(page, frame, prev_st, deadline):
    """失败文案说「点击框体重试」：点刚才那块位置让它恢复，重新找到把手。

    失败后 `#nc_1_n1z` 已被换掉，所以用**拖动前**的包装盒坐标点中间（真页
    点框体任意处即可重置）。返回 (frame, state)；回不来就 (None, None)。
    """
    if not prev_st or not prev_st.get("ww") or not prev_st.get("wh"):
        return None, None
    cx = prev_st["wx"] + prev_st["ww"] / 2.0
    cy = prev_st["wy"] + prev_st["wh"] / 2.0
    try:
        page.mouse.click(cx, cy)
    except Exception:  # noqa: BLE001
        return None, None
    end = min(deadline, time.monotonic() + 3.0)
    while time.monotonic() < end:
        time.sleep(0.2)
        fr, new_st = _find(page)
        if fr is None:
            continue
        if _frame_outcome(fr) != "failed":
            return fr, new_st
    return None, None


def try_solve(page, *, wait_s=0.0, max_attempts=2, deadline=None, rng=None):
    """看到天猫「向右滑动验证」就试拖；没有就 ``not_found``。

    :param wait_s: 最多等多久让它出现（``fill_credential`` 提交后是异步出现的）
    :param max_attempts: 同一页面最多拖几次（第一次失败要等它恢复才能再拖）
    :param deadline: ``time.monotonic()`` 的绝对上限（受步骤 timeout 约束）
    :param rng: 方便单测注入随机数的对象（默认模块 ``random``）
    """
    rng = rng or random
    started = time.monotonic()
    if deadline is None:
        deadline = started + wait_s + 4.0 + 5.0 * max(1, max_attempts)
    frame, st = _find(page)
    if frame is None and wait_s > 0:
        end = min(deadline, started + wait_s)
        while frame is None and time.monotonic() < end:
            time.sleep(0.25)
            frame, st = _find(page)
    if frame is None:
        return {"status": "not_found", "attempts": 0, "detail": ""}

    attempts = 0
    codes = []
    while attempts < max(1, max_attempts) and time.monotonic() < deadline:
        attempts += 1
        res, code = _attempt(page, frame, st, deadline, rng)
        if code:
            codes.append(code)
        if res == "solved":
            return {"status": "solved", "attempts": attempts, "detail": "天猫向右滑动验证已通过"}
        if res == "pending":
            break
        if attempts >= max_attempts:
            break
        nxt, nst = _retry(page, frame, st, deadline)
        if nxt is None:
            break
        frame, st = nxt, nst
    detail = "天猫向右滑动验证未通过"
    if codes:
        seen = list(dict.fromkeys(codes))
        detail += " (" + ", ".join("error:" + c for c in seen) + ")"
    return {"status": "failed", "attempts": attempts, "detail": detail}
