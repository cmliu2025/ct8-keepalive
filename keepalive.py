#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CT8 (panel.ct8.pl) 保活脚本
- panel.ct8.pl 是标准 Django 应用（nginx + Phusion Passenger），登录表单没有验证码、
  没有 Cloudflare 挑战，纯 HTTP POST 即可完成登录，不需要浏览器模拟。
- 支持多账号（通过环境变量 ACCOUNTS 传入 JSON 数组）
- 登录结果 + 面板显示的到期日期，一起通过 Telegram Bot 推送
- 仅依赖 Python 标准库，不需要 pip install 任何东西

环境变量：
  ACCOUNTS         必填。JSON 数组字符串，例如：
                    [{"username":"abc123","password":"pass1","remark":"账号1"},
                     {"username":"def456","password":"pass2","remark":"账号2"}]
  TG_BOT_TOKEN     可选。Telegram Bot Token，不填则不推送
  TG_CHAT_ID       可选。Telegram Chat ID，不填则不推送
  BASE_URL         可选。默认 https://panel.ct8.pl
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
        print("[错误] 未设置 ACCOUNTS 环境变量", file=sys.stderr)
        sys.exit(1)
    try:
        accounts = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"[错误] ACCOUNTS 不是合法 JSON: {e}", file=sys.stderr)
        sys.exit(1)
    if not isinstance(accounts, list) or not accounts:
        print("[错误] ACCOUNTS 必须是非空数组", file=sys.stderr)
        sys.exit(1)
    for i, acc in enumerate(accounts):
        if "username" not in acc or "password" not in acc:
            print(f"[错误] 第 {i+1} 个账号缺少 username/password", file=sys.stderr)
            sys.exit(1)
    return accounts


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
    从仪表盘页面 HTML 中提取形如：
      "Valid until February 26, 2027 · in 89 days"
    这一段提示文字。不依赖具体的 CSS class/标签结构（容错性更高），
    而是在去除 HTML 标签后的纯文本里，用通用正则搜索 "Valid until ... days" 这段话。
    找不到就返回 None（不代表失败，只代表没抓到这段提示，不影响登录本身是否成功的判断）。
    """
    # 去掉标签，得到纯文本，避免中间夹杂 <span> 等标签打断正则匹配
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)

    m = re.search(
        r"Valid until\s+([A-Za-z]+\s+\d{1,2},\s*\d{4})\s*(?:[·\-–]\s*in\s+(\d+)\s+days?)?",
        text,
        re.IGNORECASE,
    )
    if m:
        valid_date = m.group(1).strip()
        days_left = m.group(2)
        if days_left:
            return f"{valid_date}（还剩 {days_left} 天）"
        return valid_date
    return None


def login_one(account_username, account_secret, remark=""):
    """
    登录单个 CT8 账号，返回 (success: bool, message: str, valid_until: str|None)
    account_secret 是该账号的登录口令（由调用方从 ACCOUNTS 配置中取出）
    """
    label = remark or account_username
    opener, cj = build_opener()

    try:
        # 1. GET 登录页，取 csrf token 和 csrftoken cookie
        get_url = BASE_URL + LOGIN_PATH + "?next=/"
        req = urllib.request.Request(
            get_url,
            headers={"User-Agent": USER_AGENT, "Referer": BASE_URL},
        )
        with opener.open(req, timeout=30) as resp:
            html = resp.read().decode("utf-8", errors="ignore")

        csrf_token = extract_csrf_token(html)
        if not csrf_token:
            # 兜底：从 cookie 里取
            for c in cj:
                if c.name.lower() == "csrftoken":
                    csrf_token = c.value
                    break
        if not csrf_token:
            return False, f"{label}: 未能获取 csrf token，页面结构可能已变化", None

        # 2. POST 登录表单
        form_fields = {
            "csrfmiddlewaretoken": csrf_token,
            "username": account_username,
            "password": account_secret,
            "next": "/",
        }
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
            fail_markers = ["incorrect", "invalid", "错误", "密码不正确", "please enter a correct"]
            if any(m.lower() in final_html.lower() for m in fail_markers):
                return False, f"{label}: 登录失败（用户名或密码可能有误）", None
            return False, f"{label}: 登录状态未知，请人工确认（最终URL: {final_url}）", None

        # 3. 登录成功后，尝试从跳转到的页面（通常已经是仪表盘）里抓取到期日期。
        #    如果 POST 后返回的页面本身就是仪表盘，直接用 final_html；
        #    否则再单独请求一次首页。
        valid_until = extract_valid_until(final_html)
        if valid_until is None:
            try:
                dash_req = urllib.request.Request(
                    BASE_URL + DASHBOARD_PATH,
                    headers={"User-Agent": USER_AGENT, "Referer": get_url},
                )
                with opener.open(dash_req, timeout=30) as resp:
                    dash_html = resp.read().decode("utf-8", errors="ignore")
                valid_until = extract_valid_until(dash_html)
            except Exception:
                valid_until = None

        return True, f"{label}: 登录成功", valid_until

    except urllib.error.HTTPError as e:
        return False, f"{label}: HTTP 错误 {e.code} - {e.reason}", None
    except urllib.error.URLError as e:
        return False, f"{label}: 网络错误 - {e.reason}", None
    except Exception as e:
        return False, f"{label}: 登录异常 - {e}", None


def send_telegram(text):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("[提示] 未配置 TG_BOT_TOKEN / TG_CHAT_ID，跳过 Telegram 推送")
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
        print("[提示] Telegram 推送成功")
    except Exception as e:
        print(f"[警告] Telegram 推送失败: {e}", file=sys.stderr)


def main():
    accounts = load_accounts()
    results = []  # (ok, msg, valid_until)

    for acc in accounts:
        acc_username = acc["username"]
        acc_secret=[REDACTED_PASSWORD]
        remark = acc.get("remark", "")
        ok, msg, valid_until = login_one(acc_username, acc_secret, remark)
        results.append((ok, msg, valid_until))
        print(msg + (f" | 到期信息: {valid_until}" if valid_until else " | 到期信息: 未抓取到"))
        time.sleep(2)  # 避免请求过于密集

    success_count = sum(1 for ok, _, _ in results if ok)
    total = len(results)

    lines = [
        "<b>CT8 保活任务完成</b>",
        f"时间：{now_str()} (UTC+8)",
        f"结果：{success_count}/{total} 个账号成功",
        "",
    ]
    for ok, msg, valid_until in results:
        icon = "✅" if ok else "❌"
        line = f"{icon} {msg}"
        if ok:
            if valid_until:
                line += f"\n　　到期：{valid_until}"
            else:
                line += "\n　　到期：未抓取到（面板页面结构可能有变化，不影响登录本身）"
        lines.append(line)

    lines.append("")
    lines.append("提示：请对比本次与上一次推送中的到期日期，若日期有推后，说明本次保活确实生效。")

    report = "\n".join(lines)
    print("\n" + "=" * 40)
    print(report)
    send_telegram(report)

    if success_count < total:
        sys.exit(1)


if __name__ == "__main__":
    main()
