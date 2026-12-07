"""Dialogs: open, magnet link, settings, delete, buffering."""

from __future__ import annotations

import os
from pathlib import Path

import shiboken6
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from .. import players, privacy
from ..settings import Settings
from . import player as embedded


def _run_file_dialog(dlg: QFileDialog) -> list[str]:
    """Qt's own dialog, not the desktop portal's: the portal's GTK chooser adds
    picked files to the desktop's recent-files list. Qt's history is wiped
    afterwards."""
    dlg.setOption(QFileDialog.Option.DontUseNativeDialog, True)
    dlg.setHistory([])
    try:
        ok = dlg.exec()
        return dlg.selectedFiles() if ok else []
    finally:
        # QFileDialog saves its history when destroyed, so destroy it now and
        # wipe straight after.
        shiboken6.delete(dlg)
        privacy.wipe_file_dialog_history()


def pick_torrent_files(parent) -> list[str]:
    start = Path.home() / "Downloads"
    dlg = QFileDialog(parent, "Open torrent", str(start if start.is_dir() else Path.home()),
                      "Torrent files (*.torrent);;All files (*)")
    dlg.setFileMode(QFileDialog.FileMode.ExistingFiles)
    return _run_file_dialog(dlg)


def pick_directory(parent, start: str) -> str | None:
    dlg = QFileDialog(parent, "Download folder", start)
    dlg.setFileMode(QFileDialog.FileMode.Directory)
    dlg.setOption(QFileDialog.Option.ShowDirsOnly, True)
    picked = _run_file_dialog(dlg)
    return picked[0] if picked else None


class MagnetDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Open magnet link")
        self.edit = QPlainTextEdit()
        self.edit.setPlaceholderText("magnet:?xt=urn:btih:…")
        self.edit.setTabChangesFocus(True)
        clip = QApplication.clipboard().text().strip()
        if clip.lower().startswith("magnet:"):
            self.edit.setPlainText(clip)
            self.edit.selectAll()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Open | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Paste a magnet link (one per line):"))
        layout.addWidget(self.edit)
        layout.addWidget(buttons)
        self.resize(560, 180)

    def links(self) -> list[str]:
        return [ln.strip() for ln in self.edit.toPlainText().splitlines() if ln.strip()]


class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Potamos settings")
        self.settings = settings
        self.folder = QLineEdit(settings.download_dir)
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        folder_row = QWidget()
        fr = QHBoxLayout(folder_row)
        fr.setContentsMargins(0, 0, 0, 0)
        fr.addWidget(self.folder, 1)
        fr.addWidget(browse)

        self.down = QSpinBox()
        self.down.setRange(0, 10_000_000)
        self.down.setSuffix(" KiB/s")
        self.down.setSpecialValueText("Unlimited")
        self.down.setValue(settings.download_limit_kib)
        self.up = QSpinBox()
        self.up.setRange(0, 10_000_000)
        self.up.setSuffix(" KiB/s")
        self.up.setSpecialValueText("Unlimited")
        self.up.setValue(settings.upload_limit_kib)
        self.port = QSpinBox()
        self.port.setRange(0, 65535)
        self.port.setSpecialValueText("Random")
        self.port.setValue(settings.listen_port)

        self.player = QComboBox()
        found = players.available()
        options = [
            ("embedded", "Inside Potamos (mpv)", embedded.available()),
            ("mpv", "mpv, in its own window", "mpv" in found),
            ("vlc", "VLC, in its own window", "vlc" in found),
        ]
        for key, label, ok in options:
            self.player.addItem(label + ("" if ok else " (not installed)"), key)
            self.player.model().item(self.player.count() - 1).setEnabled(ok)
            if key == settings.player:
                self.player.setCurrentIndex(self.player.count() - 1)

        form = QFormLayout()
        form.addRow("Download folder", folder_row)
        form.addRow("", QLabel("Applies to torrents opened from now on."))
        form.addRow("Download limit", self.down)
        form.addRow("Upload limit", self.up)
        form.addRow("Listening port", self.port)
        form.addRow("", QLabel("The port takes effect after a restart."))
        form.addRow("Player", self.player)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)
        self.resize(560, 0)

    def _browse(self):
        picked = pick_directory(self, self.folder.text() or str(Path.home()))
        if picked:
            self.folder.setText(picked)

    def result_settings(self) -> Settings:
        folder = os.path.expanduser(self.folder.text().strip()) or self.settings.download_dir
        return Settings(
            download_dir=folder,
            download_limit_kib=self.down.value(),
            upload_limit_kib=self.up.value(),
            player=self.player.currentData(),
            listen_port=self.port.value(),
        )


def confirm_delete(parent, name: str, source: str | None) -> tuple[bool, bool]:
    """Returns (delete, also_delete_source)."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Delete torrent")
    box.setText(f"Delete “{name}”?")
    box.setInformativeText(
        "This removes the downloaded files, the library entry, saved playback "
        "positions and resume data. It cannot be undone.")
    check = None
    if source and os.path.exists(source):
        check = QCheckBox(f"Also delete the torrent file it was opened from:\n{source}")
        box.setCheckBox(check)
    delete = box.addButton("Delete", QMessageBox.ButtonRole.DestructiveRole)
    box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(QMessageBox.StandardButton.Cancel)
    box.exec()
    ok = box.clickedButton() is delete
    return ok, bool(ok and check is not None and check.isChecked())


class BufferingDialog(QDialog):
    """Waits for the pieces a stream needs before the player starts."""

    def __init__(self, engine, tid: str, pieces: list[int], title: str, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.tid = tid
        self.pieces = pieces
        self.setWindowTitle("Preparing stream")
        self.label = QLabel(f"Fetching the start and end of\n{title}")
        self.peers = QLabel()
        self.bar = QProgressBar()
        self.bar.setRange(0, max(1, len(pieces)))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(self.label)
        layout.addWidget(self.bar)
        layout.addWidget(self.peers)
        layout.addWidget(buttons)
        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._tick)
        self.resize(420, 0)

    def ready(self) -> bool:
        return not self.engine.missing_pieces(self.tid, self.pieces)

    def exec(self) -> int:
        if self.ready():
            return QDialog.DialogCode.Accepted
        self.timer.start()
        self._tick()
        return super().exec()

    def _tick(self):
        if not self.engine.exists(self.tid):
            self.reject()
            return
        missing = self.engine.missing_pieces(self.tid, self.pieces)
        self.bar.setValue(len(self.pieces) - len(missing))
        st = self.engine.status(self.tid)
        if st is not None:
            self.peers.setText(f"{st.peers} peers, {st.seeds} seeds, {st.down_rate / 1024:.0f} KiB/s")
        if not missing:
            self.timer.stop()
            self.accept()
