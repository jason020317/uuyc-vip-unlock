"""Tests for the UUYC mock server. Stdlib only: python -m unittest discover -s tests -v

Run from the server/ directory (or pass the path to this file).
"""
import base64
import http.client
import json
import os
import shutil
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

import make_cert  # noqa: E402
import netutil  # noqa: E402
import uuyc_server as srv  # noqa: E402


# --------------------------------------------------------------------------- helpers
def _http_request(port, method, path, body=None, headers=None, timeout=10):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {}
        for k, v in resp.getheaders():
            hdrs.setdefault(k.lower(), v)
        return resp.status, hdrs, data
    finally:
        conn.close()


def _ws_client_frame(payload, opcode=1, fin=True, mask=b'\x11\x22\x33\x44'):
    if isinstance(payload, str):
        payload = payload.encode('utf-8')
    b0 = (0x80 if fin else 0) | opcode
    n = len(payload)
    hdr = bytes([b0])
    if n < 126:
        hdr += bytes([0x80 | n])
    elif n < 65536:
        hdr += bytes([0x80 | 126]) + struct.pack('>H', n)
    else:
        hdr += bytes([0x80 | 127]) + struct.pack('>Q', n)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return hdr + mask + masked


class WsClient:
    """Minimal WebSocket client for tests (masked frames out, framed reads in)."""

    def __init__(self, port, headers=None, timeout=5):
        self.sock = socket.create_connection(('127.0.0.1', port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        lines = ['GET /socket.io/?transport=websocket&EIO=4 HTTP/1.1',
                 'Host: 127.0.0.1:%d' % port,
                 'Upgrade: websocket',
                 'Connection: Upgrade',
                 'Sec-WebSocket-Key: ' + key,
                 'Sec-WebSocket-Version: 13']
        for k, v in (headers or {}).items():
            lines.append('%s: %s' % (k, v))
        self.sock.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode())
        buf = b''
        while b'\r\n\r\n' not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError('closed during handshake')
            buf += chunk
        head, _, rest = buf.partition(b'\r\n\r\n')
        if not head.startswith(b'HTTP/1.1 101'):
            raise ConnectionError('handshake failed: %r' % head[:120])
        self.reader = srv.WsReader(self.sock, rest)

    def send_frame(self, payload, opcode=1, fin=True):
        self.sock.sendall(_ws_client_frame(payload, opcode=opcode, fin=fin))

    def send_text(self, text):
        self.send_frame(text, opcode=1)

    def recv(self, timeout=5):
        self.sock.settimeout(timeout)
        return self.reader.recv()

    def recv_text(self, timeout=5):
        while True:
            op, payload = self.recv(timeout)
            if op == 9:  # server ping -> pong
                self.send_frame(payload, opcode=10)
                continue
            if op == 10:
                continue
            if op == 2:
                return payload
            return payload.decode('utf-8', 'ignore')

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- unit: unlock
class UnlockUnit(unittest.TestCase):
    def _sample(self):
        return {
            'version': 1,
            'expired_at': 100,
            'features': {
                'screen_quality': {'periods': [{'end_time': None, 'limit': {'quality': ['general']}}]},
                'screen_refresh_rate': {'periods': [{'end_time': None, 'limit': {'fps': [30]}}]},
                'screen_hdr': {'periods': [{'end_time': None, 'limit': {'enable': False}}]},
                'screen_custom_bitrate': {'periods': [{'end_time': None, 'limit': {'max_bitrate': 8000000}}]},
                'file_transport': {'periods': [{'end_time': 1, 'limit': {'max_total_speed': 4000000}}]},
                'port_mapping': {'periods': [{'end_time': None, 'limit': {'max_total_speed': 64000000}}]},
                'clipboard_file_transport': {'periods': [{'end_time': None, 'limit': {'max_total_speed': 1600000}}]},
                'screensaver': {'periods': [{'end_time': None,
                                             'limit': {'allow_custom': False, 'preset_ids': ['0']}}]},
                'brand_new_feature': {'periods': [{'end_time': 5, 'limit': {'enable': False}}]},
            },
        }

    def test_unlock_all_limits(self):
        data = self._sample()
        now = 1_800_000_000
        srv.unlock_data(data, now=now)
        feats = data['features']
        self.assertEqual(feats['screen_quality']['periods'][0]['limit']['quality'],
                         ['fast', 'general', 'hd', 'bluray', 'auto', 'custom'])
        self.assertEqual(feats['screen_refresh_rate']['periods'][0]['limit']['fps'], [30, 60, 90, 144])
        self.assertTrue(feats['screen_hdr']['periods'][0]['limit']['enable'])
        self.assertEqual(feats['screen_custom_bitrate']['periods'][0]['limit']['max_bitrate'], 100_000_000)
        self.assertEqual(feats['file_transport']['periods'][0]['limit']['max_total_speed'], 100_000_000)
        self.assertEqual(feats['port_mapping']['periods'][0]['limit']['max_total_speed'], 1_000_000_000)
        self.assertEqual(feats['clipboard_file_transport']['periods'][0]['limit']['max_total_speed'],
                         100_000_000)
        self.assertTrue(feats['screensaver']['periods'][0]['limit']['allow_custom'])
        self.assertEqual(feats['screensaver']['periods'][0]['limit']['preset_ids'], ['0'])
        # data-driven: unknown future feature with enable=false is unlocked too
        self.assertTrue(feats['brand_new_feature']['periods'][0]['limit']['enable'])
        self.assertEqual(data['expired_at'], now + 365 * 86400)
        # dated grant period extended, null end_time untouched
        ttl = 365 * 86400
        self.assertEqual(feats['file_transport']['periods'][0]['end_time'], now + ttl)
        self.assertEqual(feats['brand_new_feature']['periods'][0]['end_time'], now + ttl)
        self.assertIsNone(feats['screen_hdr']['periods'][0]['end_time'])

    def test_unlock_never_lowers_values(self):
        data = {'features': {'x': {'periods': [{'limit': {'max_bitrate': 900_000_000,
                                                           'max_total_speed': 100_000_000}}]}},
                'expired_at': 0}
        srv.unlock_data(data, now=1_800_000_000)
        lim = data['features']['x']['periods'][0]['limit']
        self.assertEqual(lim['max_bitrate'], 900_000_000)


class SignedLoaderUnit(unittest.TestCase):
    def test_repo_file_is_dict_and_loads(self):
        with open(os.path.join(SERVER_DIR, 'data', 'signed_responses.json'),
                  encoding='utf-8') as f:
            raw = json.load(f)
        self.assertIsInstance(raw['GET /api/v1/user/info'], dict)
        loaded = srv.load_signed(raw)
        self.assertIn('/api/v1/user/info', loaded)
        self.assertIn('/api/v1/member/entitlements', loaded)
        self.assertEqual(srv.SIGNED['/api/v1/member/entitlements']['body'],
                         raw['GET /api/v1/member/entitlements']['body'])

    def test_accepts_list_shape_and_skips_incomplete(self):
        raw = {
            'GET /api/v1/a?x=1': [{'ts': '1', 'nonce': 'n', 'sign': 's', 'body': '{}'}],
            'POST /api/v1/b': [{'ts': '1', 'sign': 's', 'body': '{}'}],  # no nonce
            'GET /api/v1/c': {'ts': '2', 'nonce': 'm', 'sign': 'q', 'body': 'x'},
            'GET /api/v1/d': [],
        }
        loaded = srv.load_signed(raw)
        self.assertEqual(sorted(loaded), ['/api/v1/a', '/api/v1/c'])
        self.assertEqual(loaded['/api/v1/a']['body'], '{}')


# --------------------------------------------------------------------------- unit: WS frames
class WsFrameUnit(unittest.TestCase):
    def _pair(self):
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return a, b

    def test_masked_text_and_large_binary(self):
        a, b = self._pair()
        reader = srv.WsReader(b)
        a.sendall(_ws_client_frame('42["hi"]'))
        self.assertEqual(reader.recv(), (1, b'42["hi"]'))
        blob = os.urandom(200_000)
        frame = _ws_client_frame(blob, opcode=2)
        a.sendall(frame)
        op, payload = reader.recv()
        self.assertEqual(op, 2)
        self.assertEqual(payload, blob)

    def test_fragmented_message_with_interleaved_ping(self):
        a, b = self._pair()
        reader = srv.WsReader(b)
        a.sendall(_ws_client_frame('42["so', opcode=1, fin=False))
        a.sendall(_ws_client_frame(b'ping', opcode=9, fin=True))
        a.sendall(_ws_client_frame('ac",{"type":"offer"}]', opcode=0, fin=True))
        self.assertEqual(reader.recv(), (9, b'ping'))
        self.assertEqual(reader.recv(), (1, b'42["soac",{"type":"offer"}]'))

    def test_prebuffer_from_handshake(self):
        a, b = self._pair()
        frame = _ws_client_frame('43')
        reader = srv.WsReader(b, prebuf=frame[:3])
        a.sendall(frame[3:])
        self.assertEqual(reader.recv(), (1, b'43'))

    def test_oversized_frame_rejected(self):
        a, b = self._pair()
        reader = srv.WsReader(b)
        with mock.patch.object(srv, 'MAX_WS_FRAME', 16):
            a.sendall(_ws_client_frame(b'x' * 32))
            with self.assertRaises(srv.WsProtocolError):
                reader.recv()

    def test_ws_send_header(self):
        a, b = self._pair()
        srv.ws_send(a, 'hello')
        self.assertEqual(b.recv(7), b'\x81\x05hello')


# --------------------------------------------------------------------------- unit: netutil
class NetutilBridgeUnit(unittest.TestCase):
    def test_half_close_does_not_truncate_reverse_direction(self):
        up_ls = netutil.listen('127.0.0.1', 0, backlog=4)
        relay_ls = netutil.listen('127.0.0.1', 0, backlog=4)
        self.addCleanup(up_ls.close)
        self.addCleanup(relay_ls.close)
        up_port = up_ls.getsockname()[1]
        relay_port = relay_ls.getsockname()[1]
        result = {}

        def upstream():
            conn, _ = up_ls.accept()
            got = b''
            while True:
                d = conn.recv(4096)
                if not d:
                    break
                got += d
            result['upstream_got'] = got
            conn.sendall(b'PONG-after-EOF')
            conn.shutdown(socket.SHUT_WR)
            conn.close()

        threading.Thread(target=upstream, daemon=True).start()

        def relay():
            c, _ = relay_ls.accept()
            u = netutil.connect('127.0.0.1', up_port, timeout=5)
            netutil.bridge(c, u)

        threading.Thread(target=relay, daemon=True).start()

        cli = socket.create_connection(('127.0.0.1', relay_port), timeout=5)
        cli.sendall(b'PING')
        cli.shutdown(socket.SHUT_WR)
        reply = b''
        while True:
            d = cli.recv(4096)
            if not d:
                break
            reply += d
        cli.close()
        self.assertEqual(reply, b'PONG-after-EOF')
        self.assertEqual(result.get('upstream_got'), b'PING')


# --------------------------------------------------------------------------- HTTP E2E (plain)
class ApiE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = srv.TlsThreadingHTTPServer(('127.0.0.1', 0), srv.ApiHandler, None)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _json(self, method, path, body=None, headers=None):
        status, hdrs, data = _http_request(self.port, method, path, body=body, headers=headers)
        return status, hdrs, json.loads(data.decode('utf-8'))

    def test_preferences_phone_unlocked(self):
        status, _, obj = self._json('GET', '/api/v1/device/androidDevice001/preferences',
                                    headers={'X-Param-PLAT': '2'})
        self.assertEqual(status, 200)
        feats = obj['data']['features']
        self.assertEqual(feats['screen_refresh_rate']['periods'][0]['limit']['fps'], [30, 60, 90, 144])
        self.assertIn('bluray', feats['screen_quality']['periods'][0]['limit']['quality'])
        self.assertTrue(feats['screen_true_color']['periods'][0]['limit']['enable'])
        self.assertTrue(feats['screen_hdr']['periods'][0]['limit']['enable'])
        self.assertEqual(feats['screen_custom_bitrate']['periods'][0]['limit']['max_bitrate'], 100_000_000)
        self.assertEqual(feats['file_transport']['periods'][0]['limit']['max_total_speed'], 100_000_000)
        self.assertEqual(feats['port_mapping']['periods'][0]['limit']['max_total_speed'], 1_000_000_000)
        self.assertGreater(obj['data']['expired_at'], time.time() + 300 * 86400)
        # every boolean feature unlocked
        for name, feat in feats.items():
            for per in feat['periods']:
                lim = per.get('limit') or {}
                if 'enable' in lim:
                    self.assertTrue(lim['enable'], name)
                if lim.get('end_time'):
                    pass

    def test_preferences_generic_path_unlocked(self):
        status, _, obj = self._json('GET', '/api/v1/device/preferences')
        self.assertEqual(status, 200)
        self.assertIn('features', obj['data'])

    def test_pc_device_level_preferences_keep_tools_and_unlock(self):
        status, _, obj = self._json('GET', '/api/v1/device/windowsDevice001/preferences',
                                    headers={'X-Param-PLAT': '1'})
        self.assertEqual(status, 200)
        dp = obj['data']['device_preferences']
        self.assertEqual(dp['device_id'], 'windowsDevice001')
        self.assertIn('file_transfer', dp['tools']['sequence'])
        # membership features additively merged
        self.assertEqual(obj['data']['features']['screen_refresh_rate']['periods'][0]['limit']['fps'],
                         [30, 60, 90, 144])

    def test_pc_device_prefs_opt_out(self):
        with mock.patch.object(srv, 'PC_DEVICE_PREFS', False):
            status, _, obj = self._json('GET', '/api/v1/device/windowsDevice001/preferences',
                                        headers={'X-Param-PLAT': '1'})
        self.assertEqual(status, 200)
        self.assertIn('features', obj['data'])

    def test_signed_replay_for_pc(self):
        sig = srv.SIGNED['/api/v1/member/entitlements']
        status, hdrs, data = _http_request(self.port, 'GET', '/api/v1/member/entitlements',
                                           headers={'X-Param-PLAT': '1'})
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get('x-param-sign'), sig['sign'])
        self.assertEqual(hdrs.get('x-param-nonce'), sig['nonce'])
        self.assertEqual(hdrs.get('x-param-ts'), sig['ts'])
        self.assertEqual(data.decode('utf-8'), sig['body'])

        sig2 = srv.SIGNED['/api/v1/user/info']
        status, hdrs, data = _http_request(self.port, 'GET', '/api/v1/user/info',
                                           headers={'X-Param-PLAT': '1'})
        self.assertEqual(hdrs.get('x-param-sign'), sig2['sign'])
        self.assertEqual(data.decode('utf-8'), sig2['body'])

    def test_phone_entitlements_keeps_capture_shape(self):
        replay = srv.resp_map[('GET', '/api/v1/member/entitlements')][1]
        status, hdrs, data = _http_request(self.port, 'GET', '/api/v1/member/entitlements',
                                           headers={'X-Param-PLAT': '2'})
        self.assertEqual(status, 200)
        self.assertNotIn('x-param-sign', hdrs)
        self.assertEqual(data.decode('utf-8'), replay)
        self.assertIn('android_perf_config', json.loads(data)['data'])

    def test_pc_entitlements_unlock_opt_in(self):
        with mock.patch.object(srv, 'UNLOCK_SIGNED_ENTITLEMENTS', True):
            status, hdrs, data = _http_request(self.port, 'GET', '/api/v1/member/entitlements',
                                               headers={'X-Param-PLAT': '1'})
        self.assertEqual(status, 200)
        self.assertNotIn('x-param-sign', hdrs)
        feats = json.loads(data)['data']['features']
        self.assertEqual(feats['screen_refresh_rate']['periods'][0]['limit']['fps'], [30, 60, 90, 144])
        self.assertTrue(feats['screen_hdr']['periods'][0]['limit']['enable'])

    def test_room_create_uses_full_template(self):
        status, _, obj = self._json('POST', '/api/v1/room/create', body='{}')
        self.assertEqual(status, 200)
        cfg = obj['data']
        self.assertEqual(cfg['signaling_server'], srv.SIGNAL_URL)
        self.assertEqual(cfg['signaling_list'], [srv.SIGNAL_URL])
        self.assertEqual(cfg['sni_required_signaling_list'], [srv.SIGNAL_URL])
        self.assertEqual(cfg['streamer_config'], '{}')
        self.assertTrue(cfg.get('token'))
        self.assertIn('ws_connect_timeout_ms', cfg)
        status, _, obj = self._json('POST', '/api/v1/guest/room/create', body='{}')
        self.assertEqual(obj['data']['signaling_server'], srv.SIGNAL_URL)

    def test_login_and_configures(self):
        status, _, obj = self._json('POST', '/api/v1/login/by_mobile', body='{"mobile":"1"}')
        self.assertEqual(status, 200)
        self.assertEqual(obj['data']['user_id'], srv.USER_ID)
        self.assertEqual(obj['data']['token'].count('.'), 2)
        body = json.dumps({'configures': [{'name': 'custom_bitrate_limit'}]})
        status, _, obj = self._json('POST', '/api/v1/tool/configures_with_version', body=body)
        self.assertEqual(status, 200)
        self.assertIn('custom_bitrate_limit', obj['data'])

    def test_unknown_path_and_cors(self):
        status, hdrs, obj = self._json('GET', '/api/v1/nope', headers={'Origin': 'https://x.test'})
        self.assertEqual(status, 200)
        self.assertEqual(obj['data'], {})
        self.assertEqual(hdrs.get('access-control-allow-origin'), 'https://x.test')
        self.assertEqual(hdrs.get('vary'), 'Origin')
        status, hdrs, _ = _http_request(self.port, 'OPTIONS', '/api/v1/user/info', headers={
            'Origin': 'https://x.test', 'Access-Control-Request-Headers': 'x-param-plat,x-param-ts'})
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get('access-control-allow-headers'), 'x-param-plat,x-param-ts')
        self.assertEqual(hdrs.get('access-control-allow-origin'), 'https://x.test')

    def test_oversized_body_rejected(self):
        s = socket.create_connection(('127.0.0.1', self.port), timeout=5)
        try:
            s.sendall(('POST /api/v1/user/info HTTP/1.1\r\nHost: x\r\n'
                       'Content-Length: 999999999\r\n\r\n').encode())
            data = b''
            while b'\r\n\r\n' not in data:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.assertIn(b'413', data.split(b'\r\n', 1)[0])
        finally:
            s.close()


