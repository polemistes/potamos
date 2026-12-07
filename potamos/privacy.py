"""Keeping torrents out of desktop history.

* The desktop's recent-files list (~/.local/share/recently-used.xbel) is
  cleaned of entries that point at a deleted torrent's files or at the
  .torrent file it was opened from.
* Qt's own file dialog keeps its history and last-visited folder in
  QtProject.conf. Potamos redirects Qt's settings to a private directory and
  wipes the file dialog's keys after every use.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import paths
from .settings import atomic_write

_BOOKMARK = re.compile(
    rb"[ \t]*<bookmark\b[^>]*?\bhref=\"([^\"]*)\"[^>]*?(?:/>|>.*?</bookmark>)[ \t]*\r?\n?",
    re.DOTALL,
)


def _href_path(href: bytes) -> str | None:
    text = href.decode("utf-8", "replace").replace("&amp;", "&")
    parsed = urlparse(text)
    if parsed.scheme != "file":
        return None
    return os.path.normpath(unquote(parsed.path))


def scrub_recent_files(targets: list[Path], xbel: Path | None = None) -> int:
    """Remove bookmarks for any target path or anything below one. Returns the
    number removed."""
    xbel = xbel or paths.recently_used_xbel()
    try:
        data = xbel.read_bytes()
    except FileNotFoundError:
        return 0
    prefixes = [os.path.normpath(str(t)) for t in targets if t]
    removed = 0

    def repl(m: re.Match) -> bytes:
        nonlocal removed
        p = _href_path(m.group(1))
        if p and any(p == pre or p.startswith(pre + os.sep) for pre in prefixes):
            removed += 1
            return b""
        return m.group(0)

    new = _BOOKMARK.sub(repl, data)
    if removed:
        mode = xbel.stat().st_mode & 0o777
        atomic_write(xbel, new, mode=mode)
    return removed


def redirect_qt_settings() -> None:
    """Call once, after the QApplication exists."""
    from PySide6.QtCore import QSettings

    d = paths.qt_settings_dir()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    for fmt in (QSettings.Format.NativeFormat, QSettings.Format.IniFormat):
        QSettings.setPath(fmt, QSettings.Scope.UserScope, str(d))
        QSettings.setPath(fmt, QSettings.Scope.SystemScope, str(d))
    wipe_file_dialog_history()


def wipe_file_dialog_history() -> None:
    from PySide6.QtCore import QSettings

    s = QSettings(QSettings.Scope.UserScope, "QtProject")
    s.remove("FileDialog")
    s.remove("Qt/filedialog")
    s.sync()
