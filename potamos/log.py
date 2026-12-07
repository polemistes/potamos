"""Logging that never records torrent names, file names, paths or info-hashes.

Messages are written by Potamos itself and never include such values. Exception
messages can (a FileNotFoundError carries the path), so for exceptions only the
type and the code location are logged, never str(exc).
"""

from __future__ import annotations

import logging
import sys
import traceback


class RedactingFormatter(logging.Formatter):
    def formatException(self, ei) -> str:  # noqa: N802 (Qt-style name from base)
        exc_type, _exc, tb = ei
        frames = traceback.extract_tb(tb)
        lines = [f"  {f.filename.rsplit('/', 1)[-1]}:{f.lineno} in {f.name}" for f in frames]
        name = exc_type.__name__ if exc_type else "Exception"
        return "\n".join([f"{name} (message withheld)"] + lines)


def setup(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(RedactingFormatter("potamos %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger("potamos")
    root.handlers[:] = [handler]
    root.setLevel(level)
    root.propagate = False

    def excepthook(exc_type, exc, tb):
        root.error("unhandled exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = excepthook


def get(name: str) -> logging.Logger:
    return logging.getLogger(f"potamos.{name}")
