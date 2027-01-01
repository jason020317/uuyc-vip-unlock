"""Optional: localhost relay (8443/8444/8445) -> machine running uuyc_server.py.

Used when the phone reaches the mock through ``adb reverse`` on a PC that is not the
machine hosting the server. UUYC_RELAY_PAIRS can override the port pairs, e.g.
``8443:8443,8444:8444,8445:8445``.
"""
import os
import sys
import threading

import netutil

NAS = os.environ.get('UUYC_NAS_HOST', 'YOUR_NAS_TAILSCALE_IP')


def _pairs():
    raw = os.environ.get('UUYC_RELAY_PAIRS', '8443:8443,8444:8444,8445:8445')
    out = []
    for item in raw.split(','):
        item = item.strip()
        if not item:
            continue
        try:
            a, b = item.split(':', 1)
            out.append((int(a), int(b)))
        except ValueError:
            print('ignoring invalid UUYC_RELAY_PAIRS item %r' % item)
    return out or [(8443, 8443), (8444, 8444), (8445, 8445)]


PAIRS = _pairs()


def handle(client, dst_port):
    try:
        up = netutil.connect(NAS, dst_port, timeout=10)
    except OSError:
        try:
            client.close()
        except OSError:
            pass
        return
    netutil.bridge(client, up)


def listen(lp, dp):
    try:
        s = netutil.listen('127.0.0.1', lp, backlog=64)
    except OSError as e:
        print('relay listen 127.0.0.1:%d failed: %s' % (lp, e))
        return
    print('relay listening on port', lp, flush=True)
    while True:
        c, _ = s.accept()
        threading.Thread(target=handle, args=(c, dp), daemon=True).start()


def main():
    if NAS.startswith('YOUR_'):
        print('set UUYC_NAS_HOST to the host running uuyc_server.py (or 127.0.0.1)')
        sys.exit(2)
    for lp, dp in PAIRS:
        threading.Thread(target=listen, args=(lp, dp), daemon=True).start()
    threading.Event().wait()


if __name__ == '__main__':
    main()
