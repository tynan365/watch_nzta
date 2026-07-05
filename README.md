# NZTA Practical Test Slot Watcher

本项目用于监控 NZTA practical driving test 是否放出新的考试时间，并通过 Telegram 发送提醒。程序连接 Roxy 浏览器里的 `vtnz` 窗口，在真实浏览器会话中访问 NZTA 页面和接口，避免直接重放过期的 cookie 或 reCAPTCHA token。

当前默认监控范围：

- 页面：`https://transact.nzta.govt.nz/dlv2/practical-test`
- 车型接口：`Class1F`
- 日期：`01/07/2026` 到 `31/07/2026`
- 刷新间隔：`1800` 秒，另加 `0-600` 秒随机 jitter
- 只提醒，不自动预约

## 项目结构

```text
.
├── watch_nzta.py          # 主程序
├── pyproject.toml         # uv/Python 项目配置
├── uv.lock                # 依赖锁定文件
├── .env.example           # 环境变量模板
├── tests/                 # 单元测试
└── README.md
```

`cURL.txt` 是本地抓包输入文件，可能包含个人信息、cookie 和临时 token，已加入 `.gitignore`，不要提交。

## 环境准备

需要本机已安装 `uv`，Python 版本为 `3.13+`。

```bash
cd /home/luogy/vtnz
uv sync
cp .env.example .env
```

编辑 `.env`，至少填写：

```bash
ROXY_TOKEN=你的Roxy API key
TELEGRAM_BOT_TOKEN=你的Telegram Bot Token
TELEGRAM_CHAT_ID=你的Telegram Chat ID
```

可选：如果希望脚本在 NZTA 返回 `HTTP 401` 时自动重新认证，也可以在 `.env` 写入驾照信息：

```bash
NZTA_DRIVER_LICENCE_NUMBER=AB123456
NZTA_DRIVER_LICENCE_VERSION=123
NZTA_LAST_NAME=你的姓
NZTA_DATE_OF_BIRTH=31/03/1995
NZTA_EXTRACT_IS_OPTED_OUT=false
```

`NZTA_DATE_OF_BIRTH` 支持 `dd/mm/yyyy` 或 `dd-mm-yyyy`。这些是个人敏感信息，只放在本地 `.env`，不要写入 README、代码或提交到 git。

如果脚本和 Roxy 不在同一台机器上，Roxy 返回的 CDP 地址可能是 `127.0.0.1`。程序默认会把它改写成 `ROXY_BASE_URL` 的主机名；如果仍然连接失败，可以设置：

```bash
CDP_HOST_OVERRIDE=可访问Roxy浏览器调试端口的主机名或IP
```

## 使用方式

测试 Telegram 通知：

```bash
uv run python watch_nzta.py --test-telegram
```

运行一次监控并输出调试信息：

```bash
uv run python watch_nzta.py --once --debug
```

只调试 2026 年 8 月可用日期和场次时间，不发 Telegram：

```bash
uv run python watch_nzta.py -debug_aug
```

持续运行：

```bash
uv run python watch_nzta.py
```

后台运行并查看日志：

```bash
nohup uv run python watch_nzta.py >> watcher.log 2>&1 &
tail -f watcher.log
```

长期运行模式每轮都会打印带时间戳的日志，包括查询开始、查询结束、slot 数量、新 slot 数量、日期摘要、异常和下次等待时间。脚本内所有主日志都会立即 flush，适合 `nohup` 重定向。

正常用户登录后过一会刷新页面，本质是复用当前浏览器 session/cookie 重新请求页面和接口，不是每次重新输入证件登录。脚本也按这个模型运行：每轮优先只查 `Slots/Availability`，只有 availability 返回可用日期时才查具体 `Slots` 明细；只有 `HTTP 401` 或明确的会话超时时才尝试登录恢复。

如果页面出现 `We're sorry, something went wrong. Please try again later.` 或 `Web page timeout`，通常是 NZTA 端临时风控、会话异常或服务错误。默认保持 30-40 分钟左右的查询间隔，不建议改回 5 分钟。
脚本会检测这个页面告警，并在日志中输出 `NZTA page warning visible ...`。遇到 `Web page timeout` 这类会话超时时，脚本会自动点击/重新进入 NZTA 页面并尝试用 `.env` 里的驾照信息登录一次；如果恢复失败，才发送“需要手动处理”的 Telegram 通知。遇到 `try again later` 或 `HTTP 429` 时，脚本会记录日志并进入较长冷却，不自动登录。

脚本使用 `watcher.lock` 防止同一目录启动多个长期 watcher。`--once`、`-debug_aug`、`--test-telegram` 这些一次性命令不受锁影响，仍可用于排查。

如果 NZTA 要求登录、验证或重新通过 reCAPTCHA，程序会发一条“需要手动处理”的 Telegram 通知。此时打开 Roxy 的 `vtnz` 窗口，手动完成页面要求，然后保持程序运行即可。

## 排障

如果看到类似下面的错误：

```text
BrowserType.connect_over_cdp: WebSocket error: connect ETIMEDOUT 10.244.226.217:xxxxx
```

原因通常是 Roxy API 的 `50000` 端口可访问，但 Chrome DevTools/CDP 随机端口只监听在 Roxy 机器的 `127.0.0.1`。脚本现在会用 `--remote-debugging-address=0.0.0.0` 打开 `vtnz`，并在发现旧窗口的 CDP 端口不可达时自动关闭重开一次。

注意：这样会让 CDP 端口在当前网络上可访问。只建议在可信的内网或 ZeroTier 网络里使用，并确保防火墙不要把随机 CDP 端口暴露到公网。

如果仍然失败：

```bash
curl http://10.244.226.217:50000/health
curl http://10.244.226.217:<CDP端口>/json/version
```

第一个成功、第二个失败时，说明问题在 Roxy 主机防火墙或 CDP 端口监听范围。把脚本放到 Roxy 所在机器运行，或者在 `.env` 里设置正确的 `CDP_HOST_OVERRIDE`。

## 去重和状态

程序会把已通知过的 slot 记录在 `state.json`，避免重复推送。同一个时间只会提醒一次。

重置通知状态：

```bash
uv run python watch_nzta.py --reset-state
```

## 测试

```bash
uv run pytest -q
```

当前测试覆盖：

- 从 `cURL.txt` 提取非 PII 配置
- CDP 地址改写
- availability 和 slot detail 使用不同 reCAPTCHA action
- transient warning/backoff 分类
- 日期和 slot 解析
- 去重 key
- Telegram 消息格式

## 安全说明

- 不自动提交预约
- 不自动支付
- 不使用 CAPTCHA 破解服务
- 不从 `cURL.txt` 读取驾照号、姓名、生日、cookie
- 不把 `.env`、`cURL.txt`、`state.json` 提交到 git
