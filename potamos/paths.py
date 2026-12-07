"""Where Potamos keeps things.

Every location is computed when asked for, from the XDG environment variables,
so tests can point the whole program at a scratch home directory.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

APP = "potamos"


def _home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def _xdg(var: str, default: str) -> Path:
    value = os.environ.get(var)
    if value and os.path.isabs(value):
        return Path(value)
    return _home() / default


def data_home() -> Path:
    return _xdg("XDG_DATA_HOME", ".local/share")


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / APP


def cache_dir() -> Path:
    return _xdg("XDG_CACHE_HOME", ".cache") / APP


def state_dir() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state") / APP


def app_data_dir() -> Path:
    """~/.local/share/potamos"""
    return data_home() / APP


def torrents_state_root() -> Path:
    """~/.local/share/potamos/torrents, one sub-directory per torrent."""
    return app_data_dir() / "torrents"


def default_download_dir() -> Path:
    return _home() / "Videos" / "Potamos"


def settings_file() -> Path:
    return config_dir() / "settings.json"


def qt_settings_dir() -> Path:
    """Qt's own settings (file dialog history) are redirected here, away from
    the shared ~/.config/QtProject.conf, and wiped after each dialog."""
    return state_dir() / "qt"


def recently_used_xbel() -> Path:
    return data_home() / "recently-used.xbel"


def runtime_dir() -> Path:
    """Private directory for sockets and other per-session files."""
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base and os.path.isdir(base):
        path = Path(base) / APP
    else:
        path = Path(tempfile.gettempdir()) / f"{APP}-{os.getuid()}"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path
