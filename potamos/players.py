"""External players: mpv or VLC on a stream URL.

Both are started with their history and resume features off. Potamos keeps
playback positions in its own per-torrent state instead, reading the position
from the player while it runs (mpv's JSON IPC, VLC's rc interface).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from functools import lru_cache
from typing import Callable

from . import log, paths

LOG = log.get("players")

PositionCallback = Callable[[float, float], None]  # (position, duration) seconds


def find(kind: str) -> str | None:
    return shutil.which({"mpv": "mpv", "vlc": "vlc"}[kind])


def available() -> dict[str, str]:
    return {k: p for k in ("mpv", "vlc") if (p := find(k))}


@lru_cache(maxsize=1)
def _mpv_options() -> frozenset[str]:
    exe = find("mpv")
    if not exe:
        return frozenset()
    try:
        out = subprocess.run([exe, "--list-options"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(m.group(1) for m in re.finditer(r"^\s+--([\w-]+)", out, re.M))


class ExternalPlayer:
    """One run of an external player. Callbacks come from a worker thread."""

    def __init__(
        self,
        kind: str,
        url: str,
        title: str,
        start: float | None = None,
        subtitle_urls: list[str] | None = None,
        subtitle_paths: list[str] | None = None,
        on_position: PositionCallback | None = None,
        on_exit: Callable[[float | None, float | None], None] | None = None,
    ):
        self.kind = kind
        self.url = url
        self.title = title
        self.start_at = start
        self.subtitle_urls = subtitle_urls or []
        self.subtitle_paths = subtitle_paths or []
        self.on_position = on_position
        self.on_exit = on_exit
        self.position: float | None = None
        self.duration: float | None = None
        self.proc: subprocess.Popen | None = None
        token = secrets.token_hex(6)
        self._sock = str(paths.runtime_dir() / f"player-{token}.sock")
        self._scratch = paths.runtime_dir() / f"player-{token}"
        self._thread: threading.Thread | None = None

    # ---------------------------------------------------------------- start

    def command(self) -> list[str]:
        exe = find(self.kind)
        if not exe:
            raise FileNotFoundError(self.kind)
        if self.kind == "mpv":
            opts = _mpv_options()
            args = [
                exe,
                f"--force-media-title={self.title}",
                "--save-position-on-quit=no",
                "--resume-playback=no",
                f"--watch-later-dir={self._scratch}",
                f"--input-ipc-server={self._sock}",
                "--network-timeout=600",
                "--ytdl=no",
                "--terminal=no",
            ]
            if "save-watch-history" in opts:
                args.append("--save-watch-history=no")
            if self.start_at:
                args.append(f"--start={self.start_at:.1f}")
            args += [f"--sub-file={u}" for u in self.subtitle_urls]
            return args + ["--", self.url]
        args = [
            exe,
            "--no-qt-recentplay",
            "--qt-continue=0",
            "--no-qt-privacy-ask",
            "--no-media-library",
            "--no-metadata-network-access",
            f"--meta-title={self.title}",
            "--play-and-exit",
            "--extraintf=oldrc",
            f"--rc-unix={self._sock}",
            "--rc-fake-tty",
        ]
        if self.start_at:
            args.append(f"--start-time={self.start_at:.1f}")
        if self.subtitle_paths:
            args.append(f"--sub-file={self.subtitle_paths[0]}")
        return args + [self.url]

    def start(self) -> None:
        self._scratch.mkdir(mode=0o700, exist_ok=True)
        self.proc = subprocess.Popen(
            self.command(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._thread = threading.Thread(target=self._watch, name="potamos-player", daemon=True)
        self._thread.start()

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        if self.running():
            assert self.proc is not None
            self.proc.terminate()
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    # ---------------------------------------------------------------- watch

    def _watch(self) -> None:
        assert self.proc is not None
        try:
            conn = None
            while self.proc.poll() is None:
                if conn is None:
                    conn = self._connect()
                if conn is not None:
                    try:
                        self._poll(conn)
                    except (OSError, ValueError):
                        conn.close()
                        conn = None
                time.sleep(1.0)
            if conn is not None:
                conn.close()
        finally:
            self._cleanup()
            if self.on_exit:
                self.on_exit(self.position, self.duration)

    def _connect(self) -> socket.socket | None:
        if not os.path.exists(self._sock):
            return None
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2.0)
        try:
            s.connect(self._sock)
        except OSError:
            s.close()
            return None
        return s

    def _poll(self, conn: socket.socket) -> None:
        if self.kind == "mpv":
            pos = self._mpv_get(conn, "time-pos", 1)
            dur = self._mpv_get(conn, "duration", 2)
        else:
            pos = self._vlc_get(conn, "get_time")
            dur = self._vlc_get(conn, "get_length")
        if pos is not None and pos > 0:
            self.position = pos
        if dur:
            self.duration = dur
        if self.position is not None and self.on_position:
            self.on_position(self.position, self.duration or 0.0)

    def _mpv_get(self, conn: socket.socket, prop: str, rid: int) -> float | None:
        conn.sendall(json.dumps({"command": ["get_property", prop], "request_id": rid}).encode() + b"\n")
        buf = b""
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            chunk = conn.recv(65536)
            if not chunk:
                raise OSError("closed")
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                msg = json.loads(line)
                if msg.get("request_id") == rid:
                    data = msg.get("data")
                    return float(data) if isinstance(data, (int, float)) else None
        return None

    def _vlc_get(self, conn: socket.socket, cmd: str) -> float | None:
        conn.sendall(cmd.encode() + b"\n")
        buf = b""
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            chunk = conn.recv(4096)
            if not chunk:
                raise OSError("closed")
            buf += chunk
            for line in buf.decode("utf-8", "replace").splitlines():
                line = line.strip().lstrip(">").strip()
                if line.isdigit():
                    return float(line)
                if line == "":
                    continue
        return None

    def _cleanup(self) -> None:
        try:
            os.unlink(self._sock)
        except OSError:
            pass
        shutil.rmtree(self._scratch, ignore_errors=True)
