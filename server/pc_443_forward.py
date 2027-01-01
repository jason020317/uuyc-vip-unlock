"""Windows side: listen on 0.0.0.0:443 (IPv4) and pipe to the mock API (default 8443).

Run as Administrator (port 443). Set UUYC_NAS_HOST to the machine running
uuyc_server.py (NAS Tailscale IP, or 127.0.0.1 in all-in-one-PC mode).
"""
import os
import sys
import threading

import netutil

LISTEN = ('0.0.0.0', int(os.environ.get('UUYC_LISTEN_PORT', '443')))
TARGET = (os.environ.get('UUYC_NAS_HOST', 'YOUR_NAS_TAILSCALE_IP'),
          int(os.environ.get('UUYC_API_PORT', '8443')))
LOGF = os.environ.get('UUYC_FWD_LOG', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fwd443.log'))


def log(msg):
    netutil.log_line(LOGF, msg)


def handle(c, addr):
    log('accept from %s' % (addr,))
    try:
        u = netutil.connect(TARGET[0], TARGET[1], timeout=10)
    except OSError as e:
        log('connect target fail %r' % (e,))
        try:
            c.close()
        except OSError:
            pass
        return
    netutil.bridge(c, u)


def main():
    if TARGET[0].startswith('YOUR_'):
        print('set UUYC_NAS_HOST to the host running uuyc_server.py (or 127.0.0.1)')
        sys.exit(2)
    try:
        s = netutil.listen(LISTEN[0], LISTEN[1])
    except OSError as e:
        print('cannot listen on %s:%d: %s (port 443 needs Administrator)' % (LISTEN[0], LISTEN[1], e))
        sys.exit(1)
    log('%s -> %s' % (LISTEN, TARGET))
    print('forwarding %s:%d -> %s:%d' % (LISTEN[0], LISTEN[1], TARGET[0], TARGET[1]), flush=True)
    while True:
        c, a = s.accept()
        threading.Thread(target=handle, args=(c, a), daemon=True).start()


if __name__ == '__main__':
    main()
