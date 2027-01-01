@echo off
rem ============================================================
rem  UU Remote self-hosted stack - auto start on Windows boot
rem  One PC + one phone: everything runs on this PC.
rem    - uuyc_server.py : mock API + Socket.IO signaling + mux + /clash-home.yaml
rem    - xray.exe       : VLESS + WS + TLS on 127.0.0.1:10001 (path /vless-ws)
rem    - 443 forwarders : hosts entries -> 127.0.0.1:443 -> mock API :8443
rem  Phone reaches the PC through Tailscale Funnel:
rem    tailscale funnel --bg --yes 8450
rem
rem  Environment overrides (set before running, or edit the placeholders below):
rem    UUYC_PYTHON      path to python.exe
rem    UUYC_FUNNEL_HOST <pc-node>.<tailnet>.ts.net
rem    UUYC_SIGNAL_URL  wss://.../  (derived from UUYC_FUNNEL_HOST when unset)
rem ============================================================
setlocal
set "ROOT=%~dp0.."
if not defined UUYC_PYTHON set "UUYC_PYTHON=C:\Users\YourUser\AppData\Local\Programs\Python\Python312\python.exe"
if not defined UUYC_FUNNEL_HOST set "UUYC_FUNNEL_HOST=win-pc-new.YOUR-TAILNET.ts.net"
if not defined UUYC_SIGNAL_URL set "UUYC_SIGNAL_URL=wss://%UUYC_FUNNEL_HOST%/"

if not exist "%UUYC_PYTHON%" (
  echo [uuyc] python not found: "%UUYC_PYTHON%"
  echo [uuyc] set UUYC_PYTHON to your python.exe and rerun
  exit /b 1
)

set "UUYC_BASE=%ROOT%"
set "UUYC_SIGNAL_URL=%UUYC_SIGNAL_URL%"

if not exist "%ROOT%\server\server_cert.pem" (
  echo [uuyc] generating local CA + server certificate...
  "%UUYC_PYTHON%" "%ROOT%\server\make_cert.py"
)

start "uuyc-server" /min "%UUYC_PYTHON%" "%ROOT%\server\uuyc_server.py"
if exist "%ROOT%\xray\xray.exe" (
  if exist "%ROOT%\xray\config.json" start "uuyc-xray" /min "%ROOT%\xray\xray.exe" run -config "%ROOT%\xray\config.json"
)
start "uuyc443" /min "%UUYC_PYTHON%" "%ROOT%\server\pc_443_forward.py"
start "uuyc443v6" /min "%UUYC_PYTHON%" "%ROOT%\server\pc_443_forward6.py"

rem wait for forwarders + tailscale, then restart the controlled-side service so it retries API
ping -n 8 127.0.0.1 >nul
sc stop GameViewerService >nul 2>&1
ping -n 3 127.0.0.1 >nul
sc start GameViewerService >nul 2>&1
endlocal
