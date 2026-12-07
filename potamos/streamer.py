"""Local HTTP server that streams files out of torrents.

* Bound to 127.0.0.1 only.
* URLs are http://127.0.0.1:<port>/<token>. The token is random, made fresh
  each session, and says nothing about the torrent or the file.
* Range requests are supported, so players can seek. A request waits for the
  pieces it needs, after asking libtorrent to fetch them first (piece
  deadlines). A read-ahead window follows every open request.
* Finished files are served the same way; their pieces are simply present.
"""

from __future__ import annotations

import itertools
import mimetypes
import posixpath
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import log
from .engine import Engine, FileLocation

LOG = log.get("stream")

READ_AHEAD_BYTES = 32 * 1024 * 1024
MIN_READ_AHEAD_PIECES = 4
CHUNK = 256 * 1024

CONTENT_TYPES = {
    ".mkv": "video/x-matroska", ".webm": "video/webm", ".mp4": "video/mp4",
    ".m4v": "video/mp4", ".avi": "video/x-msvideo", ".mov": "video/quicktime",
    ".ts": "video/mp2t", ".m2ts": "video/mp2t", ".srt": "application/x-subrip",
    ".ass": "text/x-ssa", ".ssa": "text/x-ssa", ".vtt": "text/vtt",
}


class _Reader:
    def __init__(self, tid: str, loc: FileLocation, piece: int):
        self.tid = tid
        self.loc = loc
        self.piece = piece


