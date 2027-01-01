"""UU Remote (GameViewer 4.50.0) self-hosted mock API + Socket.IO signaling relay.

Listeners:
  HTTPS API   0.0.0.0:8443   mock of api.nrd.nie.163.com (preferences unlocked)
  WS signaling 0.0.0.0:8444  Socket.IO v4 / Engine.IO v4 relay
  WSS         0.0.0.0:8445   same relay over TLS
  mux         0.0.0.0:8450   /clash-home.yaml, /vless-ws -> Xray, WS -> relay, HTTP -> API
  plain HTTP  127.0.0.1:8451 same API for the mux path

Environment (all optional):
  UUYC_BASE, UUYC_SIGNAL_URL, UUYC_WSS_URL,
  UUYC_API_PORT, UUYC_WS_PORT, UUYC_WSS_PORT, UUYC_PLAIN_API_PORT, UUYC_MUX_PORT,
  UUYC_XRAY_PORT, UUYC_PLAIN_API_HOST,
  UUYC_MAX_BITRATE, UUYC_FPS_LIST, UUYC_QUALITY,
  UUYC_FILE_TRANSPORT_SPEED, UUYC_PORT_MAPPING_SPEED, UUYC_CLIPBOARD_SPEED,
  UUYC_EXPIRE_DAYS, UUYC_PC_DEVICE_PREFS, UUYC_UNLOCK_SIGNED_ENTITLEMENTS,
  UUYC_LOG, UUYC_LOG_MAX_BYTES, UUYC_WS_IDLE_TIMEOUT, UUYC_MAX_WS_FRAME
"""
import base64
import hashlib
import hmac
import json
import os
import queue
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

# --------------------------------------------------------------------------- paths
HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.environ.get('UUYC_BASE', os.path.dirname(HERE))
DATA_DIR = os.path.join(HERE, 'data')
HAR = os.path.join(BASE, 'capture/latest2.har')
LOG_REQ = os.path.join(HERE, 'requests.log')
LOG_WS = os.path.join(HERE, 'ws.log')
CERT = os.path.join(HERE, 'server_cert.pem')
KEY = os.path.join(HERE, 'server_key.pem')


# --------------------------------------------------------------------------- config
def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == '':
        return default
    try:
        return int(raw)
    except ValueError:
        print('invalid %s=%r, using default %r' % (name, raw, default), flush=True)
        return default


def _env_flag(name, default=True):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ('0', 'false', 'off', 'no')


def _env_csv(name, default, cast=str):
    raw = os.environ.get(name)
    items = (raw if raw is not None else default).split(',')
    out = []
    for it in items:
        it = it.strip()
        if not it:
            continue
        try:
            out.append(cast(it))
        except ValueError:
            print('invalid item %r in %s' % (it, name), flush=True)
    return out


API_PORT = _env_int('UUYC_API_PORT', 8443)
WS_PORT = _env_int('UUYC_WS_PORT', 8444)
WSS_PORT = _env_int('UUYC_WSS_PORT', 8445)
PLAIN_API_PORT = _env_int('UUYC_PLAIN_API_PORT', 8451)
MUX_PORT = _env_int('UUYC_MUX_PORT', 8450)
XRAY_PORT = _env_int('UUYC_XRAY_PORT', 10001)
SIGNAL_URL = os.environ.get('UUYC_SIGNAL_URL', 'wss://signal.example.com/')
WSS_URL = os.environ.get('UUYC_WSS_URL', 'ws://127.0.0.1:8444/')
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'

MAX_BITRATE = _env_int('UUYC_MAX_BITRATE', 100_000_000)
FILE_TRANSPORT_SPEED = _env_int('UUYC_FILE_TRANSPORT_SPEED', 100_000_000)
PORT_MAPPING_SPEED = _env_int('UUYC_PORT_MAPPING_SPEED', 1_000_000_000)
CLIPBOARD_SPEED = _env_int('UUYC_CLIPBOARD_SPEED', 100_000_000)
QUALITIES = _env_csv('UUYC_QUALITY', 'fast,general,hd,bluray,auto,custom')
FPS_LIST = sorted(set(_env_csv('UUYC_FPS_LIST', '30,60,90,144', int)))
EXPIRE_DAYS = _env_int('UUYC_EXPIRE_DAYS', 365)
PC_DEVICE_PREFS = _env_flag('UUYC_PC_DEVICE_PREFS', True)
UNLOCK_SIGNED_ENTITLEMENTS = _env_flag('UUYC_UNLOCK_SIGNED_ENTITLEMENTS', False)
LOG_ENABLED = _env_flag('UUYC_LOG', True)
LOG_MAX_BYTES = _env_int('UUYC_LOG_MAX_BYTES', 8 * 1024 * 1024)
WS_IDLE_TIMEOUT = _env_int('UUYC_WS_IDLE_TIMEOUT', 75)
WS_HANDSHAKE_TIMEOUT = _env_int('UUYC_WS_HANDSHAKE_TIMEOUT', 15)
MAX_WS_FRAME = _env_int('UUYC_MAX_WS_FRAME', 8 * 1024 * 1024)
MAX_BODY_BYTES = _env_int('UUYC_MAX_BODY_BYTES', 8 * 1024 * 1024)
HTTP_IDLE_TIMEOUT = _env_int('UUYC_HTTP_IDLE_TIMEOUT', 90)

# Speed floor per speed-limited feature (max_total_speed).
SPEED_FLOORS = {
    'file_transport': FILE_TRANSPORT_SPEED,
    'port_mapping': PORT_MAPPING_SPEED,
    'clipboard_file_transport': CLIPBOARD_SPEED,
}


# --------------------------------------------------------------------------- data loading
def _read_json(path, default=None):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        print('load %s failed: %r' % (path, e), flush=True)
        return default


def _as_text(obj):
    if obj is None or isinstance(obj, str):
        return obj
    return json.dumps(obj, ensure_ascii=False)


_HAR_ENTRIES = []
if os.path.exists(HAR):
    _har = _read_json(HAR) or {}
    _HAR_ENTRIES = ((_har.get('log') or {}).get('entries') or [])


def _har_text(*needles):
    for e in _HAR_ENTRIES:
        try:
            t = (((e.get('response') or {}).get('content') or {}).get('text') or '')
        except Exception:
            continue
        if t and all(n in t for n in needles):
            return t
    return None


# ---------- HAR replay map: (method, path) -> (status, body text) ----------
resp_map = {}
for e in _HAR_ENTRIES:
    try:
        req = e['request']
        url = req['url']
        if 'nrd.nie.163.com' not in url:
            continue
        p = urllib.parse.urlparse(url)
        key = (req['method'], p.path)
        text = e['response'].get('content', {}).get('text')
        if text and key not in resp_map:
            resp_map[key] = (e['response'].get('status', 200), text)
    except Exception:
        continue

_REPLAY = _read_json(os.path.join(DATA_DIR, 'replay.json'), {}) or {}
if not resp_map:
    for _k, _v in (_REPLAY.get('resp') or {}).items():
        try:
            _m, _, _p = _k.partition(' ')
            resp_map[(_m, _p)] = (_v[0], _v[1])
        except Exception:
            continue
