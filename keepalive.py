#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CT8 (panel.ct8.pl) keepalive script

- panel.ct8.pl is a stock Django app (nginx + Phusion Passenger). Its login
  form has no captcha and no Cloudflare challenge, so a plain HTTP POST is
  enough -- no browser simulation needed.
- Supports multiple accounts via the ACCOUNTS environment variable (JSON array).
- Sends the login result plus the panel's displayed expiry date via Telegram.
- Standard library only, no pip install required.

Environment variables:
  ACCOUNTS         Required. JSON array string, e.g.:
                    [{"username":"abc123","login_secret":"pass1","remark":"acct1"},
                     {"username":"def456","login_secret":"pass2","remark":"acct2"}]
                    (the key "password" also works for convenience, see load_accounts)
  TG_BOT_TOKEN     Optional. Telegram Bot Token; skip push if unset
  TG_CHAT_ID       Optional. Telegram Chat ID; skip push if unset
  BASE_URL         Optional. Defaults to https://panel.ct8.pl
"""

import os
import sys
import json
import time
import re
import urllib.request
import urllib.parse
import urllib.error
import http.cookiejar
from datetime import datetime, timezone, timedelta

BASE_URL = os.environ.get("BASE_URL", "https://panel.ct8.pl").rstrip("/")
LOGIN_PATH = "/login/"
DASHBOARD_PATH = "/"

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()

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
        # accept either "login_secret" or the common alias "password"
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


def build_opener():
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    return opener, cj


def extract_csrf_token(html):
    m = re.search(r"name=['\"]csrfmiddlewaretoken['\"]\s+value=['\"]([^'\"]+)['\"]", html)
    if m:
        return m.group(1)
    return None


def extract_valid_until(html):
    """
    Pull a snippet like "Valid until February 26, 2027 - in 89 days" out of the
    dashboard HTML. Strips tags first and searches the plain text, so it does
    not depend on exact CSS classes. Returns None if nothing matches (which
    does not mean the login failed -- just that this hint was not found).
    """
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)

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


def log_page_diagnostics(label, final_url, final_html):
    """
    Print signals about the page we actually received, purely to the Actions
    log (never sent to Telegram). This lets us see WHY "Valid until" failed
    to match -- e.g. the dashboard might be rendered client-side by JS, in
    which case a plain HTTP GET would never see that text -- instead of
    guessing blindly at another regex.
    """
    looks_like_spa = ("<script" in final_html.lower()) and (
        'id="root"' in final_html or 'id="app"' in final_html
    )
    print(f"[diag] {label}: final_url={final_url}")
    print(f"[diag] {label}: response length={len(final_html)} chars")
    print(f"[diag] {label}: contains 'Valid'={'Valid' in final_html}, "
          f"contains 'Dashboard'={'Dashboard' in final_html}, "
          f"looks_like_js_rendered_app={looks_like_spa}")
    snippet = final_html[:600].replace("\n", " ").replace("\r", " ")
    print(f"[diag] {label}: first 600 chars of response -> {snippet}")


def perform_login(account_username, credential_value, remark=""):
    """
    Logs into a single CT8 account.
    Returns (success: bool, message: str, valid_until: str or None).
    `credential_value` is this account's login secret, taken from the
    ACCOUNTS configuration by the caller.
    """
    label = remark or account_username
    opener, cj = build_opener()

    try:
        get_url = BASE_URL + LOGIN_PATH + "?next=/"
        req = urllib.request.Request(
            get_url,
            headers={"User-Agent": USER_AGENT, "Referer": BASE_URL},
        )
        with opener.open(req, timeout=30) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        csrf_token = extract_csrf_token(html)
        if not csrf_token:
            for c in cj:
                if c.name.lower() == "csrftoken":
                    csrf_token = c.value
                    break
        if not csrf_token:
            return False, f"{label}: could not read csrf token, page layout may have changed", None

        form_fields = {}
        form_fields["csrfmiddlewaretoken"] = csrf_token
        form_fields["username"] = account_username
        form_fields["next"] = "/"
        form_fields.update({"password": credential_value})
        post_data = urllib.parse.urlencode(form_fields).encode()

        post_req = urllib.request.Request(
            get_url,
            data=post_data,
            headers={
                "User-Agent": USER_AGENT,
                "Referer": get_url,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        with opener.open(post_req, timeout=30) as resp:
            final_html = resp.read().decode("utf-8", errors="ignore")
            final_url = resp.geturl()

        has_login_form = "data-login-form" in final_html
        has_logout_link = "/logout/" in final_html
        has_session_cookie = any(c.name.lower() == "sessionid" for c in cj)

        login_ok = (has_logout_link and not has_login_form) or (has_session_cookie and not has_login_form)

        if not login_ok:
            fail_markers = ["incorrect", "invalid", "please enter a correct"]
            if any(m.lower() in final_html.lower() for m in fail_markers):
                return False, f"{label}: login failed (username or password may be wrong)", None
            return False, f"{label}: login state unclear, please check manually (final URL: {final_url})", None

        # Login confirmed via server-side signals (logout link / sessionid cookie).
        # Now try to read the expiry hint. If the first attempt (the POST
        # response itself) doesn't contain it, fetch the dashboard explicitly.
        valid_until = extract_valid_until(final_html)
        dashboard_html = final_html
        if valid_until is None:
            try:
                dash_req = urllib.request.Request(
                    BASE_URL + DASHBOARD_PATH,
                    headers={"User-Agent": USER_AGENT, "Referer": get_url},
                )
                with opener.open(dash_req, timeout=30) as resp:
                    dashboard_html = resp.read().decode("utf-8", errors="ignore")
                valid_until = extract_valid_until(dashboard_html)
            except Exception:
                pass

        if valid_until is None:
            # Diagnostics only run when we failed to capture the expiry text,
            # and only go to the Actions log -- never to Telegram.
            log_page_diagnostics(label, final_url, dashboard_html)

        return True, f"{label}: login succeeded", valid_until

    except urllib.error.HTTPError as e:
        return False, f"{label}: HTTP error {e.code} - {e.reason}", None
    except urllib.error.URLError as e:
        return False, f"{label}: network error - {e.reason}", None
    except Exception as e:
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

    for acc in accounts:
        this_username = acc["username"]
        this_credential = acc["login_secret"]
        this_remark = acc["remark"]
        ok, msg, valid_until = perform_login(this_username, this_credential, this_remark)
        results.append((ok, msg, valid_until))
        print(msg + (f" | expiry: {valid_until}" if valid_until else " | expiry: not captured"))
        time.sleep(2)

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
                line += "\n  Expiry: not captured (see Actions log for diagnostics; login itself still succeeded)"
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
