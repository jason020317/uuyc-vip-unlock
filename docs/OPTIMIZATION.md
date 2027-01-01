# 优化方案（2026-01）

对照 README 的目标（自建 mock API + 信令中继，放开 144 帧 / 原画 / 真彩 / HDR / 自定义码率，手机远控 PC）
逐项审查了 `server/` 下全部脚本与 `docs/` 协议笔记，下面是发现的问题、优化方案与落地状态。

## 一、功能正确性（直接影响 VIP 解锁效果）

| # | 问题 | 位置 | 方案 |
|---|---|---|---|
| F1 | `signed_responses.json` 实际是「路径 → 对象」的字典，加载器却按「路径 → 列表」取 `v[0]`，`KeyError: 0` 被外层 `except` 吞掉 → `SIGNED` 恒为空。Windows 端（`X-Param-PLAT: 1`）的 `user/info`、`member/entitlements` 拿不到签名回放头 | `uuyc_server.py` 原 254-270 行 | 加载器同时接受 dict 与 list 两种形状，并校验 `ts/nonce/sign/body`；仍只对 PLAT=1 回放，手机端继续走改包后的跳过验签路径 |
| F2 | 会员上限是硬编码的 14 个 feature，`clipboard_file_transport`、`viewing_mode`、`screen_wall`、`second_screen`、`keymapping`、`device_gamepad`、`device_keyboard`、`device_mouse` 等仍保留免费限制；`periods[].end_time` 也不延长，带期限的权益到期即失效 | `build_preferences` / `set_limit` | 改为**数据驱动**：遍历所有 `features.*.periods[].limit`，凡含 `enable`/`quality`/`fps`/`max_bitrate`/`max_total_speed`/`allow_custom` 的键统一抬到上限；同时对非空的 `end_time` 延长到 `now + UUYC_EXPIRE_DAYS`；`data.expired_at` 同步更新。新增 feature 无需改代码 |
| F3 | `/api/v1/device/<id>/preferences` 一锅端返回会员 features，但 PC 端（PLAT=1）同一路径抓包返回的是 `device_preferences.tools.sequence`（远控面板的工具列表）。`override` 里通用规则先命中，PC 拿不到工具序列 | `override` 原 350-356 行 | 按平台分流：PLAT=1 时用 PC 抓包的 `device_preferences` 模板（`device_id` 重写为请求路径里的 id），并把解锁后的 `features/expired_at/...` 合并进同一 `data`（加法合并不删字段）；手机与其它请求仍返回解锁后的 features。可用 `UUYC_PC_DEVICE_PREFS=0` 退回旧行为 |
| F4 | 上限不可配置：想调更高码率/帧率只能改代码 | 全局 | 新增环境变量：`UUYC_MAX_BITRATE`、`UUYC_FPS_LIST`、`UUYC_QUALITY`、`UUYC_FILE_TRANSPORT_SPEED`、`UUYC_PORT_MAPPING_SPEED`、`UUYC_CLIPBOARD_SPEED`、`UUYC_EXPIRE_DAYS`；默认值与 README 表格一致 |
| F5 | `member/entitlements`：手机端抓包返回的是 `android_perf_config` 形状，PC 端是 `features` 形状。README 声称该接口也放开，但 PC 的签名回放体是原始受限内容，没有官方私钥无法改体重签 | `override` | 手机端保持原回放形状不动（避免破形状）；PC 端默认保留签名有效体（签名优先于内容）。提供 `UUYC_UNLOCK_SIGNED_ENTITLEMENTS=1` 开关：PC 也返回解锁后的 features 文档（此时**不带**签名头，仅在客户端不验签时有意义）。权威解锁口径以 preferences 为准 |

## 二、稳定性与性能

