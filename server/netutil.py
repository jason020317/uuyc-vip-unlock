"""Shared TCP relay helpers for the Windows-side forwarders (stdlib only).

All forwarders used to carry their own copy of a pipe loop; two of them leaked the
socket pair and one closed both ends on the first EOF (truncating the reverse
direction). bridge() below keeps half-close semantics and always cleans up.
"""
import socket
import threading
import time

BUFSIZE = 65536
_log_lock = threading.Lock()


def log_line(path, msg):
    line = '%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg)
    with _log_lock:
        try:
            with open(path, 'a', encoding='utf-8') as f:
                f.write(line)
        except OSError:
            pass


def tune(sock):
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    return sock


def pipe(src, dst):
    """Pump src -> dst.

    Clean EOF: half-close dst (SHUT_WR) so the other direction keeps flowing.
    Hard error: close both sockets so the peer thread unblocks.
    """
    ok = True
    try:
        while True:
            data = src.recv(BUFSIZE)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        ok = False
    try:
        dst.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    if not ok:
        for s in (src, dst):
            try:
                s.close()
            except OSError:
                pass


def bridge(a, b):
    """Full-duplex relay between two connected sockets; closes both when done."""
    tune(a)
    tune(b)
    t = threading.Thread(target=pipe, args=(a, b), daemon=True)
    t.start()
    pipe(b, a)
    t.join()
    for s in (a, b):
        try:
            s.close()
        except OSError:
            pass


def connect(host, port, timeout=10):
    return tune(socket.create_connection((host, port), timeout=timeout))


def listen(host, port, backlog=128, family=socket.AF_INET):
    s = socket.socket(family, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if family == socket.AF_INET6:
        try:
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        except OSError:
            pass
    s.bind((host, port))
    s.listen(backlog)
    return s
