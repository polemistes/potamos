"""The embedded player: libmpv drawing through its OpenGL render API into a
QOpenGLWidget. (mpv's --wid embedding only works on X11; this works on
Wayland and X11 alike.)

mpv is configured so it writes nothing of its own: no config, no watch-later
files, no watch history. Positions are handed back to Potamos, which keeps
them in the torrent's state directory.
"""

from __future__ import annotations

import locale
import time
from typing import Callable

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QCursor, QKeySequence, QOpenGLContext
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import (
    QApplication, QComboBox, QHBoxLayout, QLabel, QProxyStyle, QSizePolicy, QSlider,
    QStyle, QToolButton, QVBoxLayout, QWidget,
)

from .. import log, paths

LOG = log.get("player")

try:
    import mpv  # python-mpv, loads libmpv
    MPV_ERROR = ""
except Exception as exc:  # pragma: no cover - depends on the system
    mpv = None
    MPV_ERROR = type(exc).__name__


def available() -> bool:
    return mpv is not None


def _get_proc_address(_ctx, name):
    ctx = QOpenGLContext.currentContext()
    if ctx is None:
        return 0
    return int(ctx.getProcAddress(name) or 0)


_PROC = mpv.MpvGlGetProcAddressFn(_get_proc_address) if mpv else None


