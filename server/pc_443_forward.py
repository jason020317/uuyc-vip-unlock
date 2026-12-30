"""Windows side: listen on 0.0.0.0:443 and pipe to NAS mock API (8443).

Run as Administrator (port 443). Set UUYC_NAS_HOST to your NAS Tailscale IP.
"""
import os
import socket
import threading
import time

LISTEN = ('0.0.0.0', int(os.environ.get('UUYC_LISTEN_PORT', '443')))
TARGET = (os.environ.get('UUYC_NAS_HOST', 'YOUR_NAS_TAILSCALE_IP'),
          int(os.environ.get('UUYC_API_PORT', '8443')))
LOGF = os.environ.get('UUYC_FWD_LOG', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fwd443.log'))


def log(msg):
    with open(LOGF, 'a', encoding='utf-8') as f:
        f.write('%s %s\n' % (time.strftime('%H:%M:%S'), msg))


def pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except Exception:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except Exception:
            pass


def handle(c):
    log('accept from %s' % (c.getpeername(),))
    try:
        u = socket.create_connection(TARGET, timeout=10)
    except Exception as e:
        log('connect target fail %r' % (e,))
        c.close()
        return
    threading.Thread(target=pipe, args=(c, u), daemon=True).start()
    threading.Thread(target=pipe, args=(u, c), daemon=True).start()


s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(LISTEN)
s.listen(128)
log('%s -> %s' % (LISTEN, TARGET))
while True:
    c, a = s.accept()
    threading.Thread(target=handle, args=(c,), daemon=True).start()
