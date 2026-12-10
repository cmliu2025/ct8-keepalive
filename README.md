# CT8 保活脚本（GitHub Actions 版）

通过 GitHub Actions 定时登录 [panel.ct8.pl](https://panel.ct8.pl) 面板，防止账号因长期不活跃被回收。支持**多账号**、**Telegram 推送**登录结果（包含面板显示的到期日期），并会**自动保活仓库本身**（防止 GitHub 因仓库不活跃停用定时任务）。

## 原理

登录本身是标准 Django 表单提交（没有验证码、没有 Cloudflare 挑战），但登录成功后面板会跳转到 `/next/` 这个中间页，由 JavaScript 判断当前域名对应哪个品牌（`ct8.pl`/`serv00.com`/`hostuno.com` 等共用同一套面板系统），再跳转到真正的仪表盘。到期日期（"Valid until ... in NN days"）只出现在这个最终仪表盘页面上。

**这意味着纯 HTTP 请求做不到完整验证**：它能完成登录本身（服务器会返回 `/logout/` 链接和 `sessionid` 会话 cookie，证明登录已经生效），但抓不到需要 JS 跳转才能到达的到期日期文字。因此这版改用 [Playwright](https://playwright.dev/python/) 启动无头 Chromium，走完整的登录 + 跳转流程，在真正的仪表盘页面上读取到期日期，直接作为"这次保活是否真正生效"的证据。

代价：比纯 HTTP 方案慢（需要下载/安装浏览器），但换来的是一个可靠、可验证的到期日期。

## 目录结构

```
ct8-keepalive/
├── .github/workflows/ct8-keepalive.yml   # GitHub Actions 定时任务
├── keepalive.py                          # 主脚本（Playwright 版）
└── requirements.txt
```

## 使用步骤

### 1. 新建一个 GitHub 仓库（建议设为 Private）

把三个文件按原目录结构上传上去。

### 2. 配置 Secrets

进入仓库 **Settings → Secrets and variables → Actions → New repository secret**，添加：

| Secret 名 | 说明 | 示例 |
|---|---|---|
| `ACCOUNTS` | **必填**。JSON 数组，一个账号一个对象 | 见下方示例 |
| `TG_BOT_TOKEN` | 选填。Telegram Bot Token（找 [@BotFather](https://t.me/BotFather) 创建） | `123456:ABC-DEF...` |
| `TG_CHAT_ID` | 选填。接收消息的 Chat ID（找 [@userinfobot](https://t.me/userinfobot) 获取自己的） | `123456789` |

`ACCOUNTS` 示例（多账号用数组追加即可，`remark` 可省略；字段名 `password` 和 `login_secret` 都支持）：

```json
[
  {"username": "你的CT8面板用户名1", "password": "密码1", "remark": "主账号"},
  {"username": "你的CT8面板用户名2", "password": "密码2", "remark": "小号"}
]
```

> 注意两点：
> 1. 填的是**面板登录密码**，不是 SSH 密码，两者不一样。
> 2. 把整段 JSON（包括中括号）原样粘贴进 Secret 的值里，不要额外加引号；如果密码本身含英文双引号 `"` 或反斜杠 `\`，要写成 `\"` 和 `\\` 转义。

### 3. 触发方式

- **自动**：默认每周一北京时间 11:00 跑一次（workflow 里的 cron 是 UTC 时间 `0 3 * * 1`）。
- **手动测试**：进入仓库 **Actions** 标签 → 选择 `CT8 Keepalive` → **Run workflow**。

## 如何验证保活真的生效（重要）

**不要靠登录时间或面板右上角的会话计时器判断**——那两个值只要你打开面板（包括手动登录查看）就会重置，无法区分"是脚本生效了"还是"只是刚好有人看了一眼"。

**真正可信的信号是面板首页显示的 "Valid until ... · in NN days"（到期日期）**。这个值只会在真实续期动作发生后才会往后推。脚本每次运行都会把当前抓到的到期日期写进 Telegram 推送里，流程里全程只有脚本在和面板交互，不需要你手动登录去对照（你一旦手动登录,反而会把这个基准弄乱）。

验证方法：
1. 记录当前推送里的到期日期作为基准
2. 等下一次运行（定时触发或手动 Run workflow）
3. 对比新一条推送的到期日期——**往后推了，说明这次保活真实生效；完全没变，需要进一步排查**（比如面板本身的续期规则可能不是"每次登录都续"，这种情况需要再观察几次确认规律）

## Telegram 推送效果

```
CT8 keepalive run finished
Time: 2026-11-29 11:05:00 (UTC+8)
Result: 2/2 accounts succeeded

✅ 主账号: login succeeded
  Expiry: February 26, 2027 (89 days left)
✅ 小号: login succeeded
  Expiry: March 3, 2027 (93 days left)

Tip: compare this expiry date with the previous push. If it moved forward, this run truly renewed the account.
```

任意账号登录失败时，脚本会以非零状态退出，Actions 页面会显示红色失败标记。

## 仓库自动保活（解决 GitHub 停用定时任务的问题）

GitHub 规则：仓库 **60 天内没有任何提交**，其 scheduled workflow 会被自动停用。workflow 里的 `Keep repo alive (auto commit)` 步骤每次运行都会更新并提交 `.keepalive/last_run.txt`，让仓库保持活跃，不需要额外配置（默认 `GITHUB_TOKEN` 已经有写权限）。这一步设置了 `continue-on-error: true`，即使提交失败也不会把一次成功的登录标记为失败。

> 如果仓库是 **Fork** 出来的，默认 Token 权限可能受限，建议新建独立仓库，或在 **Settings → Actions → General → Workflow permissions** 里勾选 "Read and write permissions"。

## 常见问题

- **登录失败**：检查 `ACCOUNTS` 里的用户名密码是否正确（面板密码，非 SSH 密码）。
- **到期日期抓不到，但登录成功**：说明仪表盘页面结构可能又变了，这种情况登录本身依然是成功的，不影响保活效果，只是这次推送里看不到到期日期。
- **GitHub Actions 定时任务被关闭**：已经通过仓库自动保活机制解决，正常无需手动干预。