print('loaded', len(resp_map), 'replay responses', flush=True)


# --------------------------------------------------------------------------- VIP unlock
def _upgrade_limit(name, lim):
    """Raise every known limit key inside one feature period to the unlocked value."""
    changed = False
    if 'enable' in lim and lim['enable'] is not True:
        lim['enable'] = True
        changed = True
    if isinstance(lim.get('quality'), list) and lim['quality'] != QUALITIES:
        lim['quality'] = list(QUALITIES)
        changed = True
    if isinstance(lim.get('fps'), list) and lim['fps'] != FPS_LIST:
        lim['fps'] = list(FPS_LIST)
        changed = True
    if 'max_bitrate' in lim:
        try:
            cur = int(lim.get('max_bitrate') or 0)
        except (TypeError, ValueError):
            cur = 0
        if MAX_BITRATE > cur:
            lim['max_bitrate'] = MAX_BITRATE
            changed = True
    if 'max_total_speed' in lim:
        floor = SPEED_FLOORS.get(name)
        if floor:
            try:
                cur = int(lim.get('max_total_speed') or 0)
            except (TypeError, ValueError):
                cur = 0
            if floor > cur:
                lim['max_total_speed'] = floor
                changed = True
    if 'allow_custom' in lim and lim['allow_custom'] is not True:
        lim['allow_custom'] = True
        changed = True
    return changed


def unlock_data(data, now=None):
    """Unlock every membership limit carried by a payload's ``data`` object.

    Shared by device preferences and member entitlements: walks *all* features
    (not a hard-coded list) so new features in future captures are covered.
    Also extends dated grant periods and ``data.expired_at`` by EXPIRE_DAYS.
    """
    now = int(time.time()) if now is None else int(now)
    ttl = EXPIRE_DAYS * 86400
    if not isinstance(data, dict):
        return data
    feats = data.get('features')
    if isinstance(feats, dict):
        for name, feat in feats.items():
            if not isinstance(feat, dict):
                continue
            periods = feat.get('periods')
            if not isinstance(periods, list):
                continue
            for per in periods:
                if not isinstance(per, dict):
                    continue
                lim = per.get('limit')
                if isinstance(lim, dict):
                    _upgrade_limit(name, lim)
                end_time = per.get('end_time')
                if isinstance(end_time, (int, float)) and end_time < now + ttl:
                    per['end_time'] = now + ttl
    data['expired_at'] = now + ttl
    return data


def _has_features(text):
    try:
        d = json.loads(text).get('data')
    except Exception:
        return False
    return isinstance(d, dict) and isinstance(d.get('features'), dict)


def _find_preferences_template():
    t = resp_map.get(('GET', '/api/v1/device/preferences'))
    if t and t[1] and _has_features(t[1]):
        return t[1]
    for (m, p), (st, text) in resp_map.items():
        if m == 'GET' and p.endswith('/preferences') and text and _has_features(text):
            return text
    return None


def _build_from_template(raw, builder_note):
    if not raw:
        print('WARNING: no %s template found in capture data; serving empty data' % builder_note, flush=True)
        return {'code': 0, 'msg': 'ok', 'data': {}}
    try:
        obj = json.loads(raw)
    except Exception as e:
        print('WARNING: %s template is not valid JSON: %r' % (builder_note, e), flush=True)
        return {'code': 0, 'msg': 'ok', 'data': {}}
    if not isinstance(obj, dict) or not isinstance(obj.get('data'), dict):
        print('WARNING: %s template has no data object' % builder_note, flush=True)
        return {'code': 0, 'msg': 'ok', 'data': {}}
    unlock_data(obj['data'])
    return obj


PREFERENCES = _build_from_template(_find_preferences_template(), 'preferences')
print('preferences built', bool(PREFERENCES.get('data')), flush=True)


def make_token():
    return 'mock_' + base64.b64encode(os.urandom(24)).decode().rstrip('=')


# ---------- room config template ----------
CFG_TEMPLATE = {}
for e in _HAR_ENTRIES:
    try:
        u = e['request']['url']
        if '/api/v1/room/create' not in u and 'android_controllable' not in u:
            continue
        d = json.loads(e['response'].get('content', {}).get('text', '{}')).get('data') or {}
    except Exception:
        continue
    if isinstance(d, dict) and d.get('signaling_server'):
        CFG_TEMPLATE = d
        break
if not CFG_TEMPLATE:
    # No HAR next to the checkout: reuse the full RoomConfig captured in replay.json
    # (the android_controllable response carries signaling_server/token/timeouts/...).
    for (m, p), (st, text) in resp_map.items():
        try:
            d = json.loads(text).get('data') or {}
        except Exception:
            continue
        if isinstance(d, dict) and d.get('signaling_server') and d.get('token'):
            CFG_TEMPLATE = d
            break
print('room config template keys:', list(CFG_TEMPLATE.keys()), flush=True)


def build_room_config():
    cfg = json.loads(json.dumps(CFG_TEMPLATE or {}))
    cfg['signaling_server'] = SIGNAL_URL
    cfg['signaling_list'] = [SIGNAL_URL]
    cfg['sni_required_signaling_list'] = [SIGNAL_URL]
    cfg['streamer_config'] = '{}'
    # keep original token to avoid client-side validation issues
    return cfg


# --------------------------------------------------------------------------- tokens / user
def b64url(b):
    return base64.urlsafe_b64encode(b).decode().rstrip('=')


def make_jwt(user_id):
    header = b64url(json.dumps({'alg': 'HS256', 'kid': 'v2', 'typ': 'JWT'}).encode())
    now = int(time.time())
    payload = b64url(json.dumps({
        'sub': user_id, 'iat': now, 'nbf': now, 'jti': 'mock-' + os.urandom(8).hex(),
        'type': 'access', 'fresh': False, 'csrf': os.urandom(8).hex(),
        'device_id': 'androidDevice001', 'client_id': 'clientId00000001', 'system_id': '',
        'ip': '127.0.0.1', 'nonce': 'mock', 'cpc_resource_id': None, 'key_ver': 'v2',
        'exp': now + 86400 * 365,
    }).encode())
    sig = b64url(hmac.new(b'mock-key', (header + '.' + payload).encode(), hashlib.sha256).digest())
    return header + '.' + payload + '.' + sig


USER_ID = 'userId0000000001'


def find_data(pred):
    for (m, p), (st, t) in resp_map.items():
        try:
            d = json.loads(t).get('data')
        except Exception:
            continue
        if isinstance(d, dict) and pred(d):
            return t
    return None


USER_INFO = _as_text(_REPLAY.get('user_info'))
_hi = _har_text('"member_type"', '"nickname"')
if _hi:
    USER_INFO = _hi
print('user_info found:', bool(USER_INFO), flush=True)

CONFIGURES = _as_text(_REPLAY.get('configures'))
_hc = _har_text('ctrl_update_delay', 'custom_bitrate_limit', '"code"')
if _hc:
    CONFIGURES = _hc
