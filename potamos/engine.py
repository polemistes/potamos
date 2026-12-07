"""Torrent engine: the libtorrent session, per-torrent state, and deletion.

Storage layout, one torrent:

    <download dir>/<id>/                       downloaded data, the .parts file
    ~/.local/share/potamos/torrents/<id>/      meta.json, metadata.torrent,
                                               resume.dat, positions.json

<id> is random and unrelated to the info-hash. The library is the set of state
directories; there is no shared database.

Threading: libtorrent is thread-safe. A background thread pops alerts; the UI
thread and the streaming server's threads call into the engine directly.
Listener callbacks run on the alert thread.
"""

from __future__ import annotations

import json
import posixpath
from collections import OrderedDict
import secrets
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Protocol

import libtorrent as lt

from . import log, paths, privacy
from .settings import Settings, atomic_write

LOG = log.get("engine")

VIDEO_EXTS = {
    ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".wmv", ".flv", ".ts",
    ".m2ts", ".mts", ".mpg", ".mpeg", ".ogv", ".3gp", ".divx", ".vob",
}
SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup", ".smi"}
SUBTITLE_DIRS = {"subs", "sub", "subtitles", "subtitle"}

WANTED = 4  # libtorrent's default file priority
RESUME_SAVE_INTERVAL = 30.0
PIECE_CACHE_BYTES = 96 * 1024 * 1024
DELETE_TIMEOUT = 15.0

FLAGS_BASE = (
    lt.torrent_flags.update_subscribe
    | lt.torrent_flags.apply_ip_filter
    | lt.torrent_flags.default_dont_download
)


def ih_keys(ih) -> frozenset[str]:
    keys = set()
    if ih.has_v1():
        keys.add("1:" + str(ih.v1))
    if ih.has_v2():
        keys.add("2:" + str(ih.v2))
    return frozenset(keys)


def _ext(path: str) -> str:
    return posixpath.splitext(path)[1].lower()


@dataclass
class FileEntry:
    index: int
    path: str  # path inside the torrent, '/'-separated, includes the root folder
    size: int
    priority: int
    done: int

    @property
    def is_video(self) -> bool:
        return _ext(self.path) in VIDEO_EXTS

    @property
    def is_subtitle(self) -> bool:
        return _ext(self.path) in SUBTITLE_EXTS

    @property
    def downloaded(self) -> bool:
        return self.done >= self.size and (self.size > 0 or self.priority > 0)

    @property
    def wanted(self) -> bool:
        return self.priority > 0


@dataclass
class FileLocation:
    path: Path
    size: int
    offset: int  # of the file within the torrent's byte stream
    piece_length: int
    num_pieces: int

    def piece_at(self, byte: int) -> int:
        return (self.offset + byte) // self.piece_length

    def piece_span(self, piece: int) -> tuple[int, int]:
        """Byte range [start, end) of this file covered by the piece."""
        start = piece * self.piece_length - self.offset
        end = start + self.piece_length
        return max(0, start), min(self.size, end)

    @property
    def first_piece(self) -> int:
        return self.piece_at(0)

    @property
    def last_piece(self) -> int:
        return self.piece_at(max(0, self.size - 1))


@dataclass
class TorrentStatus:
    id: str
    name: str
    has_metadata: bool
    state: str
    paused: bool
    progress: float  # of the wanted bytes, 0..1
    wanted: int
    wanted_done: int
    total_size: int
    down_rate: int
    up_rate: int
    peers: int
    seeds: int
    error: str
    added: float


class Listener(Protocol):
    def on_added(self, tid: str) -> None: ...
    def on_metadata(self, tid: str) -> None: ...
    def on_file_completed(self, tid: str, index: int) -> None: ...
    def on_deleted(self, tid: str) -> None: ...
    def on_error(self, tid: str, message: str) -> None: ...


class Torrent:
    def __init__(self, tid: str, state_dir: Path, meta: dict):
        self.id = tid
        self.state_dir = state_dir
        self.meta = meta
        self.handle: lt.torrent_handle | None = None
        self.keys: frozenset[str] = frozenset()
        self.deleting = False
        self.error = ""
        self._positions: dict[str, float] | None = None
        # Peers seen recently (in memory only). A torrent with nothing selected
        # counts as finished, and seeds drop such peers; when files are picked
        # later, these are reconnected at once instead of waiting for trackers.
        self.recent_peers: OrderedDict[tuple[str, int], None] = OrderedDict()

    @property
    def save_path(self) -> Path:
        return Path(self.meta["save_path"])

    def valid(self) -> bool:
        return self.handle is not None and self.handle.is_valid()