def fmt_time(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class _JumpToClickStyle(QProxyStyle):
    """Makes a left click on a slider's groove move the knob to that point
    (and keep dragging from there), instead of stepping a page."""

    def styleHint(self, hint, option=None, widget=None, returnData=None):  # noqa: N802
        if hint == QStyle.StyleHint.SH_Slider_AbsoluteSetButtons:
            return Qt.MouseButton.LeftButton.value
        return super().styleHint(hint, option, widget, returnData)


class MpvWidget(QOpenGLWidget):
    frame_ready = Signal()
    prop_changed = Signal(str, object)
    file_loaded = Signal()
    render_failed = Signal()

    OBSERVED = ("time-pos", "duration", "pause", "track-list", "paused-for-cache",
                "eof-reached", "volume", "mute", "cache-buffering-state")

    def __init__(self, parent=None):
        super().__init__(parent)
        locale.setlocale(locale.LC_NUMERIC, "C")  # libmpv requires it
        scratch = paths.runtime_dir() / "mpv-embedded"
        scratch.mkdir(mode=0o700, exist_ok=True)
        self.mpv = mpv.MPV(
            vo="libmpv",
            input_default_bindings=False,
            input_vo_keyboard=False,
            osc=False,
            ytdl=False,
            save_position_on_quit=False,
            resume_playback=False,
            watch_later_dir=str(scratch),
            keep_open="yes",
            hwdec="auto-safe",
            network_timeout=600,
            cache="yes",
            demuxer_max_bytes="200MiB",
            demuxer_readahead_secs=30,
            sub_auto="no",
            audio_file_auto="no",
        )
        try:
            self.mpv["save-watch-history"] = False
        except Exception:
            pass
        self._ctx = None
        self.alive = True
        self.gl_failed = False
        self.frame_ready.connect(self.update, Qt.ConnectionType.QueuedConnection)
        for name in self.OBSERVED:
            self.mpv.observe_property(name, self._observer)

        @self.mpv.event_callback("file-loaded")
        def _loaded(_event):
            if self.alive:
                self.file_loaded.emit()

        self.setMouseTracking(True)
        self.setMinimumSize(320, 180)

    def _observer(self, name, value):  # mpv's event thread
        if self.alive:
            self.prop_changed.emit(name, value)

    def initializeGL(self):  # noqa: N802
        try:
            self._ctx = mpv.MpvRenderContext(
                self.mpv, "opengl", opengl_init_params={"get_proc_address": _PROC})
        except Exception:
            LOG.error("the embedded player could not set up OpenGL", exc_info=True)
            self.gl_failed = True
            QTimer.singleShot(0, self.render_failed.emit)
            return
        self._ctx.update_cb = self.frame_ready.emit

    def paintGL(self):  # noqa: N802
        if self._ctx is None or not self.alive:
            return
        ratio = self.devicePixelRatioF()
        self._ctx.render(
            flip_y=True,
            opengl_fbo={"w": int(self.width() * ratio), "h": int(self.height() * ratio),
                        "fbo": self.defaultFramebufferObject()},
        )

    def shutdown(self):
        if not self.alive:
            return
        self.alive = False
        try:
            if self._ctx is not None:
                self.makeCurrent()
                self._ctx.free()
                self._ctx = None
                self.doneCurrent()
            self.mpv.terminate()
        except Exception:
            LOG.warning("error while closing the player", exc_info=True)


class PlayerView(QWidget):
    """The player pane: video, seek bar, track selection, fullscreen.

    In fullscreen the controls float over the bottom of the video. They are
    hidden until the pointer enters that strip, and stay for CONTROLS_LINGER
    seconds after it leaves.
    """

    back_requested = Signal()
    fullscreen_changed = Signal(bool)
    failed = Signal()  # OpenGL could not be set up; play elsewhere

    SAVE_INTERVAL_MS = 10_000
    CONTROLS_LINGER = 2.0  # seconds the fullscreen controls stay after the pointer leaves
    CURSOR_IDLE = 2.5  # seconds without motion before the pointer is hidden over the video

    def __init__(self, parent=None):
        super().__init__(parent)
        self.video = MpvWidget(self)
        self.video.prop_changed.connect(self._on_prop)
        self.video.file_loaded.connect(self._on_loaded)
        self.video.render_failed.connect(self._render_failed)
        self.video.installEventFilter(self)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._duration = 0.0
        self._position = 0.0
        self._seeking = False
        self._fullscreen = False
        self._save: Callable[[float | None, float], None] | None = None
        self._subs: list[str] = []
        self._start: float | None = None
        self._ended = False
        self._clock = time.monotonic
        self._last_motion = 0.0
        self._last_cursor: QPoint | None = None
        self._controls_until = 0.0

        st = self.style()
        self.title = QLabel()
        self.title.setStyleSheet("font-weight: bold; padding: 2px 6px;")
        self.back_btn = self._button(st.standardIcon(QStyle.StandardPixmap.SP_TitleBarCloseButton),
                                     "Close the player (Esc)")
        self.back_btn.clicked.connect(self.stop_and_back)
        self.play_btn = self._button(st.standardIcon(QStyle.StandardPixmap.SP_MediaPause), "Play/pause (Space)")
        self.play_btn.clicked.connect(self.toggle_pause)
        self.pos_label = QLabel("--:--")
        self.dur_label = QLabel("--:--")
        self.seek = QSlider(Qt.Orientation.Horizontal)
        self.seek.setRange(0, 10_000)
        self._seek_style = _JumpToClickStyle()
        self._seek_style.setParent(self.seek)
        self.seek.setStyle(self._seek_style)
        self.seek.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.seek.sliderPressed.connect(self._seek_pressed)
        self.seek.sliderReleased.connect(self._seek_released)
        self.seek.sliderMoved.connect(self._seek_moved)
        self.seek.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.status = QLabel()
        self.status.setStyleSheet("color: palette(mid); padding: 0 6px;")
        self.audio = QComboBox()
        self.audio.setToolTip("Audio track (A)")
        self.audio.activated.connect(self._audio_chosen)
        self.subtitle = QComboBox()
        self.subtitle.setToolTip("Subtitles (S)")
        self.subtitle.activated.connect(self._sub_chosen)
        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setRange(0, 130)
        self.volume.setFixedWidth(90)
        self.volume.setToolTip("Volume (9/0, M to mute)")
        self.volume.valueChanged.connect(lambda v: setattr(self.video.mpv, "volume", v))
        self.mute_btn = self._button(st.standardIcon(QStyle.StandardPixmap.SP_MediaVolume), "Mute (M)")
        self.mute_btn.clicked.connect(lambda: setattr(self.video.mpv, "mute", not self.video.mpv.mute))
        self.full_btn = self._button(st.standardIcon(QStyle.StandardPixmap.SP_TitleBarMaxButton), "Fullscreen (F)")
        self.full_btn.clicked.connect(self.toggle_fullscreen)

        self.controls = QWidget(self)
        self.controls.setAutoFillBackground(True)  # opaque when it floats over the video
        row1 = QHBoxLayout()
        row1.setContentsMargins(4, 2, 4, 0)
        row1.addWidget(self.title, 1)
        row1.addWidget(self.status)
        row1.addWidget(self.back_btn)
        row2 = QHBoxLayout()
        row2.setContentsMargins(4, 0, 4, 4)
        row2.addWidget(self.play_btn)
        row2.addWidget(self.pos_label)
        row2.addWidget(self.seek, 1)
        row2.addWidget(self.dur_label)
        row2.addSpacing(8)
        row2.addWidget(QLabel("Audio"))
        row2.addWidget(self.audio)
        row2.addWidget(QLabel("Subtitles"))
        row2.addWidget(self.subtitle)
        row2.addWidget(self.mute_btn)
        row2.addWidget(self.volume)
        row2.addWidget(self.full_btn)
        box = QVBoxLayout(self.controls)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        box.addLayout(row1)
        box.addLayout(row2)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.video, 1)
        layout.addWidget(self.controls)

        self._save_timer = QTimer(self)
        self._save_timer.setInterval(self.SAVE_INTERVAL_MS)
        self._save_timer.timeout.connect(self._save_position)
        self._hide_timer = QTimer(self)
        self._hide_timer.setInterval(100)
        self._hide_timer.timeout.connect(self._fullscreen_tick)

        self._add_shortcuts()

    def _button(self, icon, tip) -> QToolButton:
        b = QToolButton()
        b.setIcon(icon)
        b.setToolTip(tip)
        b.setAutoRaise(True)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return b

    def _add_shortcuts(self):
        m = self.video.mpv
        keys = {
            "Space": self.toggle_pause,
            "K": self.toggle_pause,
            "F": self.toggle_fullscreen,
            "F11": self.toggle_fullscreen,
            "Escape": self._escape,
            "Left": lambda: self.seek_relative(-5),
            "Right": lambda: self.seek_relative(5),
            "Shift+Left": lambda: self.seek_relative(-1),
            "Shift+Right": lambda: self.seek_relative(1),
            "Down": lambda: self.seek_relative(-60),
            "Up": lambda: self.seek_relative(60),
            "Home": lambda: self._command("seek", 0, "absolute"),
            "M": lambda: setattr(m, "mute", not m.mute),
            "9": lambda: self.volume.setValue(self.volume.value() - 5),
            "0": lambda: self.volume.setValue(self.volume.value() + 5),
            "A": lambda: self._command("cycle", "audio"),
            "S": lambda: self._command("cycle", "sub"),
        }
        for key, fn in keys.items():
            act = QAction(self)
            act.setShortcut(QKeySequence(key))
            act.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            act.triggered.connect(fn)
            self.addAction(act)

    # ---------------------------------------------------------------- control

    def play(self, url: str, title: str, start: float | None, subtitle_urls: list[str],
             save: Callable[[float | None, float], None]) -> None:
        self._save_position()
        self._save = save
        self._subs = subtitle_urls
        self._start = start
        self._ended = False
        self._duration = 0.0
        self._position = start or 0.0
        self.title.setText(title)
        self.status.setText(f"Resuming at {fmt_time(start)}" if start else "Opening…")
        self.audio.clear()
        self.subtitle.clear()
        m = self.video.mpv
        opts = {"force-media-title": title}
        if start:
            opts["start"] = f"{start:.1f}"
        m.loadfile(url, **opts)
        m.pause = False
        self.volume.blockSignals(True)
        self.volume.setValue(int(m.volume or 100))
        self.volume.blockSignals(False)
        self._save_timer.start()
        self.setFocus()

    def stop(self) -> None:
        """Stop playback, saving the position."""
        self._save_position()
        self._save = None
        self._save_timer.stop()
        self._command("stop")
        if self._fullscreen:
            self.toggle_fullscreen()

    def stop_and_back(self) -> None:
        self.stop()
        self.back_requested.emit()

    def toggle_pause(self) -> None:
        m = self.video.mpv
        if self._ended:
            self._ended = False
            self._command("seek", 0, "absolute")
        m.pause = not m.pause

    def seek_relative(self, seconds: float) -> None:
        self._command("seek", seconds, "relative")

    def toggle_fullscreen(self) -> None:
        self._fullscreen = not self._fullscreen
        layout = self.layout()
        if self._fullscreen:
            # Take the controls out of the layout so the video keeps the whole
            # screen; they float over its bottom edge when shown.
            layout.removeWidget(self.controls)
            self.controls.hide()
            self._controls_until = 0.0
            self._last_cursor = None
            self._last_motion = self._clock()
            self._hide_timer.start()
        else:
            self._hide_timer.stop()
            layout.addWidget(self.controls)
            self.controls.show()
            self.video.unsetCursor()
        self.fullscreen_changed.emit(self._fullscreen)
        if self._fullscreen:
            self._fullscreen_tick()

    @property
    def fullscreen(self) -> bool:
        return self._fullscreen

    def shutdown(self) -> None:
        self.stop()
        self.video.shutdown()

    def _render_failed(self):
        self.stop()
        self.failed.emit()

    def _escape(self):
        if self._fullscreen:
            self.toggle_fullscreen()
        else:
            self.stop_and_back()

    def _command(self, *args):
        if not self.video.alive:
            return
        try:
            self.video.mpv.command(*args)
        except Exception:
            pass  # e.g. seeking with nothing loaded

    # ---------------------------------------------------------------- events

    def eventFilter(self, obj, event):  # noqa: N802
        if obj is self.video:
            t = event.type()
            if t == QEvent.Type.MouseButtonDblClick:
                self.toggle_fullscreen()
                return True
            if t == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                self.toggle_pause()
                return True
            if t == QEvent.Type.Wheel:
                self.seek_relative(5 if event.angleDelta().y() > 0 else -5)
                return True
        return super().eventFilter(obj, event)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if self._fullscreen:
            self._place_controls()

    def _place_controls(self):
        h = self.controls.sizeHint().height()
        self.controls.setGeometry(0, self.height() - h, self.width(), h)
        self.controls.raise_()

    def _fullscreen_tick(self):
        """Show the floating controls while the pointer is in the bottom strip
        where they sit, hide them CONTROLS_LINGER seconds after it leaves, and
        hide the pointer over the video when it rests."""
        if not self._fullscreen:
            return
        now = self._clock()
        pos = self.mapFromGlobal(QCursor.pos())
        if pos != self._last_cursor:
            moved = self._last_cursor is not None
            self._last_cursor = pos
            if moved:
                self._last_motion = now
                self.video.unsetCursor()
        shown = not self.controls.isHidden()
        in_strip = self.rect().contains(pos) and pos.y() >= self.height() - self.controls.sizeHint().height()
        # An open track list may reach above the strip.
        popup = shown and QApplication.activePopupWidget() is not None
        if in_strip or popup:
            self._controls_until = now + self.CONTROLS_LINGER
            if not shown:
                self._place_controls()
                self.controls.show()
        elif shown and now >= self._controls_until:
            self.controls.hide()
        if self.controls.isHidden() and now - self._last_motion > self.CURSOR_IDLE:
            self.video.setCursor(Qt.CursorShape.BlankCursor)

    def _on_loaded(self):
        if not self.video.alive:
            return
        for n, url in enumerate(self._subs):
            try:
                # Select the first subtitle file found next to the video, as
                # mpv does with --sub-file; the others are listed to choose.
                self.video.mpv.command("sub-add", url, "select" if n == 0 else "auto")
            except Exception:
                LOG.warning("could not add a subtitle track")
        self.status.setText("")

    def _on_prop(self, name, value):
        if not self.video.alive:
            return
        if name == "time-pos" and value is not None:
            self._position = float(value)
            self.pos_label.setText(fmt_time(value))
            if not self._seeking and self._duration > 0:
                self.seek.blockSignals(True)
                self.seek.setValue(int(10_000 * value / self._duration))
                self.seek.blockSignals(False)
        elif name == "duration":
            self._duration = float(value or 0)
            self.dur_label.setText(fmt_time(value))
        elif name == "pause":
            icon = QStyle.StandardPixmap.SP_MediaPlay if value else QStyle.StandardPixmap.SP_MediaPause
            self.play_btn.setIcon(self.style().standardIcon(icon))
            if value:
                self._save_position()
        elif name == "track-list":
            self._fill_tracks(value or [])
        elif name == "paused-for-cache":
            self.status.setText("Buffering…" if value else "")
        elif name == "cache-buffering-state":
            if value is not None and self.video.mpv.paused_for_cache:
                self.status.setText(f"Buffering… {value}%")
        elif name == "eof-reached" and value:
            self._ended = True
            if self._save:
                self._save(None, self._duration)
            self.status.setText("Finished")
        elif name == "mute":
            icon = QStyle.StandardPixmap.SP_MediaVolumeMuted if value else QStyle.StandardPixmap.SP_MediaVolume
            self.mute_btn.setIcon(self.style().standardIcon(icon))

    def _fill_tracks(self, tracks):
        def label(t):
            parts = [str(t.get("id"))]
            if t.get("lang"):
                parts.append(t["lang"])
            if t.get("title"):
                parts.append(t["title"])
            if t.get("codec"):
                parts.append(f"({t['codec']})")
            if t.get("external"):
                parts.append("[file]")
            return " ".join(parts)

        for combo, kind, allow_off in ((self.audio, "audio", True), (self.subtitle, "sub", True)):
            combo.blockSignals(True)
            combo.clear()
            if allow_off:
                combo.addItem("Off", "no")
            current = 0
            for t in tracks:
                if t.get("type") != kind:
                    continue
                combo.addItem(label(t), t.get("id"))
                if t.get("selected"):
                    current = combo.count() - 1
            combo.setCurrentIndex(current)
            combo.setEnabled(combo.count() > 1)
            combo.blockSignals(False)

    def _audio_chosen(self, index):
        self.video.mpv.aid = self.audio.itemData(index)

    def _sub_chosen(self, index):
        self.video.mpv.sid = self.subtitle.itemData(index)

    def _seek_pressed(self):
        # A click on the groove has already moved the knob to the click point.
        self._seeking = True
        self._seek_moved(self.seek.sliderPosition())

    def _seek_moved(self, value):
        if self._duration:
            self.pos_label.setText(fmt_time(self._duration * value / 10_000))

    def _seek_released(self):
        self._seeking = False
        if self._duration:
            self._command("seek", self._duration * self.seek.value() / 10_000, "absolute")

    def _save_position(self):
        if self._save and not self._ended and self._position > 0:
            self._save(self._position, self._duration)