print('configures found:', bool(CONFIGURES), flush=True)


# ---------- Windows-side captured responses ----------
def _load_response_map(path):
    out = {}
    raw = _read_json(path, {}) or {}
    for k, v in raw.items():
        kk = k
        parts = k.split(' ', 1)
        if len(parts) == 2 and parts[0] in ('GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'):
            kk = parts[1]
        out[kk.split('?')[0]] = v
    return out


WIN_RESP = _load_response_map(os.path.join(DATA_DIR, 'win_responses.json'))
print('win responses:', len(WIN_RESP), flush=True)

# config name -> config object (merge phone HAR body + captured windows configs)
CONFIG_MAP = {}
try:
    if CONFIGURES:
        for k, v in (json.loads(CONFIGURES).get('data') or {}).items():
            CONFIG_MAP[k] = v
except Exception:
    pass


def merge_config_map(data):
    for _k, _v in (data or {}).items():
        _cur = CONFIG_MAP.get(_k)
        if _cur is None or (isinstance(_v, dict) and _v.get('data') is not None) \
                or not (isinstance(_cur, dict) and _cur.get('data') is not None):
            CONFIG_MAP[_k] = _v


for _r in WIN_RESP.get('/api/v1/tool/configures_with_version', []):
    try:
        merge_config_map(_r.get('data'))
    except Exception:
        pass
print('config map keys:', list(CONFIG_MAP.keys()), flush=True)


# ---------- PC UI captured responses ----------
PCUI = {}
for _k, _v in (_read_json(os.path.join(DATA_DIR, 'pc_ui_responses.json'), {}) or {}).items():
    kk = _k
    parts = _k.split(' ', 1)
    if len(parts) == 2 and parts[0] in ('GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'):
        kk = parts[1]
    arr = []
    for s in _v:
        if isinstance(s, str):
            try:
                arr.append(json.loads(s))
            except Exception:
                arr.append(s)
        else:
            arr.append(s)
    PCUI[kk.split('?')[0]] = arr
    if kk.split('?')[0] == '/api/v1/tool/configures_with_version':
        for _r in arr:
            try:
                merge_config_map(_r.get('data'))
            except Exception:
                pass
print('pc_ui responses:', len(PCUI), 'config keys now:', len(CONFIG_MAP), flush=True)