# --------------------------------------------------------------------------- TLS E2E
class TlsE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='uuyc_cert_')
        make_cert.generate(out_dir=cls.tmp, force=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(os.path.join(cls.tmp, 'server_cert.pem'),
                            os.path.join(cls.tmp, 'server_key.pem'))
        cls.httpd = srv.TlsThreadingHTTPServer(('127.0.0.1', 0), srv.ApiHandler, ctx,
                                               handshake_timeout=2)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.cafile = os.path.join(cls.tmp, 'ca.pem')

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_https_with_trusted_ca(self):
        cctx = ssl.create_default_context(cafile=self.cafile)
        conn = http.client.HTTPSConnection('127.0.0.1', self.port, context=cctx, timeout=10)
        try:
            conn.request('GET', '/api/v1/device/windowsDevice001/preferences',
                         headers={'X-Param-PLAT': '2'})
            resp = conn.getresponse()
            obj = json.loads(resp.read())
            self.assertEqual(resp.status, 200)
            self.assertEqual(obj['data']['features']['screen_refresh_rate']['periods'][0]['limit']['fps'],
                             [30, 60, 90, 144])
        finally:
            conn.close()

    def test_stalled_handshake_does_not_block_other_clients(self):
        stall = socket.create_connection(('127.0.0.1', self.port), timeout=5)
        try:
            cctx = ssl.create_default_context(cafile=self.cafile)
            t0 = time.time()
            conn = http.client.HTTPSConnection('127.0.0.1', self.port, context=cctx, timeout=5)
            conn.request('GET', '/api/v1/device/preferences', headers={'X-Param-PLAT': '2'})
            resp = conn.getresponse()
            resp.read()
            elapsed = time.time() - t0
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertLess(elapsed, 4.0)
        finally:
            stall.close()


class MakeCertUnit(unittest.TestCase):
    def test_idempotent_and_extra_domain(self):
        from cryptography import x509
        tmp = tempfile.mkdtemp(prefix='uuyc_cert2_')
        try:
            self.assertTrue(make_cert.generate(out_dir=tmp, force=True,
                                               extra_domains=['signal.test'], days=30))
            self.assertFalse(make_cert.generate(out_dir=tmp, force=False))
            with open(os.path.join(tmp, 'server_cert.pem'), 'rb') as f:
                cert = x509.load_pem_x509_certificate(f.read())
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            names = san.get_values_for_type(x509.DNSName)
            self.assertIn('signal.test', names)
            self.assertIn('api.nrd.nie.163.com', names)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- WS E2E
class WsE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sock = srv.make_ws_listener(0, '127.0.0.1')
        cls.port = cls.sock.getsockname()[1]
        threading.Thread(target=srv._accept_ws_loop, args=(cls.sock, None), daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.sock.close()
        except OSError:
            pass

    def tearDown(self):
        deadline = time.time() + 3
        while time.time() < deadline and srv.CONNS:
            time.sleep(0.05)

    def _wait_empty(self, timeout=3):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not srv.CONNS:
                return True
            time.sleep(0.05)
        return not srv.CONNS

    def test_full_signaling_flow(self):
        host = WsClient(self.port, {'streamer_version': 'V5.0.0'})
        ctl = WsClient(self.port, {'streamer_version': 'V4.0.0'})
        try:
            self.assertTrue(host.recv_text().startswith('0{'))
            self.assertTrue(ctl.recv_text().startswith('0{'))
            host.send_text('40')
            self.assertIn('"sid"', host.recv_text())
            ctl.send_text('40')
            self.assertIn('"sid"', ctl.recv_text())

            # engine.io ping from client -> pong
            ctl.send_text('2')
            self.assertEqual(ctl.recv_text(), '3')

            # fragmented room_info request is reassembled before dispatch
            ctl.send_frame('421["room_', opcode=1, fin=False)
            ctl.send_frame('info"]', opcode=0, fin=True)
            ack = ctl.recv_text()
            self.assertTrue(ack.startswith('431'), ack[:40])
            ack_obj = json.loads(ack[3:])
            self.assertEqual(ack_obj[0]['ec'], 0)
            self.assertIn('publisher', ack_obj[0])
            # host receives be-controlled from room_info
            bc = host.recv_text()
            self.assertTrue(bc.startswith('42["be-controlled"'), bc[:60])

            # control with binary app_data attachment
            text = ('451-2["control",{"app_control_id":"ac1","streamer_data":"sd",'
                    '"app_data":{"_placeholder":true,"num":0}}]')
            ctl.send_text(text)
            ctl.send_frame(b'\x08\x01APPDATA', opcode=2)
            ctl_ack = ctl.recv_text()
            self.assertTrue(ctl_ack.startswith('432'), ctl_ack[:60])
            self.assertIn('"success"', ctl_ack)
            self.assertIn('"iceServers":[]', ctl_ack.replace(' ', ''))
            host_bc = host.recv_text()
            self.assertTrue(host_bc.startswith('451-["be-controlled"'), host_bc[:80])
            bc_obj = json.loads(host_bc[4:])
            self.assertEqual(bc_obj[1]['app_control_id'], 'ac1')
            self.assertEqual(bc_obj[1]['streamer_data'], 'sd')
            self.assertEqual(bc_obj[1]['controller_platform'], 2)
            op, bin_payload = host.recv()
            self.assertEqual(op, 2)
            self.assertEqual(bin_payload, b'\x08\x01APPDATA')

            # soac offer from host -> controller, answer reverse
            offer = '42["soac",{"client_id":"h","data":{"type":"offer","sdp":"v=0"}}]'
            host.send_text(offer)
            self.assertEqual(ctl.recv_text(), offer)
            answer = '42["soac",{"client_id":"c","data":{"type":"answer","sdp":"v=0"}}]'
            ctl.send_text(answer)
            self.assertEqual(host.recv_text(), answer)

            # guard is local-only: not relayed
            host.send_text('42["soac",{"data":{"type":"guard"}}]')
            ctl.sock.settimeout(0.4)
            with self.assertRaises((socket.timeout, TimeoutError)):
                ctl.reader.recv()

            # refresh_reconnect_key ack
            ctl.send_text('423["refresh_reconnect_key"]')
            ack = ctl.recv_text()
            self.assertTrue(ack.startswith('433'), ack[:40])
            self.assertIn('reconnect_key', ack)
        finally:
            host.close()
            ctl.close()
        self.assertTrue(self._wait_empty(), 'server did not clean up WS connections')

    def test_idle_timeout_reaps_dead_connection(self):
        old = srv.WS_IDLE_TIMEOUT
        srv.WS_IDLE_TIMEOUT = 0.6
        try:
            cli = WsClient(self.port, {'streamer_version': 'V4.0.0'})
            self.assertTrue(cli.recv_text().startswith('0{'))
            cli.sock.settimeout(4)
            data = cli.sock.recv(1)
            self.assertEqual(data, b'', 'server should close an idle connection')
            cli.close()
        finally:
            srv.WS_IDLE_TIMEOUT = old
        self.assertTrue(self._wait_empty())


# --------------------------------------------------------------------------- mux E2E
class MuxE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = srv.TlsThreadingHTTPServer(('127.0.0.1', 0), srv.ApiHandler, None)
        cls.api_port = cls.api.server_address[1]
        threading.Thread(target=cls.api.serve_forever, daemon=True).start()
        cls.mux = netutil.listen('127.0.0.1', 0, backlog=16)
        cls.mux_port = cls.mux.getsockname()[1]
        threading.Thread(target=cls._accept, daemon=True).start()

    @classmethod
    def _accept(cls):
        while True:
            try:
                c, a = cls.mux.accept()
            except OSError:
                break
            threading.Thread(target=srv._mux_handle, args=(c, a, cls.api_port, srv.WS_PORT),
                             daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.mux.close()
        except OSError:
            pass
        cls.api.shutdown()
        cls.api.server_close()

    def _http(self, path, extra=''):
        s = socket.create_connection(('127.0.0.1', self.mux_port), timeout=5)
        try:
            s.sendall(('GET %s HTTP/1.1\r\nHost: x\r\n%sConnection: close\r\n\r\n'
                       % (path, extra)).encode())
            data = b''
            while True:
                d = s.recv(65536)
                if not d:
                    break
                data += d
            return data
        finally:
            s.close()

    def test_clash_home_yaml(self):
        data = self._http('/clash-home.yaml')
        self.assertIn(b'404', data.split(b'\r\n', 1)[0])
        self.assertNotIn(b'proxies:', data)

    def test_plain_http_api_through_mux(self):
        data = self._http('/api/v1/device/preferences', 'X-Param-PLAT: 2\r\n')
        head, _, body = data.partition(b'\r\n\r\n')
        self.assertIn(b'200', head.split(b'\r\n', 1)[0])
        obj = json.loads(body)
        self.assertEqual(obj['data']['features']['screen_refresh_rate']['periods'][0]['limit']['fps'],
                         [30, 60, 90, 144])

    def test_websocket_through_mux(self):
        cli = WsClient(self.mux_port, {'streamer_version': 'V4.0.0'})
        try:
            self.assertTrue(cli.recv_text().startswith('0{'))
            cli.send_text('2')
            self.assertEqual(cli.recv_text(), '3')
        finally:
            cli.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
