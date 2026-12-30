# Android 改包说明（UU 远程 4.50.0，包名 com.netease.uuremote）

目标：让主控端连到自建 mock API，并跳过官方响应签名校验。签名改动仅用于本地研究。

## 工具

```bash
apktool d base.apk -o apk_out
# 改完后
apktool b apk_out -o mod_unsigned.apk
zipalign -f -p 4 mod_unsigned.apk mod_aligned.apk
apksigner sign --ks debug.keystore --ks-pass pass:android --key-pass pass:android \
  --out mod_signed.apk mod_aligned.apk
adb install -r mod_signed.apk
```

## 需要改的点

### 1. API 主机 → 自建服务

`smali_classes2/dc/1/g.smali` 里有 API base URL 字符串（`https://api.nrd.nie.163.com` 等）。
把主机改成你的 mock 地址，例如：
```
const-string v2, "127.0.0.1:8443"     # 通过 adb reverse 转发到 NAS
```
（`g.smali` 里有多处 `const-string` 引用同一主机，整文件搜索替换即可。）

### 2. 跳过 APK 签名校验

`smali/Ba/p.smali` 里比较签名的方法，强制返回 true（改 `return v0` 的 v0 为 0x1 / 或 `goto :cond_*`）。

### 3. 跳过响应签名校验

`smali_classes2/Za/e.1.smali` 里校验 `x-param-sign` 的方法（`Signature.getInstance("SHA1withRSA")` 那段）：
把失败分支改成 `goto :cond_12`（即 `:cond_12` 为成功路径），让校验恒通过。

### 4. 允许明文 / 用户 CA

新建 `res/xml/nsc_mod.xml`：

```xml
<?xml version="1.0" encoding="utf-8"?>
<network-security-config>
    <base-config cleartextTrafficPermitted="true">
        <trust-anchors>
            <certificates src="system"/>
            <certificates src="user"/>
        </trust-anchors>
    </base-config>
</network-security-config>
```

在 `AndroidManifest.xml` 的 `<application>` 上加 `android:networkSecurityConfig="@xml/nsc_mod"`，
并确保 `android:usesCleartextTraffic="true"`。

## 运行

```bash
adb reverse tcp:8443 tcp:8443
adb reverse tcp:8444 tcp:8444
adb reverse tcp:8445 tcp:8445
```

App 启动后自动以 mock JWT 登录（mock 的 `login/by_mobile` 会接受任意验证码），设备列表显示在线，
进入设备 → 进入桌面 即可远控。

## 附注

- 远控会话里的“显示”面板是否出现“设备性能受限，当前画质帧率不支持”，取决于被控端/主控端能力表（`streamer_data`）
  与 `preferences` 放开后的档位组合；`preferences` 放开后 144 帧 / 原画等选项可选。
- 不要改 `libstreamer.so`：它的 TLS 只信任系统根证书（内置 BoringSSL 根库），信令域名需要用受信任的证书
  （例如 Tailscale Funnel 的 Let's Encrypt 证书），而不是给手机装用户 CA。
