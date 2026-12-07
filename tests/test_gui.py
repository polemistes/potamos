"""Steps 3-6 through the real window, on Qt's off-screen platform."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import TORRENT_NAME, connect, find_traces

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    import locale
    locale.setlocale(locale.LC_NUMERIC, "C")
    return app


def pump(qapp, cond, timeout=30.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
def window(qapp, home, engine_factory, monkeypatch):
    from potamos import privacy
    from potamos.settings import Settings
    from potamos.streamer import StreamServer
    from potamos.ui.bridge import EngineBridge
    from potamos.ui.mainwindow import MainWindow

    privacy.redirect_qt_settings()
    bridge = EngineBridge()
    engine = engine_factory(listener=bridge)
    server = StreamServer(engine)
    win = MainWindow(engine, server, bridge, Settings.load())
    # Not shown: on Qt's off-screen platform a shown OpenGL widget has no
    # usable GL. Unshown, the player renders through grabFramebuffer().
    yield win
    win.close()
    if win.player_view is not None:
        win.player_view.deleteLater()
    server.close()
    qapp.processEvents()


def _file(win, tid, suffix):
    return next(f for f in win.engine.files(tid) if f.path.endswith(suffix))


def test_open_shows_files_then_download(qapp, window, swarm):
    win = window
    win.handle_args([str(swarm.torrent_path)])
    pump(qapp, lambda: win.current_tid is not None, what="selection")
    tid = win.current_tid
    assert win.library.topLevelItemCount() == 1
    assert win.header.text() == TORRENT_NAME
    names = [win.files.topLevelItem(i).text(1) for i in range(win.files.topLevelItemCount())]
    assert names[:2] == ["Zebra.Quokka.S01E01.mkv", "Zebra.Quokka.S01E02.mkv"]
    assert len(names) == 5
    # opening the same torrent again does not add a second entry
    win.handle_args([str(swarm.torrent_path)])
    assert win.library.topLevelItemCount() == 1

    connect(win.engine, tid, swarm)
    ep2 = _file(win, tid, "S01E02.mkv")
    item = win.file_items[ep2.index]
    from PySide6.QtCore import Qt
    item.setCheckState(1, Qt.CheckState.Checked)  # ticking a video ticks its subtitles too
    sub = _file(win, tid, "S01E02.no.srt")
    assert win.file_items[sub.index].checkState(1) == Qt.CheckState.Checked
    assert win.download_btn.isEnabled()
    win.apply_selection()
    pump(qapp, lambda: _file(win, tid, "S01E02.mkv").downloaded, 60, "download")
    win.refresh()
    assert "Downloaded" in win.file_items[ep2.index].text(4)
    assert "Not selected" in win.file_items[_file(win, tid, "S01E01.mkv").index].text(4)


def test_embedded_player_streams_seeks_resumes_and_delete(qapp, window, swarm, home, monkeypatch):
    from potamos.ui import dialogs, player

    if not player.available():
        pytest.skip("libmpv not available")
    win = window
    win.handle_args([str(swarm.torrent_path)])
    pump(qapp, lambda: win.current_tid is not None)
    tid = win.current_tid
    connect(win.engine, tid, swarm)
    ep1 = _file(win, tid, "S01E01.mkv")

    win.play_file(tid, ep1.index, "embedded")
    view = win.player_view
    assert win.player_shown() and win.library_page.isVisibleTo(win)
    view.video.grabFramebuffer()  # off-screen: create the GL context by hand
    m = view.video.mpv

    def advance(t):
        def ok():
            view.video.grabFramebuffer()
            return (m.time_pos or 0) >= t
        return ok

    pump(qapp, advance(1.0), 30, "playback")
    img = view.video.grabFramebuffer()
    colours = {img.pixelColor(x, img.height() // 2).name() for x in range(0, img.width(), 8)}
    assert len(colours) > 4, "the video should be drawn into the widget"
    tracks = m.track_list
    assert any(t["type"] == "sub" and t.get("external") and t.get("selected") for t in tracks), \
        "the subtitle next to the video is loaded and shown"
    assert any(t["type"] == "audio" for t in tracks)
    assert view.subtitle.count() >= 2 and view.audio.count() >= 2

    # seek well ahead, past what had been downloaded
    m.command("seek", 15, "absolute")
    pump(qapp, advance(15.5), 30, "seek")
    view.stop_and_back()
    assert not win.player_shown()
    saved = win.engine.get_position(tid, ep1.index)
    assert saved is not None and saved >= 15

    # resume where we left off
    win.play_file(tid, ep1.index, "embedded")
    pump(qapp, advance(saved), 30, "resume")
    view.stop_and_back()

    # delete through the window
    monkeypatch.setattr(dialogs, "confirm_delete", lambda *a: (True, False))
    win.delete_torrent(tid)
    pump(qapp, lambda: win.library.topLevelItemCount() == 0 and not win.engine.ids(), 20, "delete")
    ih = swarm.info.info_hashes()
    hits = find_traces(home, [TORRENT_NAME, "zebra", "quokka", tid, str(ih.v1)], [ih.v1.to_bytes()])
    assert hits == []


@pytest.fixture
def player_view(qapp):
    from potamos.ui import player

    if not player.available():
        pytest.skip("libmpv not available")
    view = player.PlayerView()
    view.resize(960, 540)
    yield view
    view.shutdown()
    view.deleteLater()
    qapp.processEvents()


def test_click_on_seek_bar_jumps_there(qapp, player_view):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    view = player_view
    seeks = []
    view._command = lambda *args: seeks.append(args)
    view._duration = 100.0
    bar = view.seek
    bar.resize(1000, max(bar.sizeHint().height(), 20))
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     QPoint(750, bar.height() // 2))
    assert len(seeks) == 1
    cmd, target, how = seeks[0]
    assert (cmd, how) == ("seek", "absolute")
    assert 70 < target < 80, "a click seeks to the point clicked, not by a page step"
    assert not view._seeking


def test_fullscreen_controls_show_only_at_the_bottom(qapp, player_view, monkeypatch):
    from PySide6.QtCore import QPoint
    from potamos.ui import player

    view = player_view
    now = [100.0]
    view._clock = lambda: now[0]
    cursor = [QPoint(480, 100)]
    monkeypatch.setattr(player.QCursor, "pos", staticmethod(lambda: view.mapToGlobal(cursor[0])))
    changed = []
    view.fullscreen_changed.connect(changed.append)

    view.toggle_fullscreen()
    assert changed == [True]
    assert view.layout().indexOf(view.controls) == -1, "the video keeps the whole screen"
    assert view.controls.isHidden(), "no controls while the pointer is away from the bottom"

    def tick(t, pos=None):
        now[0] = t
        if pos is not None:
            cursor[0] = pos
        view._fullscreen_tick()

    tick(101.0, QPoint(480, 300))
    assert view.controls.isHidden(), "moving over the video does not bring them up"
    tick(101.5, QPoint(480, view.height() - 5))
    assert not view.controls.isHidden()
    geo = view.controls.geometry()
    assert geo.bottom() == view.height() - 1 and geo.width() == view.width()
    tick(103.0)
    assert not view.controls.isHidden(), "they stay while the pointer is on them"
    tick(103.1, QPoint(480, 200))
    tick(104.9)
    assert not view.controls.isHidden(), "they linger after the pointer leaves"
    tick(105.2)
    assert view.controls.isHidden(), "and go two seconds later"

    view.toggle_fullscreen()
    assert changed == [True, False]
    assert view.layout().indexOf(view.controls) >= 0 and not view.controls.isHidden()


@pytest.mark.skipif(not __import__("shutil").which("mpv"), reason="mpv not installed")
def test_external_mpv_reports_position(qapp, window, swarm, home, tmp_path, monkeypatch):
    # Make the external mpv silent and invisible for the test.
    mpv_home = tmp_path / "mpvhome"
    mpv_home.mkdir()
    (mpv_home / "mpv.conf").write_text("vo=null\nao=null\n")
    monkeypatch.setenv("MPV_HOME", str(mpv_home))
    win = window
    win.handle_args([str(swarm.torrent_path)])
    pump(qapp, lambda: win.current_tid is not None)
    tid = win.current_tid
    connect(win.engine, tid, swarm)
    ep2 = _file(win, tid, "S01E02.mkv")
    win.engine.set_position(tid, ep2.index, 5.0)
    seen = []
    win.play_file(tid, ep2.index, "mpv")
    assert win.externals
    p = win.externals[0][2]
    assert any(a.startswith("--start=5") for a in p.command())
    assert "--save-position-on-quit=no" in p.command()
    assert not any("Zebra" in a for a in p.command() if a.startswith("http") or a.startswith("--sub-file"))
    pump(qapp, lambda: (seen.append(p.position) or True) and p.position and p.position >= 6, 30, "position")
    pump(qapp, lambda: not win.externals, 30, "mpv exits at the end")
    # played to the end, so the saved position is cleared
    assert win.engine.get_position(tid, ep2.index) is None
    assert not (home / ".local/state/mpv").exists()


def test_single_instance_forwards_arguments(qapp, home):
    from potamos.single_instance import SingleInstance

    first = SingleInstance()
    assert first.forward([]) is False
    got = []
    first.received.connect(got.append)
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "from PySide6.QtCore import QCoreApplication\n"
        "app = QCoreApplication([])\n"
        "from potamos.single_instance import SingleInstance\n"
        "print(SingleInstance().forward(['magnet:?xt=urn:btih:' + 'cd' * 20]))\n" % str(ROOT)
    )
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=os.environ.copy())
    pump(qapp, lambda: proc.poll() is not None, 20, "second instance")
    assert proc.stdout.read().strip() == "True"
    pump(qapp, lambda: got, 5, "message")
    assert got == [["magnet:?xt=urn:btih:" + "cd" * 20]]


@pytest.mark.skipif(not __import__("shutil").which("mpv"), reason="mpv not installed")
def test_embedded_failure_falls_back_to_external(qapp, window, swarm, tmp_path, monkeypatch):
    """When OpenGL cannot be set up (here: a shown window on the off-screen
    platform), the file plays in external mpv and the setting switches."""
    from PySide6.QtWidgets import QMessageBox

    mpv_home = tmp_path / "mpvhome"
    mpv_home.mkdir()
    (mpv_home / "mpv.conf").write_text("vo=null\nao=null\n")
    monkeypatch.setenv("MPV_HOME", str(mpv_home))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    win = window
    win.show()
    win.handle_args([str(swarm.torrent_path)])
    pump(qapp, lambda: win.current_tid is not None)
    tid = win.current_tid
    connect(win.engine, tid, swarm)
    ep2 = _file(win, tid, "S01E02.mkv")
    win.play_file(tid, ep2.index, "embedded")
    pump(qapp, lambda: win.externals, 20, "fallback to mpv")
    assert not win.player_shown()
    assert win.settings.player == "mpv"
    for _t, _i, p, _s in win.externals:
        p.stop()
    pump(qapp, lambda: not win.externals, 10)
