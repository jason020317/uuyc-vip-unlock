@echo off
rem ============================================================
rem  UU Remote self-hosted stack - auto start on Windows boot
rem  One PC + one phone: everything runs on this PC.
rem    - uuyc_server.py : mock API + Socket.IO signaling + mux + /clash-home.yaml
rem    - xray.exe       : VLESS + WS + TLS on 127.0.0.1:10001 (path /vless-ws)
rem    - 443 forwarders : %SystemRoot%\System32\drivers\etc\hosts -> 127.0.0.1:443 -> 127.0.0.1:8443
rem  Phone reaches the PC through Tailscale Funnel:
rem    tailscale funnel --bg --yes 8450
rem  Edit the three placeholders below to match your machine.
rem ============================================================
setlocal
set "ROOT=%~dp0.."
set "PY=C:\Users\YourUser\AppData\Local\Programs\Python\Python312\python.exe"
set "FUNNEL_HOST=win-pc-new.YOUR-TAILNET.ts.net"

set UUYC_BASE=%ROOT%
set UUYC_SIGNAL_URL=wss://%FUNNEL_HOST%/

start "uuyc-server" /min "%PY%" "%ROOT%\server\uuyc_server.py"
if exist "%ROOT%\xray\xray.exe" start "uuyc-xray" /min "%ROOT%\xray\xray.exe" run -config "%ROOT%\xray\config.json"
start "uuyc443" /min "%PY%" "%ROOT%\server\pc_443_forward.py"
start "uuyc443v6" /min "%PY%" "%ROOT%\server\pc_443_forward6.py"

rem wait for forwarders + tailscale, then restart the controlled-side service so it retries API
ping -n 8 127.0.0.1 >nul
sc stop GameViewerService >nul 2>&1
ping -n 3 127.0.0.1 >nul
sc start GameViewerService >nul 2>&1
endlocal
