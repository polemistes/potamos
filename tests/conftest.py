"""Test fixtures.

Every test runs against a scratch home directory (HOME and all XDG variables
point into pytest's tmp_path), and torrents are seeded by a second libtorrent
session on 127.0.0.1, so nothing touches the network or the real home.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import libtorrent as lt
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")  # never show windows during tests

TORRENT_NAME = "Zebra Quokka Test Release 2026"
LOCAL_SESSION = {
    "listen_interfaces": "127.0.0.1:0",
    "enable_dht": False,
    "enable_lsd": False,
    "enable_upnp": False,
    "enable_natpmp": False,
    "allow_multiple_connections_per_ip": True,
}


def wait_until(cond, timeout=30.0, interval=0.05, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory) -> Path:
    """Two short real videos (H.264 + AAC in Matroska), made once."""
    d = tmp_path_factory.mktemp("media")
    for name, seconds, freq in (("a.mkv", 24, 440), ("b.mkv", 8, 660)):
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", f"testsrc=size=320x240:rate=25:duration={seconds}",
             "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
             "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "1500k",
             "-c:a", "aac", "-shortest", str(d / name)],
            check=True,
        )
    return d


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    run = tmp_path / "run"
    run.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local/share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(h / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(h / ".cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(h / ".local/state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(run))
    return h


@dataclass
class Swarm:
    torrent_path: Path
    content_root: Path  # the torrent's top folder, on the seeder side
    data: bytes
    info: lt.torrent_info
    session: lt.session
    port: int

    def source(self, rel: str) -> bytes:
        return (self.content_root.parent / rel).read_bytes()


def _make_swarm(base: Path, media_dir: Path, v1_only: bool, piece_size: int) -> Swarm:
    src = base / "seed"
    root = src / TORRENT_NAME
    (root / "Subs").mkdir(parents=True)
    shutil.copy(media_dir / "a.mkv", root / "Zebra.Quokka.S01E01.mkv")
    shutil.copy(media_dir / "b.mkv", root / "Zebra.Quokka.S01E02.mkv")
    (root / "Zebra.Quokka.S01E01.en.srt").write_text(
        "1\n00:00:01,000 --> 00:00:04,000\nQuokka subtitle line\n\n")
    (root / "Subs" / "Zebra.Quokka.S01E02.no.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,000\nSebra kvokka\n\n")
    (root / "quokka-notes.txt").write_text("notes about the zebra quokka release\n" * 50)

    flags = lt.create_torrent.v1_only if v1_only else 0
    ct = lt.create_torrent(lt.list_files(str(root)), piece_size, flags)
    ct.set_creator("potamos tests")
    lt.set_piece_hashes(ct, str(src))
    data = lt.bencode(ct.generate())
    torrent_path = base / "downloads" / "Zebra.Quokka.Pack.torrent"
    torrent_path.parent.mkdir()
    torrent_path.write_bytes(data)

    info = lt.torrent_info(lt.bdecode(data))
    seeder = lt.session(LOCAL_SESSION)
    atp = lt.add_torrent_params()
    atp.ti = info
    atp.save_path = str(src)
    h = seeder.add_torrent(atp)
    wait_until(lambda: h.status().is_seeding, 30, what="seeder ready")
    return Swarm(torrent_path, root, data, info, seeder, seeder.listen_port())


@pytest.fixture
def swarm(tmp_path, media_dir) -> Swarm:
    """v1 torrent with small pieces that straddle file boundaries."""
    s = _make_swarm(tmp_path / "swarm", media_dir, v1_only=True, piece_size=32 * 1024)
    yield s
    del s.session


@pytest.fixture
def hybrid_swarm(tmp_path, media_dir) -> Swarm:
    """v1+v2 hybrid torrent, so both info-hash forms can be checked."""
    s = _make_swarm(tmp_path / "hswarm", media_dir, v1_only=False, piece_size=64 * 1024)
    yield s
    del s.session


@pytest.fixture
def engine_factory(home):
    from potamos.engine import Engine
    from potamos.settings import Settings

    made = []

    def make(listener=None):
        e = Engine(Settings.load(), listener=listener, session_overrides=dict(LOCAL_SESSION))
        e.start()
        made.append(e)
        return e

    yield make
    for e in made:
        if hasattr(e, "session"):
            e.shutdown(timeout=3)


def connect(engine, tid: str, swarm: Swarm) -> None:
    t = engine._torrents[tid]
    t.handle.connect_peer(("127.0.0.1", swarm.port))


def find_traces(root: Path, needles_text: list[str], needles_bytes: list[bytes]) -> list[str]:
    """Every file or directory under root whose name or content contains one
    of the needles. Text needles are matched case-insensitively."""
    hits = []
    lowered = [n.lower() for n in needles_text]
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            if any(n in name.lower() for n in lowered):
                hits.append(f"name: {os.path.join(dirpath, name)}")
        for name in filenames:
            p = Path(dirpath) / name
            try:
                data = p.read_bytes()
            except OSError:
                continue
            low = data.lower()
            for n in lowered:
                if n.encode() in low:
                    hits.append(f"content ({n}): {p}")
            for b in needles_bytes:
                if b in data:
                    hits.append(f"raw bytes: {p}")
    return hits