| # | 问题 | 方案 |
|---|---|---|
| P1 | 每条 API 请求、每条 WS 消息都同步 `open()/write()/close()` 写日志，无轮转、无并发保护；信令热路径被磁盘 I/O 拖慢，日志无限增长 | 新增 `AsyncEventLog`：有界队列 + 后台写线程 + 批量写入 + 按大小轮转（`UUYC_LOG_MAX_BYTES`，默认 8 MiB，保留 2 份）；只记录已知元数据，不回写凭据、正文或对端地址；队列满时丢弃并计数，绝不阻塞热路径；`UUYC_LOG=0` 可关 |
| P2 | HTTP/1.1 长连接 + 无超时：空闲连接一直占着线程；`ThreadingHTTPServer.daemon_threads` 默认 False | `ApiHandler.timeout = 90`（空闲/慢客户端回收），服务端 `daemon_threads = True` |
| P3 | HTTPS 的 TLS 握手在 `accept()` 主循环里同步做（`ctx.wrap_socket` + `do_handshake_on_connect=True`）：一个卡住的客户端就能让整个 API 停止接受新连接 | 自建 `TlsThreadingHTTPServer`：`process_request` 每连接起线程，线程内带 15 s 超时握手，再交给 handler；主循环只做 accept |
| P4 | WSS（8445）同样在 accept 循环里 `wrap_socket` 握手，慢客户端会阻塞全部 WSS 建连 | 握手移入每连接线程，带超时；失败记日志并关 socket |
| P5 | WebSocket 读帧：不处理分片（FIN=0 / opcode 0 续帧）与交错控制帧；`recv_exact` 用 `buf += chunk` O(n²)；逐字节 Python 循环解掩码；无帧长上限 | 新增 `WsReader`：分片重组、交错 ping/pong 控制帧直通、`recv_into` + `bytearray`、`int.from_bytes` 整体异或解掩码、帧/消息长度上限（`UUYC_MAX_WS_FRAME`，默认 8 MiB） |
| P6 | WS 没有读超时/keepalive：对端掉线（无 FIN）时 `recv` 永久阻塞，线程与连接泄漏；设置了 25 s ping 却从不检查对端是否还活着 | 连接设 `TCP_NODELAY`；握手后设置 `UUYC_WS_IDLE_TIMEOUT`（默认 75 s，> pingInterval 25 s + pingTimeout 20 s）；超时即判死连接并清理 |
| P7 | `CONNS` / `HOST_BUF` / `LAST_CTL` 多线程无锁读写（注册、nudge、广播、缓冲） | 统一 `_STATE`（RLock）保护，网络发送一律在锁外做 |
| P8 | HTTP handler 未校验 `Content-Length`（非法值/超大值抛异常或吃内存）；客户端提前断开时 `wfile.write` 抛 `BrokenPipeError` 刷屏 | 长度非法回 400、超过 8 MiB 回 413 并关连接；写响应包 `OSError` 静默回收 |
| P9 | 握手时与 HTTP 头同一 `recv` 到达的后续 WS 帧被丢弃（`data.split(...)[0]` 丢掉尾包） | 把 `\r\n\r\n` 之后的剩余字节交给 `WsReader` 预读缓冲 |
| P10 | `_mux_handle` 的 `/vless-ws` 与普通 HTTP 管道转发完不关 socket（泄漏），TCP 未设 `NODELAY` | 新增 `_bridge(a, b)`：双向半关闭（`SHUT_WR`），异常时强制关闭两端唤醒对端，结束后两端都 `close()`；设置 `TCP_NODELAY` |
| P11 | `/clash-home.yaml` 只读 `server/clash-home.yaml`，新克隆没有该文件时返回空 200；原实现把本机配置匿名公开 | 默认关闭匿名下载并统一返回 404；仅在设置 `UUYC_CONFIG_TOKEN` 且请求头校验通过时读取本机配置，禁止缓存；示例文件不再用于在线接口 |
| P12 | `main()` 缺证书直接 traceback；端口被占直接 traceback | 启动前检查证书并给出 `python make_cert.py` 提示；各监听端口绑定失败给出明确报错与退出码；启动时打印生效配置摘要 |

## 三、转发器（PC 侧）与脚本

