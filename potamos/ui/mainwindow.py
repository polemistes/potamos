"""The main window: library list and file view on the left, the embedded
player in a resizable pane on the right."""

from __future__ import annotations

import posixpath
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QAction, QBrush, QColor, QFont, QIcon, QKeySequence, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QHBoxLayout, QHeaderView, QLabel, QMainWindow,
    QMenu, QMessageBox, QPushButton, QSizePolicy, QSplitter, QStackedWidget, QStyle,
    QStyledItemDelegate, QStyleOptionProgressBar, QToolBar, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from .. import log, players
from ..engine import Engine, FileEntry, _ext, subtitles_for
from ..settings import Settings
from ..streamer import StreamServer
from . import dialogs
from . import player as embedded
from .bridge import EngineBridge, PlayerSignals

LOG = log.get("ui")

AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".mka", ".wma"}
TID = Qt.ItemDataRole.UserRole
PROGRESS = Qt.ItemDataRole.UserRole + 1
INDEX = Qt.ItemDataRole.UserRole

L_NAME, L_SIZE, L_PROGRESS, L_DOWN, L_UP, L_PEERS, L_STATE = range(7)
F_PLAY, F_NAME, F_SIZE, F_PROGRESS, F_STATE = range(5)


def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return ""


def fmt_rate(n: float) -> str:
    return "" if n < 1 else f"{fmt_size(n)}/s"


def playable(f: FileEntry) -> bool:
    return f.is_video or _ext(f.path) in AUDIO_EXTS


class ProgressDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        value = index.data(PROGRESS)
        if value is None:
            return super().paint(painter, option, index)
        opt = QStyleOptionProgressBar()
        opt.rect = option.rect.adjusted(3, 3, -3, -3)
        opt.minimum = 0
        opt.maximum = 1000
        opt.progress = int(max(0.0, min(1.0, value)) * 1000)
        opt.text = f"{value * 100:.1f} %"
        opt.textVisible = True
        opt.state = option.state | QStyle.StateFlag.State_Horizontal
        opt.palette = option.palette
        QApplication.style().drawControl(QStyle.ControlElement.CE_ProgressBar, opt, painter)