# ---------- signed responses (Windows replay; signature cannot be forged) ----------
def load_signed(raw):
    """Normalize both on-disk shapes: {key: {ts,nonce,sign,body}} and {key: [ {...} ]}."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if not isinstance(k, str):
            continue
        kk = k
        parts = k.split(' ', 1)
        if len(parts) == 2 and parts[0] in ('GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'):
            kk = parts[1]
        kk = kk.split('?')[0]
        item = None
        if isinstance(v, dict):
            item = v
        elif isinstance(v, list) and v:
            item = v[0] if isinstance(v[0], dict) else None
        if not item:
            continue
        if item.get('ts') and item.get('nonce') and item.get('sign') \
                and item.get('body') is not None:
            out[kk] = item
    return out


SIGNED = load_signed(_read_json(os.path.join(DATA_DIR, 'signed_responses.json'), {}) or {})
if SIGNED:
    print('signed responses:', sorted(SIGNED.keys()), flush=True)
else:
    print('signed responses: none loaded', flush=True)


def _find_entitlements_template():
    sig = SIGNED.get('/api/v1/member/entitlements')
    if sig and _has_features(sig.get('body')):
        return sig['body']
    t = resp_map.get(('GET', '/api/v1/member/entitlements'))
    if t and t[1] and _has_features(t[1]):
        return t[1]
    return None


ENTITLEMENTS = None
_ent_raw = _find_entitlements_template()
if _ent_raw:
    try:
        _ent_obj = json.loads(_ent_raw)
        if isinstance(_ent_obj, dict) and isinstance(_ent_obj.get('data'), dict):
            unlock_data(_ent_obj['data'])
            ENTITLEMENTS = _ent_obj
    except Exception as e:
        print('entitlements template invalid: %r' % (e,), flush=True)


def _pc_device_preferences(device_id):
    """Windows client asks device/<id>/preferences for device_preferences.tools.

    We replay the captured PC-side device_preferences and additively merge the
    unlocked membership features into the same data object.
    """
    if not PC_DEVICE_PREFS:
        return None
    base = None
    for _k, v in PCUI.items():
        if _k.startswith('/api/v1/device/') and _k.endswith('/preferences') and v \
                and isinstance(v[0], dict) \
                and isinstance((v[0].get('data') or {}).get('device_preferences'), dict):
            base = v[0]
            break
    if base is None:
        return None
    obj = json.loads(json.dumps(base))
    data = obj.get('data')
    if not isinstance(data, dict):
        return None
    dp = data.get('device_preferences')
    if isinstance(dp, dict):
        dp['device_id'] = device_id
    pdata = PREFERENCES.get('data')
    if isinstance(pdata, dict):
        for k in ('version', 'expired_at', 'user_id', 'platform', 'features', 'checkpoint_at'):
            if k in pdata and k not in data:
                data[k] = pdata[k]
    return obj


MSG_SUMMARY = find_data(lambda d: 'no_read_num' in d)
_dev_list = resp_map.get(('GET', '/api/v1/device/list'), (200, '{}'))[1]
try:
    _devdata = json.loads(_dev_list).get('data', {})
    CURRENT_DEVICE = _devdata.get('current_device', {})
except Exception:
    _devdata = {}
    CURRENT_DEVICE = {}

WIN_DEVICE = None
for _x in (_devdata.get('my_binded_devices') or []):
    if _x.get('platform') == 1 and _x.get('device_id') == 'windowsDevice001':
        WIN_DEVICE = _x
        break
if WIN_DEVICE is None:
    for _x in (_devdata.get('my_binded_devices') or []):
        if _x.get('platform') == 1:
            WIN_DEVICE = _x
            break
if WIN_DEVICE is None:
    WIN_DEVICE = CURRENT_DEVICE


def override(method, path, body_text, plat=''):
    if path == '/api/v1/security/mobile/code':
        return 200, {'code': 0, 'msg': 'ok', 'data': {}}
    if path == '/api/v1/login/by_mobile':
        return 200, {'code': 0, 'msg': 'ok', 'data': {
            'user_id': USER_ID, 'nickname': '138******00', 'token': make_jwt(USER_ID)}}
    if path == '/api/v1/guest/create':
        _gid = base64.b16encode(os.urandom(8)).decode()
        return 200, {'code': 0, 'msg': 'ok', 'data': {
            'token': make_jwt(USER_ID), 'userId': USER_ID, 'user_id': USER_ID,
            'guestToken': 'guesttok_' + _gid, 'guest_token': 'guesttok_' + _gid,
            'guestId': 'guest_' + _gid, 'guest_id': 'guest_' + _gid,
            'nickName': '138******00', 'nickname': '138******00',
            'clientId': 'clientId00000001', 'client_id': 'clientId00000001',
            'deviceId': 'windowsDevice001', 'device_id': 'windowsDevice001',
            'isDeviceInited': True}}
    if path == '/api/v1/device/android/init':
        return 200, {'code': 0, 'msg': 'ok', 'data': CURRENT_DEVICE}
    if path == '/api/v1/device/windows/init':
        r = WIN_RESP.get(path)
        if r:
            return 200, r[0]
        return 200, {'code': 0, 'msg': 'ok', 'data': WIN_DEVICE}
    if path == '/api/v1/device/controllable':
        r = WIN_RESP.get(path)
        if r:
            return 200, r[0]
        return 200, {'code': 0, 'msg': 'ok', 'data': {'controllable': True}}
    if path == '/api/v1/device/android_controllable':
        return 200, {'code': 0, 'msg': 'ok', 'data': build_room_config()}
    if path == '/api/v1/tool/configures_with_version':
        names = []
        try:
            req = json.loads(body_text)
            names = [c.get('name') for c in (req.get('configures') or []) if isinstance(c, dict)]
        except Exception:
            pass
        data = {}
        for n in names:
            if n in CONFIG_MAP:
                data[n] = CONFIG_MAP[n]
        if not names:
            data = dict(CONFIG_MAP)
        return 200, {'code': 0, 'msg': 'ok', 'data': data}
    for _p in ('/api/v1/app/global/whitelist_url', '/api/v1/device/wake_on_lan/info',
               '/api/v1/tool/fp/token', '/api/v1/device/share/info'):
        if path == _p and WIN_RESP.get(_p):
            return 200, WIN_RESP[_p][0]
    if path == '/api/v1/user/info' and USER_INFO:
        try:
            return 200, json.loads(USER_INFO)
        except Exception:
            pass
    if path == '/api/v1/message/summary' and MSG_SUMMARY:
        try:
            return 200, json.loads(MSG_SUMMARY)
        except Exception:
            pass
    if path == '/api/v1/member/entitlements' and str(plat) == '1' \
            and UNLOCK_SIGNED_ENTITLEMENTS and ENTITLEMENTS is not None:
        return 200, ENTITLEMENTS
    if path in ('/api/v1/room/create', '/api/v1/guest/room/create'):
        return 200, {'code': 0, 'msg': 'ok', 'data': build_room_config()}
    if path.startswith('/api/v1/room/join'):
        return 200, {'code': 0, 'msg': 'ok', 'data': build_room_config()}
    if path == '/api/v1/device/preferences' or \
            (path.startswith('/api/v1/device/') and path.endswith('/preferences')):
        if str(plat) == '1' and path != '/api/v1/device/preferences' \
                and path.startswith('/api/v1/device/'):
            _dev_id = path[len('/api/v1/device/'):-len('/preferences')].strip('/')
            pc = _pc_device_preferences(_dev_id)
            if pc is not None:
                return 200, pc
        return 200, PREFERENCES
    # Windows client (PLAT=1) gets the captured PC-side responses when available
    if str(plat) == '1' and PCUI.get(path):
        r = PCUI[path][0]
        if isinstance(r, dict):
            return 200, r
    return None


# --------------------------------------------------------------------------- logging
class _LogSink:
    """Non-blocking, size-rotated JSONL log sink.

    The signaling hot path never touches the disk directly: lines go to a bounded
    queue and one background thread writes them in batches. When the queue is
    full (disk stalled) lines are dropped and counted instead of blocking.
    """

    def __init__(self, path, enabled=True, max_bytes=8 * 1024 * 1024, backups=2):
        self.path = path
        self.enabled = enabled
        self.max_bytes = max_bytes
        self.backups = backups
        self._q = queue.Queue(maxsize=20000)
        self._thread = None
        self._start_lock = threading.Lock()
        self.dropped = 0

    def _ensure(self):
        if self._thread is None:
            with self._start_lock:
                if self._thread is None:
                    t = threading.Thread(target=self._run, name='log:' + os.path.basename(self.path),
                                         daemon=True)
                    self._thread = t
                    t.start()

    def log(self, obj):
        if not self.enabled:
            return
        line = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
        self._ensure()
        try:
            self._q.put_nowait(line)
        except queue.Full:
            self.dropped += 1

    def flush(self, timeout=2.0):
        if not self.enabled:
            return True
        end = time.time() + timeout
        while time.time() < end:
            if self._q.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return self._q.unfinished_tasks == 0

    def _rotate(self):
        for i in range(self.backups - 1, 0, -1):
            src = '%s.%d' % (self.path, i)
            dst = '%s.%d' % (self.path, i + 1)
            if os.path.exists(src):
                try:
                    os.replace(src, dst)
                except OSError:
                    pass
        if os.path.exists(self.path):
            try:
                os.replace(self.path, self.path + '.1')
            except OSError:
                pass

    def _run(self):
        f = None
        size = 0
        while True:
            try:
                line = self._q.get()
            except Exception:
                continue
            batch = [line]
            while len(batch) < 256:
                try:
                    batch.append(self._q.get_nowait())
                except queue.Empty:
                    break
            try:
                data = ('\n'.join(batch) + '\n').encode('utf-8')
                if f is None:
                    f = open(self.path, 'ab')
                    size = os.fstat(f.fileno()).st_size
                if self.max_bytes > 0 and size > 0 and size + len(data) > self.max_bytes:
                    f.close()
                    f = None
                    self._rotate()
                    f = open(self.path, 'ab')
                    size = 0
                if f is not None:
                    f.write(data)
                    f.flush()
                    size += len(data)
            except Exception:
                try:
                    if f is not None:
                        f.close()
                except Exception:
                    pass
                f = None
                time.sleep(0.5)
            finally:
                for _ in batch:
                    try:
                        self._q.task_done()
                    except Exception:
                        pass


REQ_LOG = _LogSink(LOG_REQ, enabled=LOG_ENABLED, max_bytes=LOG_MAX_BYTES)
WS_LOG = _LogSink(LOG_WS, enabled=LOG_ENABLED, max_bytes=LOG_MAX_BYTES)


def log_ws(obj):
    WS_LOG.log(obj)


# --------------------------------------------------------------------------- HTTP API
class ApiHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    timeout = HTTP_IDLE_TIMEOUT

    def log_message(self, fmt, *args):
        pass

    def _reject(self, code, reason):
        try:
            body = json.dumps({'code': code, 'msg': reason, 'data': {}}).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass
        self.close_connection = True

    def _handle(self):
        try:
            raw_len = self.headers.get('Content-Length')
            length = int(raw_len) if raw_len not in (None, '') else 0
        except (TypeError, ValueError):
            self._reject(400, 'bad Content-Length')
            return
        if length < 0:
            self._reject(400, 'bad Content-Length')
            return
        if length > MAX_BODY_BYTES:
            self._reject(413, 'request body too large')
            return
        body = self.rfile.read(length) if length else b''
        bt = body.decode('utf-8', 'ignore')
        try:
            REQ_LOG.log({'ts': time.strftime('%H:%M:%S'), 'method': self.command,
                         'path': self.path, 'headers': dict(self.headers),
                         'body': bt[:2000]})
        except Exception:
            pass
        path = urllib.parse.urlparse(self.path).path
        plat = self.headers.get('X-Param-PLAT', '')
        sig = SIGNED.get(path) if str(plat) == '1' else None
        if sig is not None and not (UNLOCK_SIGNED_ENTITLEMENTS
                                    and path == '/api/v1/member/entitlements'
                                    and ENTITLEMENTS is not None):
            status, text = 200, sig['body']
        else:
            sig = None
            ov = override(self.command, path, bt, plat)
            if ov is not None:
                status, obj = ov
                if isinstance(obj, str):
                    text = obj
                else:
                    text = json.dumps(obj, ensure_ascii=False)
            else:
                status, text = resp_map.get((self.command, path),
                                            (200, json.dumps({'code': 0, 'msg': 'ok', 'data': {}})))
        data = text.encode('utf-8')
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            origin = self.headers.get('Origin')
            if origin:
                self.send_header('Access-Control-Allow-Origin', origin)
                self.send_header('Access-Control-Allow-Credentials', 'true')
                self.send_header('Access-Control-Expose-Headers',
                                 'X-Param-TS, X-Param-Nonce, X-Param-Sign')
                self.send_header('Vary', 'Origin')
            if sig is not None:
                self.send_header('x-param-ts', sig['ts'])
                self.send_header('x-param-nonce', sig['nonce'])
                self.send_header('x-param-sign', sig['sign'])
            if path == '/api/v1/web/login/by_ticket':
                self.send_header('Set-Cookie',
                                 'nrd_access_token=%s; Domain=.163.com; HttpOnly; Path=/'
                                 % make_jwt(USER_ID))
                self.send_header('Set-Cookie',
                                 'nrd_csrf_access_token=%s; Domain=.163.com; Path=/'
                                 % base64.b64encode(os.urandom(16)).decode().rstrip('='))
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(data)
        except OSError:
            self.close_connection = True

    def do_OPTIONS(self):
        reqh = self.headers.get('Access-Control-Request-Headers', '')
        try:
            self.send_response(200)
            self.send_header('Access-Control-Allow-Origin', self.headers.get('Origin') or '*')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, PUT, DELETE, OPTIONS')
            if reqh:
                self.send_header('Access-Control-Allow-Headers', reqh)
            self.send_header('Access-Control-Allow-Credentials', 'true')
            self.send_header('Content-Length', '0')
            self.end_headers()
        except OSError:
            self.close_connection = True

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _handle


class TlsThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that performs the TLS handshake in the worker thread.

    The stock ``ssl.wrap_socket(httpd.socket, server_side=True)`` handshakes inside
    accept(), so one slow client stalls every other connection. Here accept() stays
    cheap and each connection handshakes under its own timeout.
    """
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, ctx=None, handshake_timeout=15):
        self.ssl_ctx = ctx
        self.handshake_timeout = handshake_timeout
        super().__init__(addr, handler)

    def process_request(self, request, client_address):
        if self.ssl_ctx is None:
            super().process_request(request, client_address)
            return
        try:
            request.settimeout(self.handshake_timeout)
        except OSError:
            pass
        t = threading.Thread(target=self._tls_process, args=(request, client_address),
                             name='api-tls', daemon=True)
        t.start()

    def _tls_process(self, sock, addr):
        tls = None
        try:
            tls = self.ssl_ctx.wrap_socket(sock, server_side=True)
            tls.settimeout(HTTP_IDLE_TIMEOUT)
        except Exception as e:
            print('api tls err', addr, repr(e), flush=True)
            try:
                if tls is not None:
                    tls.close()
                else:
                    sock.close()
            except Exception:
                pass
            return
        try:
            self.finish_request(tls, addr)
        except Exception:
            pass
        finally:
            try:
                self.shutdown_request(tls)
            except Exception:
                pass


