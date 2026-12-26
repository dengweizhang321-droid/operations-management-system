#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local vision worker for the JD jcap captcha helpers.

Reads one JSON request from stdin and writes one JSON response to stdout.
Only image bytes are accepted; no browser objects, cookies, URLs or credentials
cross this process boundary. The original recognition functions from the
user-provided 2026-12-26 package are reused unchanged:

  * slide_match  -> jd_slider_assist.locate_offset (ddddocr)
  * icon_locate  -> jd_icon_assist.locate_click_point (U2NetP + OpenCV)

The Node workflow owns the browser, DOM inspection, mouse input and outcome
checks; this worker only answers where to drag/click.
"""
import base64
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _decode(value):
    if not isinstance(value, str) or not value:
        raise ValueError("missing_image")
    return base64.b64decode(value, validate=True)


def _handle(request):
    action = request.get("action")
    if action == "slide_match":
        import jd_slider_assist

        slot = _decode(request.get("slot_png_base64"))
        background = _decode(request.get("bg_png_base64"))
        slot_width = int(request.get("slot_width"))
        slot_height = int(request.get("slot_height"))
        found = jd_slider_assist.locate_offset(slot, background, slot_width, slot_height)
        if found is None:
            return None
        return {"x0": int(found[0]), "y0": int(found[1])}
    if action == "icon_locate":
        import jd_icon_assist

        main = _decode(request.get("main_png_base64"))
        tip = _decode(request.get("tip_png_base64"))
        return jd_icon_assist.locate_click_point(main, tip)
    raise ValueError("unknown_action")


def main():
    try:
        request = json.load(sys.stdin)
        if not isinstance(request, dict):
            raise ValueError("invalid_request")
        result = _handle(request)
        sys.stdout.write(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    except Exception as error:  # noqa: BLE001 - only the class name leaves the worker
        sys.stdout.write(json.dumps({"ok": False, "error": type(error).__name__}, ensure_ascii=False))


if __name__ == "__main__":
    main()
