"""User settings, kept in ~/.config/potamos/settings.json.

Nothing in here names a torrent or a file.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from . import paths

PLAYERS = ("embedded", "mpv", "vlc")


@dataclass
class Settings:
    download_dir: str = field(default_factory=lambda: str(paths.default_download_dir()))
    download_limit_kib: int = 0  # 0 means unlimited
    upload_limit_kib: int = 0
    player: str = "embedded"
    listen_port: int = 0  # 0 lets libtorrent pick

    @classmethod
    def load(cls) -> "Settings":
        path = paths.settings_file()
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError):
            return cls()
        known = {f.name for f in fields(cls)}
        settings = cls(**{k: v for k, v in raw.items() if k in known})
        if settings.player not in PLAYERS:
            settings.player = "embedded"
        return settings

    def save(self) -> None:
        path = paths.settings_file()
        atomic_write(path, json.dumps(asdict(self), indent=2).encode())


def atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
