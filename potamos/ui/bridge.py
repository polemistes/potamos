"""Turns engine callbacks (alert thread) into Qt signals (UI thread)."""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal


class EngineBridge(QObject):
    added = Signal(str)
    metadata = Signal(str)
    file_completed = Signal(str, int)
    deleted = Signal(str)
    error = Signal(str, str)

    def on_added(self, tid):
        self.added.emit(tid)

    def on_metadata(self, tid):
        self.metadata.emit(tid)

    def on_file_completed(self, tid, index):
        self.file_completed.emit(tid, index)

    def on_deleted(self, tid):
        self.deleted.emit(tid)

    def on_error(self, tid, message):
        self.error.emit(tid, message)


class PlayerSignals(QObject):
    """For external players, whose callbacks come from a worker thread."""

    position = Signal(float, float)
    exited = Signal(object, object)
