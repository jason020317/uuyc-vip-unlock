# 协议笔记（UU 远程 4.50.0 / GameViewer）

逆向对象：`GameViewerServer.exe` / `GameViewer.exe`（Windows，4.50.0）+ Android `libstreamer.so`（主控端）。
以下为自建服务端实现所需的最小集合。

## 一、HTTP API（mock 侧）

所有请求 HTTPS，域名 `api.nrd.nie.163.com`（备用 `api-dcdn` / `api-ipv4` / `api-event`）。
请求头带 `X-Param-PLAT`（1=Windows，2=Android）等 `X-Param-*`。

### 1. 登录

| 路径 | 说明 |
|---|---|
| `POST /api/v1/security/mobile/code` | 发验证码。mock 回 `{"code":0,"msg":"ok","data":{}}` 即可，客户端随后放行倒计时 |
| `POST /api/v1/login/by_mobile` | 短信登录。mock 回 `data:{user_id,nickname,token}`（token 为自签 JWT，客户端只存不解） |
| `POST /api/v1/guest/create` | 访客登录（PC 被控端无账号时走）。`data:{token,userId,guestToken,guestId,nickName,clientId,deviceId}` |
| `GET /api/v1/user/ticket/for/wvlogin` + `POST /api/v1/web/login/by_ticket` | PC UI 的 WebView 登录，`by_ticket` 需要 `Set-Cookie: nrd_access_token=...; Domain=.163.com` 与 `nrd_csrf_access_token=...`，并放行 CORS 预检（回显 `Access-Control-Request-Headers` 和 `Origin`） |

### 2. 会员限制（VIP 解锁的核心）

`GET /api/v1/device/preferences` 与 `GET /api/v1/device/<device_id>/preferences` 返回：

```json
{"code":0,"msg":"ok","data":{"version":1,"expired_at":1798559175,"user_id":"...","platform":2,
 "features":{
   "screen_quality":{"periods":[{"start_time":null,"end_time":null,"grant_type":0,
       "limit":{"enable":true,"quality":["fast","general","hd"]}}]},
   "screen_refresh_rate":{"periods":[{"limit":{"enable":true,"fps":[30]}}]},
   "screen_true_color":{"periods":[{"limit":{"enable":false}}]},
   "screen_hdr":{"periods":[{"limit":{"enable":false}}]},
   "screen_custom_bitrate":{"periods":[{"limit":{"enable":false,"max_bitrate":...}}]},
   ...}}}
```

服务端做的事：遍历 `features`，对每个 `periods[].limit` 写入放宽后的值：

```python
set_limit('screen_quality', quality=['fast','general','hd','bluray','auto','custom'])
set_limit('screen_refresh_rate', fps=[30,60,90,144])
set_limit('screen_true_color', enable=True)
set_limit('screen_hdr', enable=True)
set_limit('screen_custom_bitrate', max_bitrate=100000000)
set_limit('relay_connection', enable=True)
set_limit('international_connect', enable=True)
set_limit('multi_window', enable=True)
set_limit('screen_virtual', enable=True)
set_limit('screen_super', enable=True)
set_limit('screensaver', allow_custom=True)
set_limit('privacy_enhanced', enable=True)
set_limit('multi_channel', enable=True)
set_limit('file_transport', max_total_speed=100000000)
set_limit('port_mapping', max_total_speed=1000000000)
```

并把 `data.expired_at` 改为 `now + 365d`。

> 注意：手机端真正读的是**设备级**路径 `/api/v1/device/<device_id>/preferences`；只覆写 `/api/v1/device/preferences` 无效。

### 3. 设备与房间

| 路径 | 说明 |
|---|---|
| `GET /api/v1/device/list` | 设备列表（`my_binded_devices`、`current_device`） |
| `POST /api/v1/device/android/init` / `windows/init` | 设备注册，返回设备对象；被控端对象需要 `status`、`publisher_availability_status` 等字段 |
| `POST /api/v1/device/controllable` | 可控状态 |
| `POST /api/v1/room/create` / `/api/v1/guest/room/create` | 建房，返回 RoomConfig：`signaling_server`、`token`、`signaling_list`、`sni_required_signaling_list`、`streamer_config`、`ws_connect_timeout_ms`、`report_*` 等 |
| `POST /api/v1/room/join/by_device/<device_id>` | 手机加入房间，也必须返回同一份 RoomConfig |
| `POST /api/v1/tool/configures_with_version` | 按请求体 `configures[].name` 返回对应配置对象（`ctrl_update_delay`、`custom_bitrate_limit`、`mobile_key_heartbeat` …） |

### 4. 响应签名

部分接口（`user/info`、`member/entitlements` 及 web 登录相关）带响应头
`x-param-ts` / `x-param-nonce` / `x-param-sign`，算法 `SHA1withRSA`（RSA 2048），
签名数据为 `x-param-nonce=<nonce>&x-param-ts=<ts>` + 响应体，公钥在 APK `aa.1/b`。
自建服务端没有官方私钥，做法是**回放官方抓到的签名头 + 原始响应体**（`server/data/signed_responses.json`），
PLAT=1（Windows）请求时原样带回。手机端直接跳过验签（见 APK_PATCHES）。

> 实现注意（2026-01 修复）：`signed_responses.json` 的磁盘形状是 `{ "METHOD path": {ts,nonce,sign,body} }`，
> 早期加载器按列表取 `v[0]` 导致 `KeyError` 被吞、`SIGNED` 恒空；现在同时接受对象与数组两种形状，并校验
> `ts/nonce/sign/body` 齐全。签名体不能改（无官方私钥），所以 `member/entitlements` 在 PC 端默认回放原签名体；
> 加 `UUYC_UNLOCK_SIGNED_ENTITLEMENTS=1` 才会返回解锁后的未签名版本。手机端该接口抓包形状是
> `data.android_perf_config`，与 PC 端的 `features` 形状不同，服务端按 `X-Param-PLAT` 分流，不要混用。