class _PieceRead:
    def __init__(self):
        self.event = threading.Event()
        self.data: bytes | None = None


class _PendingDelete:
    def __init__(self, torrent: Torrent, keys: frozenset[str], callback, delete_source: bool):
        self.torrent = torrent
        self.keys = keys
        self.callback = callback
        self.delete_source = delete_source
        self.deadline = time.monotonic() + DELETE_TIMEOUT


class Engine:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        listener: Listener | None = None,
        session_overrides: dict | None = None,
    ):
        self.settings = settings or Settings.load()
        self.state_root = paths.torrents_state_root()
        self.listener = listener
        self._lock = threading.RLock()
        self._torrents: dict[str, Torrent] = {}
        self._deletes: dict[str, _PendingDelete] = {}
        self._reads: dict[tuple[str, int], _PieceRead] = {}
        self._cache: OrderedDict[tuple[str, int], bytes] = OrderedDict()
        self._cache_bytes = 0
        self.pieces = threading.Condition()  # notified when any piece finishes
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_resume_save = time.monotonic()
        pack = self._session_settings()
        pack.update(session_overrides or {})
        self.session = lt.session(pack)

    # ----------------------------------------------------------- setup

    def _session_settings(self) -> dict:
        cat = lt.alert.category_t
        port = int(self.settings.listen_port or 0)
        return {
            "alert_mask": (
                cat.error_notification
                | cat.status_notification
                | cat.storage_notification
                | cat.piece_progress_notification
                | cat.file_progress_notification
                | cat.connect_notification
            ),
            "alert_queue_size": 10000,
            "listen_interfaces": f"0.0.0.0:{port},[::]:{port}",
            "download_rate_limit": max(0, int(self.settings.download_limit_kib)) * 1024,
            "upload_rate_limit": max(0, int(self.settings.upload_limit_kib)) * 1024,
            "enable_dht": True,
            "enable_lsd": True,
            "enable_upnp": True,
            "enable_natpmp": True,
            # A torrent with nothing selected counts as finished, and libtorrent
            # would drop its seeds as redundant. Keep them, so that streaming
            # starts at once when a file is clicked.
            "close_redundant_connections": False,
            # Seeds hang up on a peer that wants nothing (the upload-only
            # message), and libtorrent then waits min_reconnect_time before
            # trying them again: 60 s by default, a long pause after the
            # first click on a file. Five seconds keeps that short.
            "min_reconnect_time": 5,
        }

    def apply_settings(self, settings: Settings) -> None:
        self.settings = settings
        self.session.apply_settings({
            "download_rate_limit": max(0, int(settings.download_limit_kib)) * 1024,
            "upload_rate_limit": max(0, int(settings.upload_limit_kib)) * 1024,
        })

    def start(self) -> None:
        self.state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for d in sorted(self.state_root.iterdir()):
            if d.is_dir():
                try:
                    self._restore(d)
                except Exception:
                    LOG.warning("skipping a library entry that could not be restored", exc_info=True)
        self._thread = threading.Thread(target=self._alert_loop, name="potamos-alerts", daemon=True)
        self._thread.start()

    def _flags(self, paused: bool) -> int:
        flags = FLAGS_BASE
        if paused:
            flags |= lt.torrent_flags.paused
        return flags

    def _restore(self, state_dir: Path) -> None:
        meta = json.loads((state_dir / "meta.json").read_text())
        tid = meta["id"]
        if tid != state_dir.name:
            raise ValueError("id mismatch")
        t = Torrent(tid, state_dir, meta)
        atp = None
        resume = state_dir / "resume.dat"
        if resume.exists():
            try:
                atp = lt.read_resume_data(resume.read_bytes())
            except Exception:
                atp = None
        if atp is None and (state_dir / "metadata.torrent").exists():
            atp = lt.add_torrent_params()
            atp.ti = lt.torrent_info(str(state_dir / "metadata.torrent"))
            prios = meta.get("priorities")
            atp.file_priorities = prios if prios else [0] * atp.ti.num_files()
        if atp is None and meta.get("magnet"):
            atp = lt.parse_magnet_uri(meta["magnet"])
        if atp is None:
            raise ValueError("no metadata")
        atp.save_path = str(t.save_path)
        atp.flags = self._flags(bool(meta.get("paused")))
        t.handle = self.session.add_torrent(atp)
        t.keys = ih_keys(t.handle.info_hashes())
        with self._lock:
            self._torrents[tid] = t

    # ----------------------------------------------------------- adding

    def add_torrent_file(self, path: str | Path) -> tuple[str, bool]:
        path = Path(path).expanduser().resolve()
        return self.add_torrent_data(path.read_bytes(), source_path=str(path))

    def add_torrent_data(self, data: bytes, source_path: str | None = None) -> tuple[str, bool]:
        decoded = lt.bdecode(data)
        if not decoded:
            raise ValueError("not a torrent file")
        ti = lt.torrent_info(decoded)
        atp = lt.add_torrent_params()
        atp.ti = ti
        atp.file_priorities = [0] * ti.num_files()
        return self._add(atp, ih_keys(ti.info_hashes()), data=data, source_path=source_path)

    def add_magnet(self, uri: str) -> tuple[str, bool]:
        uri = uri.strip()
        if not uri.lower().startswith("magnet:"):
            raise ValueError("not a magnet link")
        atp = lt.parse_magnet_uri(uri)
        keys = ih_keys(atp.info_hashes)
        if not keys:
            raise ValueError("magnet link has no info-hash")
        return self._add(atp, keys, magnet=uri)

    def add(self, item: str) -> tuple[str, bool]:
        """A .torrent path, a file:// URI or a magnet link."""
        if item.lower().startswith("magnet:"):
            return self.add_magnet(item)
        if item.startswith("file://"):
            from urllib.parse import unquote, urlparse
            item = unquote(urlparse(item).path)
        return self.add_torrent_file(item)

    def _add(self, atp, keys, *, data=None, magnet=None, source_path=None) -> tuple[str, bool]:
        with self._lock:
            for t in self._torrents.values():
                if not t.deleting and t.keys & keys:
                    if source_path and not t.meta.get("source_path"):
                        t.meta["source_path"] = source_path
                        self._write_meta(t)
                    return t.id, False
            tid = secrets.token_hex(8)
            while (self.state_root / tid).exists():
                tid = secrets.token_hex(8)
            state_dir = self.state_root / tid
            state_dir.mkdir(mode=0o700, parents=True)
            save_path = Path(self.settings.download_dir).expanduser() / tid
            meta = {
                "version": 1,
                "id": tid,
                "added": time.time(),
                "magnet": magnet,
                "source_path": source_path,
                "save_path": str(save_path),
                "paused": False,
            }
            t = Torrent(tid, state_dir, meta)
            self._torrents[tid] = t
            if data is not None:
                atomic_write(state_dir / "metadata.torrent", data)
            self._write_meta(t)
            atp.save_path = str(save_path)
            atp.flags = self._flags(False)
            try:
                t.handle = self.session.add_torrent(atp)
            except Exception:
                del self._torrents[tid]
                _rmtree(state_dir)
                raise
            t.keys = keys | ih_keys(t.handle.info_hashes())
        self._notify("on_added", tid)
        if data is not None:
            self._notify("on_metadata", tid)
        return tid, True

    # ----------------------------------------------------------- state files

    def _write_state(self, t: Torrent, name: str, data: bytes) -> None:
        with self._lock:
            if t.deleting or self._torrents.get(t.id) is not t:
                return
            atomic_write(t.state_dir / name, data)

    def _write_meta(self, t: Torrent) -> None:
        self._write_state(t, "meta.json", json.dumps(t.meta, indent=1).encode())

    def get_position(self, tid: str, index: int) -> float | None:
        t = self._get(tid)
        if t is None:
            return None
        if t._positions is None:
            try:
                t._positions = json.loads((t.state_dir / "positions.json").read_text())
            except (OSError, ValueError):
                t._positions = {}
        return t._positions.get(str(index))

    def set_position(self, tid: str, index: int, seconds: float | None) -> None:
        t = self._get(tid)
        if t is None:
            return
        self.get_position(tid, index)
        assert t._positions is not None
        if seconds is None or seconds < 5:
            t._positions.pop(str(index), None)
        else:
            t._positions[str(index)] = round(float(seconds), 1)
        self._write_state(t, "positions.json", json.dumps(t._positions).encode())

    # ----------------------------------------------------------- queries

    def _get(self, tid: str) -> Torrent | None:
        with self._lock:
            t = self._torrents.get(tid)
            return t if t is not None and not t.deleting else None

    def ids(self) -> list[str]:
        with self._lock:
            ts = sorted(self._torrents.values(), key=lambda t: t.meta.get("added", 0), reverse=True)
            return [t.id for t in ts]

    def exists(self, tid: str) -> bool:
        return self._get(tid) is not None

    def is_deleting(self, tid: str) -> bool:
        with self._lock:
            t = self._torrents.get(tid)
            return bool(t and t.deleting)

    def source_path(self, tid: str) -> str | None:
        t = self._get(tid)
        return t.meta.get("source_path") if t else None

    def data_dir(self, tid: str) -> Path | None:
        t = self._get(tid)
        return t.save_path if t else None

    def status(self, tid: str) -> TorrentStatus | None:
        with self._lock:
            t = self._torrents.get(tid)
        if t is None:
            return None
        if t.deleting or not t.valid():
            return TorrentStatus(tid, "", False, "Deleting" if t.deleting else "Error", False,
                                 0.0, 0, 0, 0, 0, 0, 0, 0, t.error, t.meta.get("added", 0))
        s = t.handle.status()
        paused = bool(s.flags & lt.torrent_flags.paused)
        name = s.name or ""
        if not s.has_metadata:
            name = name or "(fetching metadata)"
        state = self._state_text(s, paused, t)
        ti = s.torrent_file if s.has_metadata else None
        total = ti.total_size() if ti is not None else 0
        progress = (s.total_wanted_done / s.total_wanted) if s.total_wanted else 0.0
        return TorrentStatus(
            id=tid, name=name, has_metadata=s.has_metadata, state=state, paused=paused,
            progress=progress, wanted=s.total_wanted, wanted_done=s.total_wanted_done,
            total_size=total, down_rate=s.download_payload_rate, up_rate=s.upload_payload_rate,
            peers=s.num_peers, seeds=s.num_seeds, error=t.error, added=t.meta.get("added", 0),
        )

    @staticmethod
    def _state_text(s, paused: bool, t: Torrent) -> str:
        if t.error:
            return "Error"
        if paused:
            return "Paused"
        st = lt.torrent_status.states
        if s.state in (st.checking_files, st.checking_resume_data):
            return "Checking"
        if s.state == st.downloading_metadata:
            return "Fetching metadata"
        if s.has_metadata and s.total_wanted == 0:
            return "Nothing selected"
        if s.state == st.downloading:
            return "Downloading"
        if s.state in (st.finished, st.seeding):
            return "Done, seeding" if s.state == st.seeding or s.upload_payload_rate else "Done"
        return str(s.state)

    def files(self, tid: str) -> list[FileEntry]:
        t = self._get(tid)
        if t is None or not t.valid():
            return []
        ti = t.handle.torrent_file()
        if ti is None:
            return []
        fs = ti.layout()
        prios = t.handle.get_file_priorities()
        progress = t.handle.file_progress()
        out = []
        for i in range(fs.num_files()):
            if fs.file_flags(i) & lt.file_storage.flag_pad_file:
                continue
            out.append(FileEntry(i, fs.file_path(i).replace("\\", "/"), fs.file_size(i),
                                 prios[i] if i < len(prios) else 0,
                                 progress[i] if i < len(progress) else 0))
        out.sort(key=lambda f: (0 if f.is_video else 1, f.path.lower()))
        return out

    def file_location(self, tid: str, index: int) -> FileLocation | None:
        t = self._get(tid)
        if t is None or not t.valid():
            return None
        ti = t.handle.torrent_file()
        if ti is None or not 0 <= index < ti.num_files():
            return None
        fs = ti.layout()
        return FileLocation(
            path=t.save_path / fs.file_path(index),
            size=fs.file_size(index),
            offset=fs.file_offset(index),
            piece_length=ti.piece_length(),
            num_pieces=ti.num_pieces(),
        )

    # ----------------------------------------------------------- changing

    def set_selection(self, tid: str, wanted: Iterable[int]) -> None:
        """Files in `wanted` download, every other file gets priority 0."""
        t = self._get(tid)
        if t is None or not t.valid() or t.handle.torrent_file() is None:
            return
        wanted = set(wanted)
        current = t.handle.get_file_priorities()
        prios = [(p if p > 0 else WANTED) if i in wanted else 0 for i, p in enumerate(current)]
        was_finished = t.handle.status().is_finished
        t.handle.prioritize_files(prios)
        if was_finished and any(p > 0 and c == 0 for p, c in zip(prios, current)):
            # Back to downloading: ask trackers, DHT and LSD for peers now
            # rather than at the next scheduled announce.
            t.handle.force_reannounce()
            t.handle.force_dht_announce()
            for endpoint in list(t.recent_peers):
                try:
                    t.handle.connect_peer(endpoint)
                except Exception:
                    pass
            # libtorrent's peer list still treats the torrent as finished and
            # excludes its seeds, and it only re-evaluates that when it tries
            # to connect a candidate, which it won't while it thinks it has
            # none. Adding a new entry fixes the count. Nothing listens on
            # the loopback discard port, so the attempt fails at once and
            # stays on this machine.
            try:
                t.handle.connect_peer(("127.0.0.1", 9))
            except Exception:
                pass
        t.meta["priorities"] = prios
        self._write_meta(t)
        t.handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)

    def want_files(self, tid: str, indices: Iterable[int]) -> None:
        """Add files to the download, leaving the rest as they are."""
        t = self._get(tid)
        if t is None or not t.valid() or t.handle.torrent_file() is None:
            return
        current = t.handle.get_file_priorities()
        wanted = {i for i, p in enumerate(current) if p > 0} | set(indices)
        self.set_selection(tid, wanted)

    def set_paused(self, tid: str, paused: bool) -> None:
        t = self._get(tid)
        if t is None or not t.valid():
            return
        if paused:
            t.handle.pause()
        else:
            t.error = ""
            t.handle.clear_error()
            t.handle.resume()
        t.meta["paused"] = paused
        self._write_meta(t)

    # ----------------------------------------------------------- streaming support

    def have_piece(self, tid: str, piece: int) -> bool:
        t = self._get(tid)
        return bool(t and t.valid() and t.handle.have_piece(piece))

    def missing_pieces(self, tid: str, pieces: Iterable[int]) -> list[int]:
        t = self._get(tid)
        if t is None or not t.valid():
            return list(pieces)
        return [p for p in pieces if not t.handle.have_piece(p)]

    def set_piece_deadline(self, tid: str, piece: int, ms: int) -> None:
        t = self._get(tid)
        if t is not None and t.valid():
            t.handle.set_piece_deadline(piece, ms)

    def clear_piece_deadlines(self, tid: str) -> None:
        t = self._get(tid)
        if t is not None and t.valid():
            t.handle.clear_piece_deadlines()

    def wait_for_piece(self, tid: str, piece: int, timeout: float) -> bool:
        with self.pieces:
            if self.have_piece(tid, piece):
                return True
            self.pieces.wait(timeout)
        return self.have_piece(tid, piece)

    def read_piece(self, tid: str, piece: int, timeout: float = 30.0) -> bytes | None:
        """The piece's bytes, read through libtorrent. Reading the files on disk
        directly is not safe: libtorrent reports a piece as present once its
        hash checks out, which can be before the data has reached the file."""
        key = (tid, piece)
        with self._lock:
            data = self._cache.get(key)
            if data is not None:
                self._cache.move_to_end(key)
                return data
            t = self._torrents.get(tid)
            if t is None or t.deleting or not t.valid():
                return None
            read = self._reads.get(key)
            issue = read is None
            if issue:
                read = self._reads[key] = _PieceRead()
        if issue:
            t.handle.read_piece(piece)
        if not read.event.wait(timeout):
            with self._lock:
                if self._reads.get(key) is read:
                    del self._reads[key]
            return None
        return read.data

    def _piece_read(self, t: Torrent, piece: int, data: bytes | None) -> None:
        key = (t.id, piece)
        with self._lock:
            read = self._reads.pop(key, None)
            if data is not None and not t.deleting and key not in self._cache:
                self._cache[key] = data
                self._cache_bytes += len(data)
                while self._cache_bytes > PIECE_CACHE_BYTES and len(self._cache) > 1:
                    _, old = self._cache.popitem(last=False)
                    self._cache_bytes -= len(old)
        if read is not None:
            read.data = data
            read.event.set()

    def _drop_reads(self, tid: str) -> None:
        with self._lock:
            for key in [k for k in self._cache if k[0] == tid]:
                self._cache_bytes -= len(self._cache.pop(key))
            reads = [self._reads.pop(k) for k in [k for k in self._reads if k[0] == tid]]
        for r in reads:
            r.event.set()

    def prepare_stream(self, tid: str, index: int, extra_files: Iterable[int] = ()) -> list[int]:
        """Make sure the file downloads and fetch its first and last pieces
        first. Returns the pieces that must be present before playback."""
        loc = self.file_location(tid, index)
        if loc is None:
            return []
        self.want_files(tid, [index, *extra_files])
        edge = max(loc.piece_length, 2 * 1024 * 1024)
        head = range(loc.first_piece, min(loc.last_piece, loc.piece_at(min(loc.size - 1, edge))) + 1)
        tail = range(max(loc.first_piece, loc.piece_at(max(0, loc.size - edge))), loc.last_piece + 1)
        needed = sorted(set(head) | set(tail))
        for extra in extra_files:
            el = self.file_location(tid, extra)
            if el is not None and el.size > 0:
                needed.extend(range(el.first_piece, el.last_piece + 1))
        needed = sorted(set(needed))
        for n, p in enumerate(needed):
            self.set_piece_deadline(tid, p, 100 * n)
        return needed

    # ----------------------------------------------------------- deletion

    def delete(self, tid: str, callback=None, delete_source: bool = False) -> bool:
        """Remove the torrent and every trace of it. `callback(tid)` runs on the
        alert thread when everything is gone."""
        with self._lock:
            t = self._torrents.get(tid)
            if t is None or t.deleting:
                return False
            t.deleting = True
            keys = t.keys
            if t.valid():
                keys = keys | ih_keys(t.handle.info_hashes())
            pending = _PendingDelete(t, keys, callback, delete_source)
            self._deletes[tid] = pending
        self._drop_reads(tid)
        with self.pieces:
            self.pieces.notify_all()  # wake streams waiting on this torrent
        if t.valid():
            self.session.remove_torrent(t.handle, lt.options_t.delete_files)
        else:
            self._finish_delete(pending)
        return True

    def _finish_delete(self, pending: _PendingDelete) -> None:
        t = pending.torrent
        with self._lock:
            if self._deletes.pop(t.id, None) is None:
                return
            # Only ever remove a directory named after this torrent's id, inside
            # the state root, whatever meta.json says.
            if t.save_path.name == t.id:
                _rmtree(t.save_path)
            if t.state_dir.parent == self.state_root and t.state_dir.name == t.id:
                _rmtree(t.state_dir)
            source = t.meta.get("source_path")
            if pending.delete_source and source:
                try:
                    Path(source).unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    LOG.warning("could not remove the original torrent file", exc_info=True)
            self._torrents.pop(t.id, None)
        try:
            privacy.scrub_recent_files([t.save_path, t.state_dir] + ([Path(source)] if source else []))
        except Exception:
            LOG.warning("could not clean the recent-files list", exc_info=True)
        self._notify("on_deleted", t.id)
        if pending.callback:
            try:
                pending.callback(t.id)
            except Exception:
                LOG.error("delete callback failed", exc_info=True)

    # ----------------------------------------------------------- alerts

    def _notify(self, name: str, *args) -> None:
        fn = getattr(self.listener, name, None) if self.listener else None
        if fn:
            try:
                fn(*args)
            except Exception:
                LOG.error("listener failed", exc_info=True)

    def _by_handle(self, handle) -> Torrent | None:
        with self._lock:
            for t in self._torrents.values():
                if t.handle is not None and t.handle == handle:
                    return t
        return None

    def _alert_loop(self) -> None:
        while not self._stop.is_set():
            try:
                if self.session.wait_for_alert(250) is not None:
                    for a in self.session.pop_alerts():
                        self._handle_alert(a)
                self._periodic()
            except Exception:
                LOG.error("error in alert loop", exc_info=True)

    def _periodic(self) -> None:
        now = time.monotonic()
        for pending in list(self._deletes.values()):
            if now > pending.deadline:
                LOG.info("delete confirmation timed out, removing files directly")
                self._finish_delete(pending)
        if now - self._last_resume_save > RESUME_SAVE_INTERVAL:
            self._last_resume_save = now
            with self._lock:
                ts = [t for t in self._torrents.values() if not t.deleting and t.valid()]
            for t in ts:
                if t.handle.need_save_resume_data():
                    t.handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)

    def _handle_alert(self, a) -> None:
        if isinstance(a, lt.piece_finished_alert):
            with self.pieces:
                self.pieces.notify_all()
        elif isinstance(a, (lt.peer_connect_alert, lt.peer_disconnected_alert)):
            t = self._by_handle(a.handle)
            if t is not None:
                ep = tuple(a.endpoint)
                t.recent_peers.pop(ep, None)
                t.recent_peers[ep] = None
                while len(t.recent_peers) > 200:
                    t.recent_peers.popitem(last=False)
        elif isinstance(a, lt.read_piece_alert):
            t = self._by_handle(a.handle)
            if t is not None:
                ok = a.error.value() == 0
                self._piece_read(t, int(a.piece), bytes(a.buffer) if ok else None)
        elif isinstance(a, lt.save_resume_data_alert):
            t = self._by_handle(a.handle)
            if t is not None:
                self._write_state(t, "resume.dat", bytes(lt.write_resume_data_buf(a.params)))
        elif isinstance(a, lt.metadata_received_alert):
            t = self._by_handle(a.handle)
            if t is not None:
                t.keys = t.keys | ih_keys(a.handle.info_hashes())
                a.handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
                self._notify("on_metadata", t.id)
        elif isinstance(a, lt.file_completed_alert):
            t = self._by_handle(a.handle)
            if t is not None:
                self._notify("on_file_completed", t.id, int(a.index))
        elif isinstance(a, lt.torrent_finished_alert):
            if a.handle.is_valid():
                a.handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
        elif isinstance(a, (lt.torrent_deleted_alert, lt.torrent_delete_failed_alert)):
            keys = ih_keys(a.info_hashes)
            for pending in list(self._deletes.values()):
                if pending.keys & keys:
                    self._finish_delete(pending)
        elif isinstance(a, (lt.torrent_error_alert, lt.file_error_alert)):
            t = self._by_handle(a.handle)
            if t is not None:
                t.error = a.message()  # shown in the UI only, never logged
                self._notify("on_error", t.id, t.error)

    # ----------------------------------------------------------- shutdown

    def shutdown(self, timeout: float = 8.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self.session.pause()
        outstanding = 0
        with self._lock:
            ts = [t for t in self._torrents.values() if not t.deleting and t.valid()]
        for t in ts:
            t.handle.save_resume_data(lt.save_resume_flags_t.save_info_dict)
            outstanding += 1
        deadline = time.monotonic() + timeout
        while (outstanding > 0 or self._deletes) and time.monotonic() < deadline:
            if self.session.wait_for_alert(200) is None:
                continue
            for a in self.session.pop_alerts():
                if isinstance(a, (lt.save_resume_data_alert, lt.save_resume_data_failed_alert)):
                    outstanding -= 1
                self._handle_alert(a)
        for pending in list(self._deletes.values()):
            self._finish_delete(pending)
        with self.pieces:
            self.pieces.notify_all()
        del self.session


def _rmtree(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            LOG.warning("a directory could not be removed completely")


def subtitles_for(files: list[FileEntry], video: FileEntry) -> list[int]:
    """Subtitle files that belong to a video: in the same folder, or in a
    Subs/ folder next to it, matching the video's name when there are several
    videos in that folder."""
    vdir, vname = posixpath.split(video.path)
    stem = posixpath.splitext(vname)[0].lower()
    videos_here = [f for f in files if f.is_video and posixpath.dirname(f.path) == vdir]
    out = []
    for f in files:
        if not f.is_subtitle:
            continue
        sdir, sname = posixpath.split(f.path)
        parent, leaf = posixpath.split(sdir)
        leaf = leaf.lower()
        if sdir == vdir:
            if len(videos_here) == 1 or sname.lower().startswith(stem):
                out.append(f.index)
        elif parent == vdir and leaf in SUBTITLE_DIRS:
            if len(videos_here) == 1 or sname.lower().startswith(stem):
                out.append(f.index)
        elif leaf == stem and posixpath.basename(parent).lower() in SUBTITLE_DIRS \
                and posixpath.dirname(parent) == vdir:
            out.append(f.index)
    return out