class StreamServer:
    def __init__(self, engine: Engine, port: int = 0):
        self.engine = engine
        self._lock = threading.Lock()
        self._tokens: dict[str, tuple[str, int]] = {}
        self._token_for: dict[tuple[str, int], str] = {}
        self._prepared: set[str] = set()
        self._readers: dict[int, _Reader] = {}
        self._reader_ids = itertools.count()
        self._closed = False
        self._httpd = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.stream = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="potamos-http", daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    def url(self, tid: str, index: int) -> str:
        with self._lock:
            token = self._token_for.get((tid, index))
            if token is None:
                token = secrets.token_urlsafe(16)
                self._tokens[token] = (tid, index)
                self._token_for[(tid, index)] = token
        return f"http://127.0.0.1:{self.port}/{token}"

    def revoke(self, tid: str) -> None:
        """Forget every URL of a torrent; open requests for it end."""
        with self._lock:
            for key in [k for k in self._token_for if k[0] == tid]:
                token = self._token_for.pop(key)
                self._tokens.pop(token, None)
                self._prepared.discard(token)
        with self.engine.pieces:
            self.engine.pieces.notify_all()

    def close(self) -> None:
        self._closed = True
        with self.engine.pieces:
            self.engine.pieces.notify_all()
        self._httpd.shutdown()
        self._httpd.server_close()

    # ------------------------------------------------------------ internals

    def _lookup(self, token: str) -> tuple[str, int] | None:
        with self._lock:
            target = self._tokens.get(token)
            first = target is not None and token not in self._prepared
            if first:
                self._prepared.add(token)
        if target and first:
            self.engine.want_files(target[0], [target[1]])
        return target

    def _alive(self, token: str, tid: str) -> bool:
        with self._lock:
            known = token in self._tokens
        return known and not self._closed and self.engine.exists(tid)

    def _register(self, tid: str, loc: FileLocation, piece: int) -> int:
        rid = next(self._reader_ids)
        with self._lock:
            self._readers[rid] = _Reader(tid, loc, piece)
        self._reset_deadlines(tid)
        return rid

    def _unregister(self, rid: int) -> None:
        with self._lock:
            reader = self._readers.pop(rid, None)
        if reader is not None:
            self._reset_deadlines(reader.tid)

    def _advance(self, rid: int, piece: int) -> None:
        with self._lock:
            reader = self._readers.get(rid)
            if reader is None or reader.piece == piece:
                return
            reader.piece = piece
        self._apply_deadlines(reader.tid)

    def _reset_deadlines(self, tid: str) -> None:
        # A seek closes one request and opens another: drop the old window.
        self.engine.clear_piece_deadlines(tid)
        self._apply_deadlines(tid)

    def _apply_deadlines(self, tid: str) -> None:
        with self._lock:
            readers = [r for r in self._readers.values() if r.tid == tid]
        deadlines: dict[int, int] = {}
        for r in readers:
            n = max(MIN_READ_AHEAD_PIECES, READ_AHEAD_BYTES // r.loc.piece_length)
            for i in range(n):
                p = r.piece + i
                if p > r.loc.last_piece:
                    break
                ms = 150 * i
                deadlines[p] = min(deadlines.get(p, ms), ms)
        if not deadlines:
            return
        missing = set(self.engine.missing_pieces(tid, deadlines))
        for p, ms in sorted(deadlines.items()):
            if p in missing:
                self.engine.set_piece_deadline(tid, p, ms)

    def send(self, wfile, token: str, tid: str, loc: FileLocation, start: int, end: int) -> None:
        """Write bytes start..end (inclusive) of the file to wfile."""
        rid = self._register(tid, loc, loc.piece_at(start))
        try:
            pos = start
            while pos <= end:
                piece = loc.piece_at(pos)
                self._advance(rid, piece)
                while not self.engine.have_piece(tid, piece):
                    if not self._alive(token, tid):
                        return
                    self.engine.wait_for_piece(tid, piece, 0.5)
                data = None
                while data is None:
                    if not self._alive(token, tid):
                        return
                    data = self.engine.read_piece(tid, piece, timeout=5.0)
                piece_start = piece * loc.piece_length - loc.offset  # may be < 0
                _, piece_end = loc.piece_span(piece)
                stop = min(end + 1, piece_end)
                view = memoryview(data)[pos - piece_start:stop - piece_start]
                for i in range(0, len(view), CHUNK):
                    wfile.write(view[i:i + CHUNK])
                pos = stop
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # the player closed the connection, usually to seek
        except OSError:
            LOG.warning("write error while streaming", exc_info=True)
        finally:
            self._unregister(rid)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Potamos"
    sys_version = ""

    def log_message(self, format, *args):  # noqa: A002 - never log requests
        pass

    def do_HEAD(self):  # noqa: N802
        self._serve(head=True)

    def do_GET(self):  # noqa: N802
        self._serve(head=False)

    def _fail(self, code: int, extra: dict | None = None) -> None:
        self.send_response(code)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve(self, head: bool) -> None:
        stream: StreamServer = self.server.stream  # type: ignore[attr-defined]
        token = self.path.lstrip("/").split("?", 1)[0]
        target = stream._lookup(token)
        if target is None:
            return self._fail(404)
        tid, index = target
        loc = stream.engine.file_location(tid, index)
        if loc is None:
            return self._fail(404)
        size = loc.size
        start, end = 0, size - 1
        partial = False
        rng = self.headers.get("Range")
        if rng:
            parsed = _parse_range(rng, size)
            if parsed is None:
                return self._fail(416, {"Content-Range": f"bytes */{size}"})
            start, end = parsed
            partial = True
        ctype = CONTENT_TYPES.get(posixpath.splitext(loc.path.name)[1].lower()) \
            or mimetypes.guess_type(loc.path.name)[0] or "application/octet-stream"
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(max(0, end - start + 1)))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if head or size == 0:
            return
        stream.send(self.wfile, token, tid, loc, start, end)
        if not stream._alive(token, tid):
            self.close_connection = True


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    """Parse a single 'bytes=' range. Multiple ranges are answered with the
    first one only, which players never notice since they ask for one."""
    header = header.strip()
    if not header.lower().startswith("bytes=") or size == 0:
        return None
    spec = header[6:].split(",", 1)[0].strip()
    first, _, last = spec.partition("-")
    try:
        if first == "":
            n = int(last)
            if n <= 0:
                return None
            return max(0, size - n), size - 1
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError:
        return None
    if start >= size or end < start:
        return None
    return start, min(end, size - 1)