| # | 问题 | 方案 |
|---|---|---|
| T1 | `pc_443_forward.py` 两个 pipe 线程各自不关闭 socket，连接结束后泄漏 fd；`pc_443_forward6.py` 任一方 EOF 就 `close()` 两端，会截断反方向尚未发完的数据 | 新增共享模块 `server/netutil.py`：`bridge()` 半关闭 + 异常联动清理 + `TCP_NODELAY` + `connect()/listen()` 封装；三个转发脚本统一改用它，重复代码去重 |
| T2 | `pc_relay.py` 端口硬编码、目标主机占位符不校验直接 `getaddrinfo` 报错 | 端口对可用 `UUYC_RELAY_PAIRS` 配置；占位符主机启动即报错退出 |
| T3 | 三个转发脚本 `bind` 失败直接 traceback；日志每行开关文件一次 | 绑定失败明确提示（443 需管理员）；转发器改用 `private_io.EventLog`，只记录事件类型，不写对端地址、目标主机或异常原文 |
| T4 | `make_cert.py` 用已弃用的 `datetime.utcnow()`；无法自定义输出目录/有效期/额外域名；重复运行覆盖全部证书 | `generate(out_dir, force, days, ca_days, extra_domains, key_size)` 函数化 + argparse；默认已存在则跳过，`--force` 才覆盖；私钥权限 0600；SAN 追加 `--domain` |
| T5 | `start_forwarders.bat` 里 Python 路径/域名写死在文件顶部的占位符；python 不存在时静默失败 | 支持 `UUYC_PYTHON`、`UUYC_SIGNAL_URL` 环境变量覆盖；启动前校验 python 存在，失败给出明确提示；其余流程（起 server → xray → 443 转发 → 重启 GameViewerService）不变 |

## 四、代码质量与可验证性

- 数据加载统一 `_read_json()`；HAR 只解析一次（原来最多读 4 遍）；`build_preferences` 找不到模板时不再静默吐空 `data`，会打印告警并可回退其它来源里的 features 型 preferences 模板。
- `uuyc_server.py` 保持单文件可直接运行，不引入第三方依赖（`make_cert.py` 仍只依赖 `cryptography`）。
- 新增 `server/tests/test_server.py`（标准库 `unittest`）：
  - 解锁逻辑：preferences 全 feature 抬升、`expired_at`、带期限 `end_time` 延长；entitlements 同函数；
  - 签名回放：dict / list 两种形状都能加载，PLAT=1 回放带 `x-param-sign` 头，PLAT=2 不回放；
  - WS 帧：掩码、分片、交错 ping、大二进制、超限拒绝；
  - 端到端（真实 socket）：HTTP API（preferences 平台分流、登录、configures）、WS 中继（room_info ack、control→be-controlled 带二进制、soac 双向转发、guard 不转发）、TLS 握手 + HTTPS 请求、mux 分流（WS / HTTP / clash-home.yaml）。
- 文档：README 结构树、环境变量表、修复说明同步；修正 REMOTE.md 的破损代码块与转义字符、README 中 `ailscale` 拼写。

## 五、验证方式

```bash
cd server
python -m unittest discover -s tests -v
```

（Windows 下若 `python` 不在 PATH，用 `py -3` 或完整解释器路径。）

### 验证结果（本次已执行）

- `python -m unittest discover -s tests`：29 项全部通过（含 `-W error::ResourceWarning`）。
- 真实 `main()` 启动（临时端口 18443-18451 + 临时自签证书）：HTTPS API 返回解锁 preferences（fps 含 144、HDR 开启），
  `room/create` 带回完整模板（signal / token / `ws_connect_timeout_ms`=16000），mux `/clash-home.yaml` 200、
  WS 8444 握手并下发 Engine.IO open 包；启动摘要打印生效配置；临时证书用后已删除。
- 证书链在 Python 3.14 严格校验（`VERIFY_X509_STRICT`）下通过（依赖新增的 SKI/AKI/KeyUsage）。