class MainWindow(QMainWindow):
    def __init__(self, engine: Engine, server: StreamServer, bridge: EngineBridge, settings: Settings):
        super().__init__()
        self.engine = engine
        self.server = server
        self.bridge = bridge
        self.settings = settings
        self.current_tid: str | None = None
        self.file_items: dict[int, QTreeWidgetItem] = {}
        self.selection_dirty = False
        self.player_view: embedded.PlayerView | None = None
        self.now_playing: tuple[str, int] | None = None
        self.externals: list[tuple[str, int, players.ExternalPlayer, PlayerSignals]] = []
        self._was_maximized = False
        self._split_sizes: list[int] | None = None
        self._pending_select: str | None = None

        self.setWindowTitle("Potamos")
        self.resize(1100, 740)
        self.setAcceptDrops(True)
        self._build_toolbar()
        self._build_library()

        # Library on the left; the player pane is added on the right when
        # something first plays, and hidden again when the player is closed.
        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.split.addWidget(self.library_page)
        self.split.splitterMoved.connect(lambda _pos, _i: setattr(self, "_split_sizes", self.split.sizes()))
        self.setCentralWidget(self.split)

        self.rates = QLabel()
        self.statusBar().addPermanentWidget(self.rates)

        bridge.added.connect(lambda _tid: self.refresh())
        bridge.metadata.connect(self._on_metadata)
        bridge.file_completed.connect(lambda tid, _i: tid == self.current_tid and self.refresh_files())
        bridge.deleted.connect(self._on_deleted)
        bridge.error.connect(lambda _t, _m: self.statusBar().showMessage("A torrent reported an error", 5000))

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.refresh()

    # ------------------------------------------------------------------ build

    def _build_toolbar(self):
        st = self.style()
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setIconSize(QSize(20, 20))
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toolbar = tb
        self.addToolBar(tb)
        a_open = QAction(st.standardIcon(QStyle.StandardPixmap.SP_DialogOpenButton), "Open torrent…", self)
        a_open.setShortcut(QKeySequence.StandardKey.Open)
        a_open.triggered.connect(self.open_torrent)
        a_magnet = QAction(QIcon.fromTheme("insert-link", st.standardIcon(QStyle.StandardPixmap.SP_FileLinkIcon)),
                           "Open magnet link…", self)
        a_magnet.setShortcut(QKeySequence("Ctrl+U"))
        a_magnet.triggered.connect(self.open_magnet)
        a_settings = QAction(QIcon.fromTheme("preferences-system",
                                             st.standardIcon(QStyle.StandardPixmap.SP_FileDialogDetailedView)),
                             "Settings…", self)
        a_settings.setShortcut(QKeySequence("Ctrl+,"))
        a_settings.triggered.connect(self.open_settings)
        a_quit = QAction("Quit", self)
        a_quit.setShortcut(QKeySequence.StandardKey.Quit)
        a_quit.triggered.connect(self.close)
        self.addAction(a_quit)
        tb.addAction(a_open)
        tb.addAction(a_magnet)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)
        tb.addAction(a_settings)

    def _build_library(self):
        st = self.style()
        self.library = QTreeWidget()
        self.library.setHeaderLabels(["Name", "Size", "Progress", "Down", "Up", "Peers", "Status"])
        self.library.setRootIsDecorated(False)
        self.library.setUniformRowHeights(True)
        self.library.setAlternatingRowColors(True)
        self.library.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.library.setItemDelegateForColumn(L_PROGRESS, ProgressDelegate(self.library))
        h = self.library.header()
        h.setStretchLastSection(False)
        h.setSectionResizeMode(L_NAME, QHeaderView.ResizeMode.Stretch)
        for col, width in ((L_SIZE, 150), (L_PROGRESS, 130), (L_DOWN, 90), (L_UP, 90), (L_PEERS, 70), (L_STATE, 140)):
            h.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            self.library.setColumnWidth(col, width)
        self.library.currentItemChanged.connect(self._library_selected)
        self.library.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.library.customContextMenuRequested.connect(self._library_menu)
        a_del = QAction(self.library)
        a_del.setShortcut(QKeySequence.StandardKey.Delete)
        a_del.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        a_del.triggered.connect(self.delete_current)
        self.library.addAction(a_del)

        self.empty_hint = QLabel(
            "<h2>Potamos</h2><p>Open a <b>.torrent</b> file or a <b>magnet link</b> to get started.<br>"
            "You can also drop them on this window.</p>")
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_hint.setTextFormat(Qt.TextFormat.RichText)
        self.library_stack = QStackedWidget()
        self.library_stack.addWidget(self.empty_hint)
        self.library_stack.addWidget(self.library)

        # file panel
        self.header = QLabel()
        f = self.header.font()
        f.setPointSizeF(f.pointSizeF() * 1.15)
        f.setBold(True)
        self.header.setFont(f)
        self.header.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.subheader = QLabel()
        self.play_btn = QPushButton(st.standardIcon(QStyle.StandardPixmap.SP_MediaPlay), "Play")
        self.play_btn.setToolTip("Stream the highlighted file (or double-click it)")
        self.play_btn.clicked.connect(self.play_current_file)
        self.download_btn = QPushButton(st.standardIcon(QStyle.StandardPixmap.SP_ArrowDown), "Download selected")
        self.download_btn.setToolTip("Download the ticked files; untick a file to stop downloading it")
        self.download_btn.clicked.connect(self.apply_selection)
        self.videos_btn = QPushButton("Tick all videos")
        self.videos_btn.clicked.connect(self.tick_videos)
        self.pause_btn = QPushButton(st.standardIcon(QStyle.StandardPixmap.SP_MediaPause), "Pause")
        self.pause_btn.clicked.connect(self.toggle_pause_current)
        self.delete_btn = QPushButton(st.standardIcon(QStyle.StandardPixmap.SP_TrashIcon), "Delete…")
        self.delete_btn.clicked.connect(self.delete_current)
        buttons = QHBoxLayout()
        for b in (self.play_btn, self.download_btn, self.videos_btn):
            buttons.addWidget(b)
        buttons.addStretch(1)
        buttons.addWidget(self.pause_btn)
        buttons.addWidget(self.delete_btn)

        self.files = QTreeWidget()
        self.files.setHeaderLabels(["", "Name", "Size", "Progress", "Status"])
        self.files.setRootIsDecorated(False)
        self.files.setUniformRowHeights(True)
        self.files.setAlternatingRowColors(True)
        self.files.setItemDelegateForColumn(F_PROGRESS, ProgressDelegate(self.files))
        fh = self.files.header()
        fh.setStretchLastSection(False)
        fh.setSectionResizeMode(F_PLAY, QHeaderView.ResizeMode.Fixed)
        self.files.setColumnWidth(F_PLAY, 34)
        fh.setSectionResizeMode(F_NAME, QHeaderView.ResizeMode.Stretch)
        for col, width in ((F_SIZE, 90), (F_PROGRESS, 130), (F_STATE, 130)):
            fh.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            self.files.setColumnWidth(col, width)
        self.files.itemClicked.connect(self._file_clicked)
        self.files.itemDoubleClicked.connect(self._file_double_clicked)
        self.files.itemChanged.connect(self._file_checked)
        self.files.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.files.customContextMenuRequested.connect(self._files_menu)

        self.files_hint = QLabel()
        self.files_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.files_stack = QStackedWidget()
        self.files_stack.addWidget(self.files_hint)
        self.files_stack.addWidget(self.files)

        self.file_panel = QWidget()
        fp = QVBoxLayout(self.file_panel)
        fp.setContentsMargins(6, 6, 6, 6)
        fp.addWidget(self.header)
        fp.addWidget(self.subheader)
        fp.addLayout(buttons)
        fp.addWidget(self.files_stack, 1)

        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.library_stack)
        split.addWidget(self.file_panel)
        split.setStretchFactor(0, 2)
        split.setStretchFactor(1, 3)
        split.setSizes([260, 440])
        self.library_page = split
        self._show_files(None)

    # ------------------------------------------------------------------ library

    def refresh(self):
        ids = self.engine.ids()
        rows = {self.library.topLevelItem(i).data(L_NAME, TID): self.library.topLevelItem(i)
                for i in range(self.library.topLevelItemCount())}
        for tid, item in rows.items():
            if tid not in ids:
                self.library.takeTopLevelItem(self.library.indexOfTopLevelItem(item))
        down = up = 0
        for pos, tid in enumerate(ids):
            item = rows.get(tid)
            if item is None:
                item = QTreeWidgetItem()
                item.setData(L_NAME, TID, tid)
                for col in (L_SIZE, L_DOWN, L_UP, L_PEERS):
                    item.setTextAlignment(col, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.library.insertTopLevelItem(pos, item)
            st = self.engine.status(tid)
            if st is None:
                continue
            down += st.down_rate
            up += st.up_rate
            item.setText(L_NAME, st.name or "…")
            item.setToolTip(L_NAME, st.name)
            if st.has_metadata:
                size = fmt_size(st.total_size)
                item.setText(L_SIZE, f"{fmt_size(st.wanted)} of {size}" if 0 < st.wanted < st.total_size else size)
                item.setData(L_PROGRESS, PROGRESS, st.progress if st.wanted else None)
            else:
                item.setText(L_SIZE, "")
                item.setData(L_PROGRESS, PROGRESS, None)
            item.setText(L_DOWN, fmt_rate(st.down_rate))
            item.setText(L_UP, fmt_rate(st.up_rate))
            item.setText(L_PEERS, str(st.peers) if st.peers else "")
            item.setText(L_STATE, st.state)
            item.setToolTip(L_STATE, st.error or "")
        self.library_stack.setCurrentIndex(1 if ids else 0)
        self.rates.setText(f"↓ {fmt_rate(down) or '0 B/s'}   ↑ {fmt_rate(up) or '0 B/s'}")
        if self._pending_select and self._pending_select in ids:
            self.select_torrent(self._pending_select)
            self._pending_select = None
        if self.current_tid not in ids and self.current_tid is not None:
            self._show_files(None)
        elif self.current_tid:
            self.refresh_files()

    def select_torrent(self, tid: str):
        for i in range(self.library.topLevelItemCount()):
            item = self.library.topLevelItem(i)
            if item.data(L_NAME, TID) == tid:
                self.library.setCurrentItem(item)
                self.library.scrollToItem(item)
                return
        self._pending_select = tid

    def _library_selected(self, current, _previous):
        self._show_files(current.data(L_NAME, TID) if current else None)

    def _library_menu(self, pos):
        item = self.library.itemAt(pos)
        if not item:
            return
        tid = item.data(L_NAME, TID)
        st = self.engine.status(tid)
        if st is None:
            return
        menu = QMenu(self)
        menu.addAction("Resume" if st.paused else "Pause", lambda: self._set_paused(tid, not st.paused))
        menu.addSeparator()
        menu.addAction("Delete…", lambda: self.delete_torrent(tid))
        menu.exec(self.library.viewport().mapToGlobal(pos))

    def _on_metadata(self, tid):
        if tid == self.current_tid:
            self._show_files(tid)
        self.refresh()

    def _on_deleted(self, tid):
        if tid == self.current_tid:
            self._show_files(None)
        self.refresh()
        self.statusBar().showMessage("Torrent deleted", 4000)

    # ------------------------------------------------------------------ files

    def _show_files(self, tid: str | None):
        self.current_tid = tid
        self.selection_dirty = False
        self.files.blockSignals(True)
        self.files.clear()
        self.file_items = {}
        self.files.blockSignals(False)
        has = tid is not None and self.engine.exists(tid)
        for b in (self.play_btn, self.download_btn, self.videos_btn, self.pause_btn, self.delete_btn):
            b.setEnabled(has)
        if not has:
            self.header.setText("")
            self.subheader.setText("")
            self.files_hint.setText("Select a torrent above to see its files.")
            self.files_stack.setCurrentIndex(0)
            return
        entries = self.engine.files(tid)
        if not entries:
            self.files_hint.setText("Fetching the file list from peers…")
            self.files_stack.setCurrentIndex(0)
            for b in (self.play_btn, self.download_btn, self.videos_btn):
                b.setEnabled(False)
            self.refresh_files()
            return
        prefix = ""
        tops = {e.path.split("/", 1)[0] for e in entries}
        if len(tops) == 1 and all("/" in e.path for e in entries):
            prefix = tops.pop() + "/"
        play_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_MediaPlay)
        self.files.blockSignals(True)
        for e in entries:
            item = QTreeWidgetItem()
            item.setData(F_NAME, INDEX, e.index)
            item.setText(F_NAME, e.path[len(prefix):])
            item.setToolTip(F_NAME, e.path)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(F_NAME, Qt.CheckState.Checked if e.wanted else Qt.CheckState.Unchecked)
            item.setText(F_SIZE, fmt_size(e.size))
            item.setTextAlignment(F_SIZE, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            if playable(e):
                item.setIcon(F_PLAY, play_icon)
                item.setToolTip(F_PLAY, "Stream this file now")
            self.files.addTopLevelItem(item)
            self.file_items[e.index] = item
        self.files.blockSignals(False)
        self.files_stack.setCurrentIndex(1)
        first = next((self.file_items[e.index] for e in entries if playable(e)), None)
        if first:
            self.files.setCurrentItem(first)
        self.refresh_files()

    def refresh_files(self):
        tid = self.current_tid
        if tid is None:
            return
        st = self.engine.status(tid)
        if st is None:
            return
        self.header.setText(st.name)
        info = [st.state]
        if st.has_metadata:
            info.append(f"{fmt_size(st.wanted_done)} of {fmt_size(st.wanted)} selected downloaded")
        info.append(f"{st.peers} peers")
        if st.error:
            info.append(f"Error: {st.error}")
        self.subheader.setText("  ·  ".join(info))
        self.pause_btn.setText("Resume" if st.paused else "Pause")
        self.pause_btn.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_MediaPlay if st.paused else QStyle.StandardPixmap.SP_MediaPause))
        entries = self.engine.files(tid)
        if entries and not self.file_items:
            self._show_files(tid)
            return
        green = QBrush(QColor("#2e8b57"))
        normal = self.files.palette().brush(QPalette.ColorRole.Text)
        self.files.blockSignals(True)
        for e in entries:
            item = self.file_items.get(e.index)
            if item is None:
                continue
            frac = e.done / e.size if e.size else (1.0 if e.downloaded else 0.0)
            item.setData(F_PROGRESS, PROGRESS, frac if (e.wanted or e.downloaded) else None)
            playing = self.now_playing == (tid, e.index) or any(
                (t, i) == (tid, e.index) and p.running() for t, i, p, _ in self.externals)
            if e.downloaded:
                state = "✓ Downloaded"
            elif e.wanted:
                state = "Downloading"
            else:
                state = "Not selected"
            if playing:
                state = "▶ Playing · " + state
            item.setText(F_STATE, state)
            bold = item.font(F_NAME)
            bold.setBold(e.downloaded)
            item.setFont(F_NAME, bold)
            for col in (F_NAME, F_STATE):
                item.setForeground(col, green if e.downloaded else normal)
            if not self.selection_dirty:
                item.setCheckState(F_NAME, Qt.CheckState.Checked if e.wanted else Qt.CheckState.Unchecked)
        self.files.blockSignals(False)
        self._update_download_button(entries)

    def _ticked(self) -> set[int]:
        return {i for i, it in self.file_items.items() if it.checkState(F_NAME) == Qt.CheckState.Checked}

    def _update_download_button(self, entries=None):
        if not self.current_tid or not self.file_items:
            return
        entries = entries if entries is not None else self.engine.files(self.current_tid)
        wanted = {e.index for e in entries if e.wanted}
        ticked = self._ticked()
        changed = ticked != wanted
        self.download_btn.setEnabled(changed)
        new = len(ticked - wanted)
        dropped = len(wanted - ticked)
        if not changed:
            self.download_btn.setText("Download selected")
        elif dropped and not new:
            self.download_btn.setText(f"Stop {dropped} file{'s' * (dropped != 1)}")
        else:
            self.download_btn.setText(f"Download selected ({new} new)")

    def _file_checked(self, item, column):
        if column != F_NAME or self.current_tid is None:
            return
        self.selection_dirty = True
        if item.checkState(F_NAME) == Qt.CheckState.Checked:
            entries = self.engine.files(self.current_tid)
            index = item.data(F_NAME, INDEX)
            video = next((e for e in entries if e.index == index), None)
            if video is not None and video.is_video:
                self.files.blockSignals(True)
                for s in subtitles_for(entries, video):
                    if s in self.file_items:
                        self.file_items[s].setCheckState(F_NAME, Qt.CheckState.Checked)
                self.files.blockSignals(False)
        self._update_download_button()

    def tick_videos(self):
        if not self.current_tid:
            return
        entries = self.engine.files(self.current_tid)
        self.files.blockSignals(True)
        for e in entries:
            if e.is_video:
                self.file_items[e.index].setCheckState(F_NAME, Qt.CheckState.Checked)
                for s in subtitles_for(entries, e):
                    self.file_items[s].setCheckState(F_NAME, Qt.CheckState.Checked)
        self.files.blockSignals(False)
        self.selection_dirty = True
        self._update_download_button(entries)

    def apply_selection(self):
        tid = self.current_tid
        if not tid:
            return
        st = self.engine.status(tid)
        self.engine.set_selection(tid, self._ticked())
        if st and st.paused:
            self._set_paused(tid, False)
        self.selection_dirty = False
        self.refresh()

    def _file_clicked(self, item, column):
        if column == F_PLAY and not item.icon(F_PLAY).isNull():
            self.play_file(self.current_tid, item.data(F_NAME, INDEX))

    def _file_double_clicked(self, item, column):
        if column != F_PLAY:
            self.play_file(self.current_tid, item.data(F_NAME, INDEX))

    def play_current_file(self):
        item = self.files.currentItem()
        if item is not None and self.current_tid:
            self.play_file(self.current_tid, item.data(F_NAME, INDEX))

    def _files_menu(self, pos):
        item = self.files.itemAt(pos)
        if not item or not self.current_tid:
            return
        tid, index = self.current_tid, item.data(F_NAME, INDEX)
        menu = QMenu(self)
        found = players.available()
        if embedded.available():
            menu.addAction("Play in Potamos", lambda: self.play_file(tid, index, "embedded"))
        if "mpv" in found:
            menu.addAction("Play in mpv", lambda: self.play_file(tid, index, "mpv"))
        if "vlc" in found:
            menu.addAction("Play in VLC", lambda: self.play_file(tid, index, "vlc"))
        if self.engine.get_position(tid, index):
            menu.addSeparator()
            menu.addAction("Forget playback position", lambda: self.engine.set_position(tid, index, None))
        menu.exec(self.files.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------------ playing

    def _choose_player(self, requested: str | None) -> str | None:
        found = players.available()
        order = [requested or self.settings.player, "embedded", "mpv", "vlc"]
        for kind in order:
            if kind == "embedded" and embedded.available():
                return kind
            if kind in found:
                return kind
        return None

    def play_file(self, tid: str | None, index: int, kind: str | None = None):
        if tid is None or not self.engine.exists(tid):
            return
        entries = self.engine.files(tid)
        f = next((e for e in entries if e.index == index), None)
        if f is None:
            return
        if not playable(f):
            self.statusBar().showMessage("That file is not a video", 4000)
            return
        kind = self._choose_player(kind)
        if kind is None:
            QMessageBox.warning(self, "No player", "Neither mpv nor VLC could be found.")
            return
        st = self.engine.status(tid)
        if st and st.paused:
            self._set_paused(tid, False)
        subs = subtitles_for(entries, f)
        title = posixpath.basename(f.path)
        needed = self.engine.prepare_stream(tid, index, subs)
        self.selection_dirty = False
        self.refresh_files()
        if not dialogs.BufferingDialog(self.engine, tid, needed, title, self).exec():
            return
        if not self.engine.exists(tid):
            return
        url = self.server.url(tid, index)
        start = self.engine.get_position(tid, index)
        save = self._position_saver(tid, index)
        if kind == "embedded":
            self._play_embedded(tid, index, url, title, start, [self.server.url(tid, s) for s in subs], save)
        else:
            sub_paths = []
            for s in subs:
                loc = self.engine.file_location(tid, s)
                if loc is not None and loc.path.exists():
                    sub_paths.append(str(loc.path))
            self._play_external(kind, tid, index, url, title, start,
                                [self.server.url(tid, s) for s in subs], sub_paths, save)

    def _position_saver(self, tid: str, index: int):
        def save(pos: float | None, duration: float):
            if not self.engine.exists(tid):
                return
            if pos is None or (duration and pos >= duration * 0.95):
                self.engine.set_position(tid, index, None)
            else:
                self.engine.set_position(tid, index, pos)
        return save

    def _ensure_player_view(self) -> embedded.PlayerView:
        if self.player_view is None:
            self.player_view = embedded.PlayerView()
            self.player_view.back_requested.connect(self._back_to_library)
            self.player_view.fullscreen_changed.connect(self._set_fullscreen)
            self.player_view.failed.connect(self._embedded_failed)
            self.player_view.hide()
            self.split.addWidget(self.player_view)
            self.split.setStretchFactor(0, 0)
            self.split.setStretchFactor(1, 1)
        return self.player_view

    def player_shown(self) -> bool:
        return self.player_view is not None and not self.player_view.isHidden()

    def _show_player(self):
        if self.player_shown():
            return
        self.player_view.show()
        sizes = self._split_sizes
        if not sizes:
            total = self.split.width()
            sizes = [total * 2 // 5, total - total * 2 // 5]
        self.split.setSizes(sizes)

    def _play_embedded(self, tid, index, url, title, start, sub_urls, save):
        if self.player_view is not None and self.player_view.video.gl_failed:
            return self._embedded_failed(tid, index)
        view = self._ensure_player_view()
        self.now_playing = (tid, index)
        self._show_player()
        view.play(url, title, start, sub_urls, save)

    def _embedded_failed(self, tid=None, index=None):
        target = (tid, index) if tid is not None else self.now_playing
        self._back_to_library()
        fallback = next((k for k in ("mpv", "vlc") if k in players.available()), None)
        if fallback is None:
            QMessageBox.warning(self, "Player", "The built-in player could not start, and neither "
                                "mpv nor VLC was found.")
            return
        if self.settings.player == "embedded":
            self.settings.player = fallback
            self.settings.save()
            QMessageBox.information(
                self, "Player",
                "The built-in player could not start on this system (OpenGL setup failed). "
                f"Potamos will use {'VLC' if fallback == 'vlc' else 'mpv'} in its own window instead. "
                "You can change this in Settings.")
        if target:
            self.play_file(target[0], target[1], fallback)

    def _back_to_library(self):
        self.now_playing = None
        if self.player_shown():
            self.player_view.hide()
        self.refresh()

    def _set_fullscreen(self, on: bool):
        self.toolbar.setVisible(not on)
        self.statusBar().setVisible(not on)
        if on:
            self.library_page.hide()
            self._was_maximized = self.isMaximized()
            self.showFullScreen()
            return
        self.library_page.show()
        if self._was_maximized:
            self.showMaximized()
        else:
            self.showNormal()
        if self._split_sizes:
            # After the window has its normal size back.
            QTimer.singleShot(0, lambda sizes=self._split_sizes: self.split.setSizes(sizes))

    def _play_external(self, kind, tid, index, url, title, start, sub_urls, sub_paths, save):
        signals = PlayerSignals(self)
        p = players.ExternalPlayer(
            kind, url, title, start, sub_urls, sub_paths,
            on_position=signals.position.emit,
            on_exit=signals.exited.emit,
        )
        signals.position.connect(lambda pos, dur: save(pos, dur))

        def exited(pos, dur, entry=None):
            if pos is not None:
                save(pos, dur or 0.0)
            self.externals = [e for e in self.externals if e[2] is not p]
            signals.deleteLater()
            self.refresh_files()

        signals.exited.connect(exited)
        try:
            p.start()
        except OSError:
            QMessageBox.warning(self, "Player", f"Could not start {kind}.")
            return
        self.externals.append((tid, index, p, signals))
        self.statusBar().showMessage(f"Playing in {'VLC' if kind == 'vlc' else 'mpv'}", 4000)
        self.refresh_files()

    def _stop_players_for(self, tid: str):
        if self.now_playing and self.now_playing[0] == tid and self.player_view is not None:
            self.player_view.stop()
            self._back_to_library()
        for t, _i, p, _s in list(self.externals):
            if t == tid:
                p.stop()

    # ------------------------------------------------------------------ actions

    def handle_args(self, args: list[str]):
        for item in args:
            self.add_item(item)
        if not args:
            self.raise_()
            self.activateWindow()

    def add_item(self, item: str) -> str | None:
        try:
            tid, new = self.engine.add(item)
        except (OSError, ValueError, RuntimeError):
            QMessageBox.warning(self, "Could not open", "This is not a torrent file or magnet link Potamos can open.")
            return None
        self.statusBar().showMessage("" if new else "Already in the library", 5000)
        self.refresh()
        self.select_torrent(tid)
        return tid

    def open_torrent(self):
        for path in dialogs.pick_torrent_files(self):
            self.add_item(path)

    def open_magnet(self):
        dlg = dialogs.MagnetDialog(self)
        if dlg.exec():
            for link in dlg.links():
                self.add_item(link)

    def open_settings(self):
        dlg = dialogs.SettingsDialog(self.settings, self)
        if dlg.exec():
            new = dlg.result_settings()
            new.save()
            self.settings = new
            self.engine.apply_settings(new)
            self.statusBar().showMessage("Settings saved", 3000)

    def _set_paused(self, tid: str, paused: bool):
        self.engine.set_paused(tid, paused)
        self.refresh()

    def toggle_pause_current(self):
        if self.current_tid:
            st = self.engine.status(self.current_tid)
            if st:
                self._set_paused(self.current_tid, not st.paused)

    def delete_current(self):
        if self.current_tid:
            self.delete_torrent(self.current_tid)

    def delete_torrent(self, tid: str):
        st = self.engine.status(tid)
        if st is None:
            return
        ok, with_source = dialogs.confirm_delete(self, st.name, self.engine.source_path(tid))
        if not ok:
            return
        self._stop_players_for(tid)
        self.server.revoke(tid)
        self.engine.delete(tid, delete_source=with_source)
        if tid == self.current_tid:
            self._show_files(None)
        self.refresh()

    # ------------------------------------------------------------------ window

    def dragEnterEvent(self, event):  # noqa: N802
        md = event.mimeData()
        if (md.hasUrls() and any(u.toLocalFile().endswith(".torrent") or u.scheme() == "magnet" for u in md.urls())) \
                or (md.hasText() and md.text().strip().lower().startswith("magnet:")):
            event.acceptProposedAction()

    def dropEvent(self, event):  # noqa: N802
        md = event.mimeData()
        items = []
        if md.hasUrls():
            for u in md.urls():
                if u.scheme() == "magnet":
                    items.append(u.toString())
                elif u.toLocalFile().endswith(".torrent"):
                    items.append(u.toLocalFile())
        elif md.hasText():
            items = [ln.strip() for ln in md.text().splitlines() if ln.strip().lower().startswith("magnet:")]
        for item in items:
            self.add_item(item)
        event.acceptProposedAction()

    def closeEvent(self, event):  # noqa: N802
        self.timer.stop()
        if self.player_view is not None:
            self.player_view.shutdown()
        for _t, _i, p, _s in list(self.externals):
            p.stop()
        event.accept()