# --------------------------------------------------------------------------- WebSocket / Socket.IO
class WsProtocolError(Exception):
    pass


def _recv_exact(conn, n):
    """Read exactly n bytes; ConnectionError on EOF, socket.timeout on timeout."""
    if n <= 0:
        return b''
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    while got < n:
        r = conn.recv_into(view[got:], n - got)
        if r == 0:
            raise ConnectionError('peer closed')
        got += r
    return bytes(buf)


def _unmask(payload, mask):
    n = len(payload)
    if not n:
        return b''
    key = int.from_bytes((mask * (n // 4 + 1))[:n], 'big')
    return (int.from_bytes(payload, 'big') ^ key).to_bytes(n, 'big')


class WsReader:
    """RFC 6455 frame reader: reassembles fragmented messages, passes control frames through."""

    def __init__(self, conn, prebuf=b''):
        self.conn = conn
        self._pre = bytearray(prebuf or b'')
        self._frag_op = None
        self._frag_parts = []
        self._frag_len = 0

    def _read(self, n):
        if n <= 0:
            return b''
        if self._pre:
            take = bytes(self._pre[:n])
            del self._pre[:len(take)]
            if len(take) == n:
                return take
            return take + _recv_exact(self.conn, n - len(take))
        return _recv_exact(self.conn, n)

    def recv(self):
        """Return (opcode, payload) of one complete data message or one control frame."""
        while True:
            h = self._read(2)
            b0, b1 = h[0], h[1]
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0f
            masked = bool(b1 & 0x80)
            ln = b1 & 0x7f
            if ln == 126:
                ln = struct.unpack('>H', self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack('>Q', self._read(8))[0]
            if ln > MAX_WS_FRAME:
                raise WsProtocolError('frame too large: %d' % ln)
            mask = self._read(4) if masked else None
            payload = self._read(ln) if ln else b''
            if mask:
                payload = _unmask(payload, mask)
            if opcode >= 8:
                # control frames may be interleaved between fragments; never touch fragment state
                return opcode, payload
            if opcode == 0:
                if self._frag_op is None:
                    raise WsProtocolError('unexpected continuation frame')
                self._frag_parts.append(payload)
                self._frag_len += len(payload)
                if self._frag_len > MAX_WS_FRAME:
                    raise WsProtocolError('message too large')
                if fin:
                    op, data = self._frag_op, b''.join(self._frag_parts)
                    self._frag_op = None
                    self._frag_parts = []
                    self._frag_len = 0
                    return op, data
                continue
            if opcode not in (1, 2):
                raise WsProtocolError('unknown opcode %d' % opcode)
            if not fin:
                self._frag_op = opcode
                self._frag_parts = [payload]
                self._frag_len = len(payload)
                if self._frag_len > MAX_WS_FRAME:
                    raise WsProtocolError('message too large')
                continue
            return opcode, payload


def ws_recv(conn):
    """Compatibility helper: read one message from a fresh reader."""
    try:
        return WsReader(conn).recv()
    except (ConnectionError, OSError):
        return None, None


def ws_send(conn, payload, opcode=1):
    if isinstance(payload, str):
        payload = payload.encode('utf-8')
    hdr = bytes([0x80 | opcode])
    n = len(payload)
    if n < 126:
        hdr += bytes([n])
    elif n < 65536:
        hdr += bytes([126]) + struct.pack('>H', n)
    else:
        hdr += bytes([127]) + struct.pack('>Q', n)
    conn.sendall(hdr + payload)


_STREAMER_CAP = json.dumps({
    'control_id': '',
    'device_capability': {
        'display_info': [{'id': 0, 'fps': 165, 'type': 0, 'hdr': 2}],
        'video_codec_capability': [
            {'video_codec': 1, 'width': 3840, 'height': 2160, 'chroma_sampling': 3,
             'bit_depth': 10, 'codec_impl': 35},
            {'video_codec': 1, 'width': 2560, 'height': 1440, 'chroma_sampling': 3,
             'bit_depth': 10, 'codec_impl': 35},
            {'video_codec': 1, 'width': 1920, 'height': 1080, 'chroma_sampling': 3,
             'bit_depth': 10, 'codec_impl': 35},
        ],
        'ice_id': 'ice-1',
    },
})


def make_room_info():
    return {
        'ec': 0,
        'publisher': {
            'client_id': 'ca86ce1d-ae81-4797-889e-d734ff1c6c6e',
            'streamer_data': '{}',
            'app_control_id': '',
        },
        'subscribers': [
            {'client_id': 'clientId00000001', 'app_control_id': '', 'controller_platform': 0},
        ],
        'iceServers': [{'urls': ['stun:stun.l.google.com:19302']}],
        'reconnect_buffer': 0,
        'force_relay': False,
        'force_auto_switch_pkt_loss': False,
        'force_auto_switch_latency': False,
        'possible_auto_switch_pkt_loss': False,
        'possible_auto_switch_latency': False,
        'possible_auto_switch_min_latency': False,
        'auto_switch_network': False,
        'relay_ins_type': 0,
        'publisher_country': '', 'publisher_province': '', 'publisher_city': '',
        'publisher_isp': '', 'publisher_relay_isp': '',
        'subscriber_country': '', 'subscriber_province': '', 'subscriber_city': '',
        'subscriber_isp': '', 'subscriber_relay_isp': '',
    }


CONNS = {}
HOST_BUF = []
LAST_CTL = {'ts': 0.0}
_STATE = threading.RLock()


def _latest_hosts(exclude_sid=None, only_one=True):
    with _STATE:
        hs = [m for m in CONNS.values()
              if m.get('is_host') and m['sid'] != exclude_sid]
    hs.sort(key=lambda m: m.get('opened', 0), reverse=True)
    return hs[:1] if only_one else hs


def handle_ws(conn, addr, tls=False):
    sid = 'sid_' + base64.b16encode(os.urandom(8)).decode()
    stop_evt = threading.Event()
    try:
        conn.settimeout(WS_HANDSHAKE_TIMEOUT)
        data = b''
        while b'\r\n\r\n' not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
            if len(data) > 65536:
                return
        head_b, _, extra = data.partition(b'\r\n\r\n')
        head = head_b.decode('latin1')
        headers = {}
        for line in head.split('\r\n')[1:]:
            if ':' in line:
                k, v = line.split(':', 1)
                headers[k.strip().lower()] = v.strip()
        key = headers.get('sec-websocket-key')
        if not key:
            log_ws({'ts': time.time(), 'event': 'no_ws_key', 'addr': str(addr),
                    'head': head[:400]})
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        conn.sendall(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                      'Connection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + '\r\n\r\n').encode())
        conn.settimeout(WS_IDLE_TIMEOUT)
        log_ws({'ts': time.time(), 'event': 'open', 'sid': sid,
                'addr': str(addr), 'tls': tls,
                'path': head.split('\r\n')[0],
                'headers': {k: v[:200] for k, v in headers.items()}})
        send_lock = threading.Lock()

        def wsend(_data, _opcode=1):
            with send_lock:
                ws_send(conn, _data, _opcode)

        _ver = headers.get('streamer_version', '')
        conn_meta = {'sid': sid, 'wsend': wsend, 'is_host': _ver.startswith('V5'),
                     'version': _ver, 'room_done': False, 'opened': time.time(),
                     'conn': conn}
        with _STATE:
            CONNS[sid] = conn_meta
            last_ctl = LAST_CTL['ts']
        if conn_meta['is_host'] and last_ctl and time.time() - last_ctl < 600:
            with _STATE:
                victims = [m for m in CONNS.values()
                           if not m.get('is_host') and m['sid'] != sid]
            for _m in victims:
                try:
                    _c = _m.get('conn')
                    if _c is not None:
                        _c.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
            log_ws({'ts': time.time(), 'event': 'host_reconnect_nudge', 'sid': sid})

        ws_send(conn, '0' + json.dumps({'sid': sid, 'upgrades': [], 'pingInterval': 25000,
                                        'pingTimeout': 20000, 'maxPayload': 1000000}))

        def ping_loop():
            while not stop_evt.wait(25.0):
                try:
                    wsend('2')
                    log_ws({'ts': time.time(), 'sid': sid, 'dir': 'out', 'text': '2'})
                except Exception:
                    break

        threading.Thread(target=ping_loop, daemon=True).start()
        reader = WsReader(conn, extra)
        pending_targets = []
        pending_bc = None
        buf_bin_left = 0
        while True:
            try:
                opcode, payload = reader.recv()
            except (TimeoutError, socket.timeout):
                log_ws({'ts': time.time(), 'sid': sid, 'event': 'idle_timeout'})
                break
            except (ConnectionError, WsProtocolError, OSError) as e:
                log_ws({'ts': time.time(), 'sid': sid, 'event': 'ws_closed', 'reason': repr(e)})
                break
            if opcode == 8:
                break
            if opcode == 9:  # ping
                try:
                    wsend(payload, 10)
                except Exception:
                    break
                continue
            if opcode == 10:
                continue
            if opcode == 2:  # binary message (already reassembled by WsReader)
                if buf_bin_left > 0:
                    with _STATE:
                        HOST_BUF.append(('bin', payload))
                    buf_bin_left -= 1
                    continue
                if pending_bc is not None:
                    for _m in pending_bc['targets']:
                        try:
                            _m['wsend'](pending_bc['text'])
                            _m['wsend'](payload, 2)
                            log_ws({'ts': time.time(), 'sid': _m['sid'], 'dir': 'out',
                                    'text': pending_bc['text'][:500]})
                            log_ws({'ts': time.time(), 'sid': _m['sid'], 'dir': 'out', 'opcode': 2,
                                    'len': len(payload)})
                        except Exception:
                            pass
                    if pending_bc.get('buffer'):
                        with _STATE:
                            HOST_BUF.append(('text', pending_bc['text']))
                            HOST_BUF.append(('bin', payload))
                    pending_bc = None
                for _m in pending_targets:
                    try:
                        _m['wsend'](payload, 2)
                        log_ws({'ts': time.time(), 'sid': _m['sid'], 'dir': 'out', 'opcode': 2,
                                'len': len(payload)})
                    except Exception:
                        pass
                continue
            text = payload.decode('utf-8', 'ignore')
            log_ws({'ts': time.time(), 'sid': sid, 'dir': 'in', 'opcode': opcode,
                    'text': text[:2000]})
            if text.startswith('2'):
                wsend('3')
                continue
            if text.startswith('40'):
                wsend('40' + json.dumps({'sid': sid}))
                log_ws({'ts': time.time(), 'sid': sid, 'dir': 'out', 'text': '40'})
                continue
            if text == '41':
                break
            if not (text.startswith('42') or text.startswith('45')):
                continue
            is_bin = text.startswith('45')
            rest = text[2:]
            nattach = 0
            if is_bin:
                _num, _, rest = rest.partition('-')
                nattach = int(_num) if _num.isdigit() else 0
            ack_id = ''
            while rest[:1].isdigit():
                ack_id += rest[0]
                rest = rest[1:]
            try:
                arr = json.loads(rest)
            except Exception:
                arr = []
            ev = arr[0] if isinstance(arr, list) and arr else ''
            pending_targets = []
            if ev == 'room_info':
                if ack_id:
                    reply = '43' + ack_id + json.dumps([make_room_info()])
                    wsend(reply)
                    log_ws({'ts': time.time(), 'sid': sid, 'dir': 'out', 'text': reply})
                conn_meta['room_done'] = True
                conn_meta['room_done_ts'] = time.time()
                if conn_meta.get('is_host'):
                    with _STATE:
                        buffered = list(HOST_BUF)
                        HOST_BUF.clear()
                    for _kind, _data in buffered:
                        try:
                            if _kind == 'text':
                                wsend(_data)
                                log_ws({'ts': time.time(), 'sid': sid, 'dir': 'out',
                                        'text': _data[:2000]})
                            else:
                                wsend(_data, 2)
                                log_ws({'ts': time.time(), 'sid': sid, 'dir': 'out', 'opcode': 2,
                                        'len': len(_data)})
                        except Exception:
                            pass
                else:
                    _bc = '42["be-controlled",' + json.dumps(
                        {'capture_type': 4, 'ice_id': 'ice-1',
                         'client_id': 'clientId00000001'}) + ']'
                    for _m in _latest_hosts(exclude_sid=sid, only_one=False):
                        try:
                            _m['wsend'](_bc)
                            log_ws({'ts': time.time(), 'sid': _m['sid'], 'dir': 'out', 'text': _bc})
                        except Exception:
                            pass
                continue
            if ev == 'refresh_reconnect_key':
                if ack_id:
                    reply = '43' + ack_id + json.dumps(
                        ['success', {'reconnect_key': 'mockkey_' + base64.b16encode(os.urandom(8)).decode()}])
                    wsend(reply)
                    log_ws({'ts': time.time(), 'sid': sid, 'dir': 'out', 'text': reply})
                continue
            if ev == 'update_geo_ip':
                continue
            if ev == 'control' and not conn_meta['is_host']:
                with _STATE:
                    LAST_CTL['ts'] = time.time()
                _ac = arr[1] if len(arr) > 1 and isinstance(arr[1], dict) else {}
                _res = {'client_id': 'clientId00000001', 'ice_id': 'ice-1',
                        'app_control_id': _ac.get('app_control_id', ''),
                        'code': 0, 'msg': 'ok', 'iceServers': [],
                        'controller_platform': 2, 'streamer_data': '{}',
                        'force_relay': False, 'auto_switch_network': False, 'relay_ins_type': 0,
                        'force_auto_switch_pkt_loss': 0, 'force_auto_switch_latency': 0,
                        'possible_auto_switch_pkt_loss': 0, 'possible_auto_switch_latency': 0}
                if ack_id:
                    reply = '43' + ack_id + json.dumps(['success', _res])
                    wsend(reply)
                    log_ws({'ts': time.time(), 'sid': sid, 'dir': 'out', 'text': reply})
                _hosts = _latest_hosts(exclude_sid=sid, only_one=True)
                _bc = {'capture_type': 4, 'ice_id': 'ice-1',
                       'client_id': 'clientId00000001',
                       'app_control_id': _ac.get('app_control_id', ''),
                       'streamer_data': _ac.get('streamer_data', ''),
                       'app_data': {'_placeholder': True, 'num': 0},
                       'controller_platform': 2}
                for _k in ('geo_exit_ip', 'geo_timezone'):
                    if _k in _ac:
                        _bc[_k] = _ac[_k]
                if not _hosts:
                    with _STATE:
                        HOST_BUF.clear()
                pending_bc = {'targets': _hosts,
                              'buffer': not _hosts,
                              'text': '451-["be-controlled",' + json.dumps(_bc) + ']'}
                continue
            # relay other events to the opposite role
            if ev == 'soac' and isinstance(arr[1], dict) and \
                    isinstance(arr[1].get('data'), dict) and arr[1]['data'].get('type') == 'guard':
                continue
            if ev == 'leave' and not conn_meta.get('is_host'):
                continue
            with _STATE:
                _cands = [m for m in CONNS.values()
                          if m['sid'] != sid
                          and (m.get('is_host') != conn_meta.get('is_host'))]
            _cands.sort(key=lambda m: m.get('opened', 0), reverse=True)
            _targets = _cands[:1]
            if not _targets and not conn_meta.get('is_host'):
                with _STATE:
                    HOST_BUF.append(('text', text))
                if nattach > 0:
                    buf_bin_left = nattach
            for _m in _targets:
                try:
                    _m['wsend'](text)
                    log_ws({'ts': time.time(), 'sid': _m['sid'], 'dir': 'out', 'text': text[:2000]})
                except Exception:
                    pass
            if nattach > 0:
                pending_targets = _targets
            if ack_id:
                reply = '43' + ack_id + json.dumps(['success'])
                wsend(reply)
                log_ws({'ts': time.time(), 'sid': sid, 'dir': 'out', 'text': reply})
        stop_evt.set()
        log_ws({'ts': time.time(), 'sid': sid, 'event': 'close'})
    except Exception as e:
        log_ws({'ts': time.time(), 'event': 'error', 'error': repr(e)})
    finally:
        stop_evt.set()
        try:
            with _STATE:
                CONNS.pop(sid, None)
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


def make_ws_listener(port, host='0.0.0.0'):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, port))
    s.listen(128)
    return s


def _ws_conn_thread(c, addr, ctx, tls):
    try:
        if ctx is not None:
            c.settimeout(WS_HANDSHAKE_TIMEOUT)
            c = ctx.wrap_socket(c, server_side=True)
        handle_ws(c, addr, tls)
    except Exception as e:
        log_ws({'ts': time.time(), 'event': 'tls_error', 'reason': repr(e)})
        try:
            c.close()
        except Exception:
            pass


def _accept_ws_loop(s, ctx=None):
    tls = ctx is not None
    while True:
        try:
            c, addr = s.accept()
        except OSError:
            time.sleep(0.1)
            continue
        try:
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        log_ws({'ts': time.time(), 'event': 'accept', 'addr': str(addr), 'tls': tls})
        threading.Thread(target=_ws_conn_thread, args=(c, addr, ctx, tls),
                         name='ws-conn', daemon=True).start()


def serve_ws(port, ctx=None):
    s = make_ws_listener(port)
    print('ws listening on', port, 'tls', bool(ctx), flush=True)
    _accept_ws_loop(s, ctx)


# --------------------------------------------------------------------------- TCP helpers / mux
def _pipe_sockets(a, b):
    """Pump a -> b. Half-closes b on clean EOF; tears both sides down on hard errors."""
    ok = True
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except Exception:
        ok = False
    try:
        b.shutdown(socket.SHUT_WR)
    except Exception:
        pass
    if not ok:
        for s in (a, b):
            try:
                s.close()
            except Exception:
                pass


def _bridge(a, b):
    """Full-duplex relay with half-close semantics; both sockets are closed at the end."""
    for s in (a, b):
        try:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
    t = threading.Thread(target=_pipe_sockets, args=(a, b), daemon=True)
    t.start()
    _pipe_sockets(b, a)
    t.join()
    for s in (a, b):
        try:
            s.close()
        except Exception:
            pass


def _clash_home_yaml():
    for p in (os.path.join(HERE, 'clash-home.yaml'),
              os.path.join(BASE, 'docs', 'clash-home.example.yaml')):
        try:
            with open(p, 'rb') as f:
                return f.read()
        except OSError:
            continue
    return b''


def _mux_handle(c, addr, api_port, ws_port):
    try:
        try:
            peek = c.recv(4096, socket.MSG_PEEK)
        except Exception:
            peek = b''
        if not peek:
            return
        try:
            _first = peek.split(b'\r\n', 1)[0].decode('latin1', 'ignore')
            _parts = _first.split(' ')
            _path = _parts[1] if len(_parts) > 1 else '/'
        except Exception:
            _path = '/'
        if _path.startswith('/clash-home.yaml'):
            _yd = _clash_home_yaml()
            _hh = ('HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n'
                   'Content-Length: %d\r\nConnection: close\r\n\r\n' % len(_yd)).encode()
            try:
                c.sendall(_hh + _yd)
                try:
                    c.shutdown(socket.SHUT_WR)
                except Exception:
                    pass
                time.sleep(0.2)
            except Exception:
                pass
            return
        if _path.startswith('/vless-ws'):
            try:
                _raw = socket.create_connection(('127.0.0.1', XRAY_PORT), timeout=10)
                _tctx = ssl.create_default_context()
                _tctx.check_hostname = False
                _tctx.verify_mode = ssl.CERT_NONE
                _u = _tctx.wrap_socket(_raw, server_hostname='signal.example.com')
            except Exception:
                return
            _bridge(c, _u)
            return
        if b'sec-websocket-key' in peek.lower():
            try:
                c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            handle_ws(c, addr, False)
            return
        try:
            u = socket.create_connection(('127.0.0.1', api_port), timeout=10)
        except Exception:
            return
        _bridge(c, u)
    finally:
        try:
            c.close()
        except Exception:
            pass


def serve_mux(port, api_port, ws_port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(('0.0.0.0', port))
    s.listen(64)
    _serve_mux_sock(s, api_port, ws_port)


# --------------------------------------------------------------------------- startup
def _fail(msg):
    print('ERROR: ' + msg, flush=True)
    sys.exit(1)


def main():
    missing = [p for p in (CERT, KEY) if not os.path.exists(p)]
    if missing:
        _fail('missing TLS files: %s\n  run "python make_cert.py" first (or provide your own '
              'server_cert.pem / server_key.pem next to this script)' % ', '.join(missing))
    api_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        api_ctx.load_cert_chain(CERT, KEY)
    except Exception as e:
        _fail('cannot load cert/key (%s / %s): %r' % (CERT, KEY, e))

    try:
        httpd = TlsThreadingHTTPServer(('0.0.0.0', API_PORT), ApiHandler, api_ctx,
                                       handshake_timeout=WS_HANDSHAKE_TIMEOUT)
    except OSError as e:
        _fail('cannot bind HTTPS API on port %d: %s (port in use?)' % (API_PORT, e))
    threading.Thread(target=httpd.serve_forever, name='api-https', daemon=True).start()

    plain_host = os.environ.get('UUYC_PLAIN_API_HOST', '127.0.0.1')
    try:
        _plain = TlsThreadingHTTPServer((plain_host, PLAIN_API_PORT), ApiHandler, None)
    except OSError as e:
        _fail('cannot bind plain API on %s:%d: %s' % (plain_host, PLAIN_API_PORT, e))
    threading.Thread(target=_plain.serve_forever, name='api-plain', daemon=True).start()

    try:
        _ws_sock = make_ws_listener(WS_PORT)
    except OSError as e:
        _fail('cannot bind WS signaling on port %d: %s' % (WS_PORT, e))
    threading.Thread(target=_accept_ws_loop, args=(_ws_sock, None), name='ws', daemon=True).start()

    try:
        _wss_sock = make_ws_listener(WSS_PORT)
    except OSError as e:
        _fail('cannot bind WSS signaling on port %d: %s' % (WSS_PORT, e))
    threading.Thread(target=_accept_ws_loop, args=(_wss_sock, api_ctx), name='wss',
                     daemon=True).start()

    try:
        _mux_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        _mux_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _mux_sock.bind(('0.0.0.0', MUX_PORT))
        _mux_sock.listen(64)
    except OSError as e:
        _fail('cannot bind mux on port %d: %s' % (MUX_PORT, e))
    threading.Thread(target=_serve_mux_sock, args=(_mux_sock, _plain.server_address[1], WS_PORT),
                     name='mux', daemon=True).start()

    print('== UUYC mock server ==', flush=True)
    print('  HTTPS API  : https://0.0.0.0:%d' % API_PORT, flush=True)
    print('  plain API  : http://%s:%d' % (plain_host, _plain.server_address[1]), flush=True)
    print('  WS / WSS   : ws://0.0.0.0:%d  wss://0.0.0.0:%d' % (WS_PORT, WSS_PORT), flush=True)
    print('  mux        : http://0.0.0.0:%d  (signal=%s)' % (MUX_PORT, SIGNAL_URL), flush=True)
    print('  unlock     : fps=%s bitrate=%d quality=%s expire_days=%d' %
          (FPS_LIST, MAX_BITRATE, QUALITIES, EXPIRE_DAYS), flush=True)
    print('  signed     : %s  entitlements=%s' %
          (sorted(SIGNED.keys()), 'unlocked-opt-in' if UNLOCK_SIGNED_ENTITLEMENTS
           else ('signed-replay' if ENTITLEMENTS is not None else 'none')), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print('bye', flush=True)


def _serve_mux_sock(s, api_port, ws_port):
    print('mux listening', s.getsockname()[1], 'api', api_port, 'ws', ws_port, flush=True)
    while True:
        c, addr = s.accept()
        threading.Thread(target=_mux_handle, args=(c, addr, api_port, ws_port),
                         daemon=True).start()


if __name__ == '__main__':
    main()
