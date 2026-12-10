#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CT8 (panel.ct8.pl) keepalive script - Playwright edition

Why Playwright this time:
- The login POST itself succeeds with plain HTTP (no captcha, no Cloudflare).
- But after login, the panel redirects to /next/, a small JS page that
  detects which brand domain (ct8.pl / serv00.com / hostuno.com / ...) you
  are on and then client-side-redirects to the real dashboard. The actual
  dashboard, which shows "Valid until <date> - in NN days", is only reached
  after that JS runs. Plain HTTP requests never execute JS, so they can
  reach /next/ but never the real dashboard content.
- A headless browser runs that JS and lands on the real dashboard, so it can
  read the expiry text directly from the rendered page.

Supports multiple accounts via the ACCOUNTS environment variable (JSON array).
Login result + the panel's displayed expiry date are both pushed to Telegram.

Environment variables:
  ACCOUNTS         Required. JSON array string, e.g.:
                    [{"username":"abc123","login_secret":"pass1","remark":"acct1"},
                     {"username":"def456","login_secret":"pass2","remark":"acct2"}]
                    (the key "password" also works as an alias, see load_accounts)
  TG_BOT_TOKEN     Optional. Telegram Bot Token; skip push if unset
  TG_CHAT_ID       Optional. Telegram Chat ID; skip push if unset
  BASE_URL         Optional. Defaults to https://panel.ct8.pl
  HEADLESS         Optional. Defaults to "true"
"""

import os
import sys
import json
import time
import re
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

BASE_URL = os.environ.get("BASE_URL", "https://panel.ct8.pl").rstrip("/")
LOGIN_URL = BASE_URL + "/login/?next=/"

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
HEADLESS = os.environ.get("HEADLESS", "true").lower() != "false"

BEIJING_TZ = timezone(timedelta(hours=8))

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def now_str():
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def load_accounts():
    raw = os.environ.get("ACCOUNTS", "").strip()
    if not raw:
        print("[error] ACCOUNTS environment variable is not set", file=sys.stderr)
        sys.exit(1)
    try:
        accounts = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"[error] ACCOUNTS is not valid JSON: {e}", file=sys.stderr)
        sys.exit(1)
    if not isinstance(accounts, list) or not accounts:
        print("[error] ACCOUNTS must be a non-empty array", file=sys.stderr)
        sys.exit(1)

    normalized = []
    for i, entry in enumerate(accounts):
        uname = entry.get("username")
        secret_value = entry.get("login_secret")
        if secret_value is None:
            secret_value = entry.get("password")
        if not uname or not secret_value:
            print(f"[error] entry {i+1} is missing username or login_secret/password", file=sys.stderr)
            sys.exit(1)
        normalized.append({
            "username": uname,
            "login_secret": secret_value,
            "remark": entry.get("remark", ""),
        })
    return normalized


def extract_valid_until(page_text):
    """
    Pull a snippet like "Valid until February 26, 2027 - in 89 days" out of
    the dashboard's visible text. Works on plain text (not HTML), so no tag
    stripping needed here -- Playwright's inner_text()/content() already give
    rendered text.
    """
    text = re.sub(r"\s+", " ", page_text)
    m = re.search(
        r"Valid until\s+([A-Za-z]+\s+\d{1,2},\s*\d{4})\s*(?:[\u00b7\-\u2013]\s*in\s+(\d+)\s+days?)?",
        text,
        re.IGNORECASE,
    )
    if m:
        valid_date = m.group(1).strip()
        days_left = m.group(2)
        if days_left:
            return f"{valid_date} ({days_left} days left)"
        return valid_date
    return None


def perform_login(playwright, account_username, credential_value, remark=""):
    """
    Logs into a single CT8 account with a real headless browser, following
    the post-login JS redirect to the actual dashboard.
    Returns (success: bool, message: str, valid_until: str or None).
    """
    label = remark or account_username
    browser = None
    try:
        browser = playwright.chromium.launch(headless=HEADLESS)
        context = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.set_default_timeout(45000)

        page.goto(LOGIN_URL, wait_until="domcontentloaded")

        page.fill("input[name='username']", account_username)
        page.fill("input[name='password']", credential_value)

        # Submit by pressing Enter inside the password field rather than
        # clicking a submit button. The login page turned out to contain two
        # submit-like elements (one hidden/not interactable), which made a
        # button click resolve to the wrong one and time out. Enter on the
        # field submits the surrounding <form> regardless of how many
        # buttons exist or whether they are visible.
        with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
            page.press("input[name='password']", "Enter")

        # The panel redirects through /next/ (a brand-detection JS page) before
        # landing on the real dashboard. Give it time to finish that redirect
        # and settle on the final page.
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except PlaywrightTimeoutError:
            pass
        time.sleep(2)

        current_url = page.url
        body_text = page.inner_text("body")

        has_login_form = page.locator("input[name='password']").count() > 0
        looks_logged_in = ("/login" not in current_url) and not has_login_form

        if not looks_logged_in:
            context.close()
            browser.close()
            return False, f"{label}: login failed or landed on an unexpected page (url: {current_url})", None

        valid_until = extract_valid_until(body_text)

        context.close()
        browser.close()
        return True, f"{label}: login succeeded", valid_until

    except Exception as e:
        if browser:
            try:
                browser.close()
            except Exception:
                pass
        return False, f"{label}: login exception - {e}", None


def send_telegram(text):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("[info] TG_BOT_TOKEN / TG_CHAT_ID not configured, skipping Telegram push")
        return

    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": TG_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
        print("[info] Telegram push sent")
    except Exception as e:
        print(f"[warn] Telegram push failed: {e}", file=sys.stderr)


def main():
    accounts = load_accounts()
    results = []  # (ok, msg, valid_until)

    with sync_playwright() as p:
        for acc in accounts:
            this_username = acc["username"]
            this_credential = acc["login_secret"]
            this_remark = acc["remark"]
            ok, msg, valid_until = perform_login(p, this_username, this_credential, this_remark)
            results.append((ok, msg, valid_until))
            print(msg + (f" | expiry: {valid_until}" if valid_until else " | expiry: not captured"))
            time.sleep(3)

    success_count = sum(1 for ok, _, _ in results if ok)
    total = len(results)

    lines = [
        "<b>CT8 keepalive run finished</b>",
        f"Time: {now_str()} (UTC+8)",
        f"Result: {success_count}/{total} accounts succeeded",
        "",
    ]
    for ok, msg, valid_until in results:
        icon = "\u2705" if ok else "\u274c"
        line = f"{icon} {msg}"
        if ok:
            if valid_until:
                line += f"\n  Expiry: {valid_until}"
            else:
                line += "\n  Expiry: not captured (dashboard layout may have changed; login itself still succeeded)"
        lines.append(line)

    lines.append("")
    lines.append("Tip: compare this expiry date with the previous push. If it moved forward, this run truly renewed the account.")

    report = "\n".join(lines)
    print("\n" + "=" * 40)
    print(report)
    send_telegram(report)

    if success_count < total:
        sys.exit(1)


if __name__ == "__main__":
    main()