### 5. preferences 的平台差异

- 手机（PLAT=2）请求 `/api/v1/device/<device_id>/preferences`：返回会员 `features`，服务端全部放开。
- PC（PLAT=1）请求同名路径：抓包里返回的是 `data.device_preferences`（`device_id`、`tools.sequence`）。
  服务端用该模板回 `device_preferences`（`device_id` 重写为请求路径中的 id），并把解锁后的
  `features/expired_at/...` 合并进同一 `data`，两类客户端都能取到所需字段。
- `room/create` / `guest/room/create` 的 RoomConfig 模板优先取 HAR，缺失时回退 `replay.json` 里
  `POST /api/v1/device/android_controllable` 的完整 `data`。

## 二、信令（Socket.IO v4 over WebSocket）

URL：`wss://<signaling_server>/socket.io/?transport=websocket&EIO=4`
握手头：`X-NRD-AUTH: <room token>`，`streamer_version`，`streamer_flag: {"sdp_flags":{"gzip_sdp":true}}`。
角色：`streamer_version` 以 `V5` 开头 = PC 被控端，`V4` 开头 = 手机主控端。

Engine.IO：服务端先发 `0{...}`（`pingInterval`、`pingTimeout`），客户端 `40` → 服务端 `40{"sid":...}`；
**服务端每 pingInterval 发 `2`，客户端回 `3`**（服务端不发 ping 时客户端会 ~45s 断线重连）。

### 1. `room_info`

客户端：`42<ack_id>["room_info"]`

服务端 ack：

```json
[{"ec":0,
  "publisher":{"client_id":"<pc client id>","streamer_data":"{}","app_control_id":""},
  "subscribers":[{"client_id":"<phone client id>","app_control_id":"","controller_platform":0}],
  "iceServers":[{"urls":["stun:stun.l.google.com:19302"]}],
  "reconnect_buffer":0,
  "force_relay":false,"force_auto_switch_pkt_loss":false,"force_auto_switch_latency":false,
  "possible_auto_switch_pkt_loss":false,"possible_auto_switch_latency":false,
  "possible_auto_switch_min_latency":false,"auto_switch_network":false,"relay_ins_type":0,
  "publisher_country":"","publisher_province":"","publisher_city":"","publisher_isp":"","publisher_relay_isp":"",
  "subscriber_country":"","subscriber_province":"","subscriber_city":"","subscriber_isp":"","subscriber_relay_isp":""}]
```

（`4310["success",{"reconnect_key":"..."}]` 这种 ack 客户端不接受，收到即 `leave`。）

`refresh_reconnect_key` 也要 ack（`["success",{"reconnect_key":"..."}]`）。

### 2. 主控端 → 服务端：`control`

二进制事件（1 个附件，即 `app_data` protobuf）：

```
451-<ackId>["control",{"app_control_id":"...","app_data":{"_placeholder":true,"num":0},
  "geo_exit_ip":"","geo_timezone":"Asia/Shanghai",
  "streamer_data":"{\"control_id\":\"...\",\"device_capability\":{...}}"}]
<binary frame: app_data>
```

服务端 ack：

```json
["success",{"client_id":"<phone client id>","ice_id":"ice-1","app_control_id":"<echo>",
  "code":0,"msg":"ok","iceServers":[],"controller_platform":2,"streamer_data":"{}",
  "force_relay":false,"auto_switch_network":false,"relay_ins_type":0,
  "force_auto_switch_pkt_loss":0,"force_auto_switch_latency":0,
  "possible_auto_switch_pkt_loss":0,"possible_auto_switch_latency":0}]
```

### 3. 服务端 → 被控端：`be-controlled`

```json
451-["be-controlled",{"capture_type":4,"ice_id":"ice-1","client_id":"<phone client id>",
  "app_control_id":"<echo>","streamer_data":"<control 里的 streamer_data>",
  "app_data":{"_placeholder":true,"num":0},"controller_platform":2,
  "geo_exit_ip":"","geo_timezone":"Asia/Shanghai"}]
<binary frame: control 的 app_data>
```

`capture_type`: 4 = desktop（5=window, 6=mumu, 7=stop, 8=restart）。**`app_data` 必须带**，否则被控端只回 `forward_setting` 不答 offer。

### 4. `soac` 中继

两端都发 `42["soac",{"client_id":"...","data":{"type":"offer|answer|candidate|restart_ice","sdp":"v=0...","candidate":{...},"ice_id":"ice-1","app_control_id":"..."}}]`，
以及带附件的形式（gzip SDP / guard）：

```
451-["soac",{"data":{"payload":{"_placeholder":true,"num":0},"trace_id":"..."}}]
<binary>
```

服务端原样转发 `soac` 事件和紧随其后的二进制帧到对端，**不要转发 `guard` 事件**（`data.type=="guard"` 的本地处理）。
`release`（`42["release",{"data":{},"ice_id":"..."}]`）、`forward_setting`、`ice_finished_log` 等也按原样双向转发。

### 5. 断线清理

客户端会 `42["leave"]` 后断开；服务端只应把中继目标限定给**最新的对端连接**（按 `room_info` 时间或握手时间），
否则旧连接会收到重复的 soac，导致会话异常。

## 三、参考

- 被控端协议（protobuf / 登录签名 / 信令）：https://github.com/ylh440104/gv_pb
- 主控端（网页版）实现：https://github.com/mcpol-studio/uurc-web
- 逆向记录：https://678234.xyz/2026/05/18/UURC-Web/
- 日志/协议工具集：https://github.com/zhishanqiongli/uu-tools
