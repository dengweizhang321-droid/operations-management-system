#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run the latest Tmall slider_assist.py against the store's existing Chrome.

The Node workflow owns the browser and the vault login. This runner only
connects over the store's loopback CDP port, selects the page the workflow is
on, calls the unmodified slider_assist.try_solve and prints its short result.
It never reads credentials, cookies or page text into its output.
"""
import argparse
import json
import sys
from urllib.parse import urlsplit

HERE = __import__("os").path.dirname(__import__("os").path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)


def _parts(url):
    try:
        parsed = urlsplit(str(url or ""))
        return parsed.scheme, parsed.netloc, parsed.path
    except Exception:  # noqa: BLE001
        return None


def _candidates(pages, target_url):
    pages = list(pages)
    if not target_url:
        return pages
    exact = [page for page in pages if page.url == target_url]
    if exact:
        return exact
    target = _parts(target_url)
    same = [page for page in pages if _parts(page.url) == target]
    if same:
        return same
    try:
        host = urlsplit(str(target_url)).hostname
    except Exception:  # noqa: BLE001
        host = None
    if host:
        same_host = [page for page in pages if urlsplit(str(page.url)).hostname == host]
        if same_host:
            return same_host
    return pages


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--target-url", default="")
    parser.add_argument("--wait-s", type=float, default=0.0)
    parser.add_argument("--max-attempts", type=int, default=2)
    args = parser.parse_args()
    try:
        from patchright.sync_api import sync_playwright
        import slider_assist

        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(
                f"http://127.0.0.1:{args.port}", timeout=10_000
            )
            pages = []
            for context in browser.contexts:
                pages.extend(context.pages)
            candidates = _candidates(pages, args.target_url)
            result = {"status": "not_found", "attempts": 0, "detail": ""}
            for index, page in enumerate(candidates):
                found = slider_assist.try_solve(
                    page,
                    wait_s=args.wait_s if index == 0 else 0.0,
                    max_attempts=args.max_attempts,
                )
                if found.get("status") != "not_found":
                    result = found
                    break
            sys.stdout.write(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    except Exception as error:  # noqa: BLE001 - only the class name leaves the runner
        sys.stdout.write(json.dumps({"ok": False, "error": type(error).__name__}, ensure_ascii=False))


if __name__ == "__main__":
    main()
