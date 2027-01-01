"""Windows side: IPv6 listener on [::]:443 -> mock API (default 8443).

hosts entries for 127.0.0.1 also resolve to :: on Windows, so the IPv4 forwarder alone
is not enough.
"""
import os
import sys
import threading

import netutil

PORT = int(os.environ.get('UUYC_LISTEN_PORT', '443'))
UP = (os.environ.get('UUYC_NAS_HOST', 'YOUR_NAS_TAILSCALE_IP'),
      int(os.environ.get('UUYC_API_PORT', '8443')))
LOG = os.environ.get('UUYC_FWD6_LOG', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fwd443v6.log'))


def log(m):
    netutil.log_line(LOG, m)


def handle(c, addr):
    try:
        u = netutil.connect(UP[0], UP[1], timeout=10)
    except OSError as e:
        log('v6 connect fail %r %r' % (addr, e))
        try:
            c.close()
        except OSError:
            pass
        return
    log('v6 accept %r' % (addr,))
    netutil.bridge(c, u)


def main():
    if UP[0].startswith('YOUR_'):
        print('set UUYC_NAS_HOST to the host running uuyc_server.py (or 127.0.0.1)')
        sys.exit(2)
    try:
        s = netutil.listen('::', PORT, backlog=64, family=netutil.socket.AF_INET6)
    except OSError as e:
        print('cannot listen on [::]:%d: %s (port 443 needs Administrator)' % (PORT, e))
        sys.exit(1)
    log('listening ::%d' % PORT)
    print('forwarding [::]:%d -> %s:%d' % (PORT, UP[0], UP[1]), flush=True)
    while True:
        c, addr = s.accept()
        threading.Thread(target=handle, args=(c, addr), daemon=True).start()


if __name__ == '__main__':
    main()
