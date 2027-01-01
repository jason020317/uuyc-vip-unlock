"""Local file safety and metadata-only diagnostics. No network dependencies."""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time


def write_private_file(path, data):
    """Replace a private file without truncating it or reusing its old permissions."""
    path = Path(path)
    # Create in the destination directory (0600 on POSIX), then close before
    # replacing on Windows. Never follow a symlink at the destination.
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, prefix='.' + path.name + '.',
                                      suffix='.tmp', delete=False)
    try:
        with tmp:
            tmp.write(data)
        os.replace(tmp.name, path)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


class _LogHandler(RotatingFileHandler):
    _warned = False

    def _open(self):
        def opener(path, flags):
            return os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0), 0o600)

        return open(self.baseFilename, self.mode, encoding='utf-8', newline='\n', opener=opener)

    def handleError(self, record):
        # The default handler dumps the record and a traceback to stderr.
        if not self._warned:
            self._warned = True
            try:
                print('Cannot write diagnostic log; check disk space and permissions.', file=sys.stderr)
            except (OSError, ValueError):
                pass


class EventLog:
    """Write bounded JSONL records. No unrestricted message or payload argument."""

    _EVENTS = ('listening', 'accept', 'connect_error', 'tls_error', 'no_ws_key',
               'open', 'host_reconnect_nudge', 'close', 'error', 'ws_closed', 'idle_timeout')

    def __init__(self, path, *, max_bytes=8 * 1024 * 1024):
        # A private logger avoids copying records to application/root handlers.
        self._logger = logging.Logger('diagnostics', logging.INFO)
        self._logger.propagate = False
        self._handler = _LogHandler(path, maxBytes=max_bytes, backupCount=2,
                                    encoding='utf-8', delay=True)
        self._logger.addHandler(self._handler)
        self._logger.disabled = os.environ.get('UUYC_LOG', '1').strip().lower() in (
            '0', 'false', 'off', 'no')

    def close(self):
        self._logger.disabled = True
        self._handler.close()

    def _write(self, **fields):
        if not self._logger.disabled:
            fields['ts'] = time.time()
            self._emit(json.dumps(fields, separators=(',', ':')))

    def _emit(self, line):
        self._logger.info(line)

    def request(self, method, size, status):
        if method not in ('GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'):
            return
        if type(size) is int and size >= 0 and type(status) is int and 100 <= status <= 599:
            self._write(method=method, body_bytes=size, status=status)

    def frame(self, direction, opcode, size):
        if direction not in ('in', 'out') or type(opcode) is not int or not 0 <= opcode <= 15:
            return
        if type(size) is int and size >= 0:
            self._write(dir=direction, opcode=opcode, len=size)

    def event(self, name, *, tls=None):
        if name not in self._EVENTS:
            return
        if type(tls) is bool:
            self._write(event=name, tls=tls)
        else:
            self._write(event=name)


class AsyncEventLog(EventLog):
    """Keep disk I/O off request threads; only sanitized records can enter the queue."""

    def __init__(self, path, *, max_bytes=8 * 1024 * 1024):
        super().__init__(path, max_bytes=max_bytes)
        self._queue = queue.Queue(maxsize=20000)
        self._lock = threading.Lock()
        self._worker = None
        self._closed = False
        self.dropped = 0

    def _emit(self, line):
        with self._lock:
            if self._closed:
                return
            if self._worker is None:
                worker = threading.Thread(target=self._run, name='diagnostic-log', daemon=True)
                worker.start()
                self._worker = worker
            try:
                self._queue.put_nowait(line)
            except queue.Full:
                self.dropped += 1

    def _run(self):
        limit = self._handler.maxBytes
        stop = False
        while not stop:
            line = self._queue.get()
            if line is None:
                return
            batch = [line]
            size = len(line) + 1  # JSON is ASCII, each record ends in LF.
            while len(batch) < 256:
                try:
                    line = self._queue.get_nowait()
                except queue.Empty:
                    break
                if line is None:
                    stop = True
                    break
                if limit > 0 and size + len(line) + 1 > limit:
                    super()._emit('\n'.join(batch))
                    batch = []
                    size = 0
                batch.append(line)
                size += len(line) + 1
            if batch:
                super()._emit('\n'.join(batch))

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._worker is not None:
            self._queue.put(None)
            self._worker.join()
        super().close()
