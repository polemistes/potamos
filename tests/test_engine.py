"""Step 1: the engine."""

from __future__ import annotations

import json

import libtorrent as lt

from conftest import TORRENT_NAME, connect, wait_until
from potamos import paths
from potamos.engine import FileEntry, subtitles_for


def _by_name(files, suffix):
    return next(f for f in files if f.path.endswith(suffix))


def test_add_lists_files_and_downloads_nothing(engine_factory, swarm):
    e = engine_factory()
    tid, new = e.add_torrent_file(swarm.torrent_path)
    assert new
    files = e.files(tid)
    names = [f.path.rsplit("/", 1)[-1] for f in files]
    # videos first
    assert names[:2] == ["Zebra.Quokka.S01E01.mkv", "Zebra.Quokka.S01E02.mkv"]
    assert len(files) == 5
    assert all(f.priority == 0 for f in files)
    connect(e, tid, swarm)
    import time
    time.sleep(1.5)
    st = e.status(tid)
    assert st.wanted == 0 and st.wanted_done == 0
    assert st.state == "Nothing selected"
    # nothing written in the data folder
    data_dir = e.data_dir(tid)
    assert not data_dir.exists() or not any(p.is_file() and p.stat().st_size for p in data_dir.rglob("*"))
    # the id is random, not the info-hash
    assert str(swarm.info.info_hashes().v1) not in tid


def test_duplicate_add_returns_existing(engine_factory, swarm):
    e = engine_factory()
    tid, new = e.add_torrent_file(swarm.torrent_path)
    tid2, new2 = e.add_torrent_data(swarm.data)
    assert new and not new2 and tid == tid2
    uri = lt.make_magnet_uri(swarm.info)
    tid3, new3 = e.add_magnet(uri)
    assert tid3 == tid and not new3
    assert e.ids() == [tid]


def test_download_selection_and_restore(engine_factory, swarm):
    e = engine_factory()
    tid, _ = e.add_torrent_file(swarm.torrent_path)
    files = e.files(tid)
    ep1 = _by_name(files, "S01E01.mkv")
    srt = _by_name(files, "S01E01.en.srt")
    e.set_selection(tid, [ep1.index, srt.index])
    connect(e, tid, swarm)
    wait_until(lambda: all(f.downloaded for f in e.files(tid) if f.index in (ep1.index, srt.index)),
               60, what="selected files")
    files = {f.index: f for f in e.files(tid)}
    assert files[ep1.index].downloaded and files[srt.index].downloaded
    assert not _by_name(files.values(), "S01E02.mkv").downloaded
    loc = e.file_location(tid, ep1.index)
    assert loc.path.read_bytes() == swarm.source(ep1.path)
    # data lives under <download dir>/<id>/
    assert loc.path.is_relative_to(paths.default_download_dir() / tid)
    e.set_position(tid, ep1.index, 42.5)
    e.shutdown()

    state = paths.torrents_state_root() / tid
    assert (state / "resume.dat").exists()
    assert json.loads((state / "meta.json").read_text())["id"] == tid

    e2 = engine_factory()
    assert e2.ids() == [tid]
    wait_until(lambda: e2.status(tid).state not in ("Checking",), 20, what="check")
    files2 = {f.index: f for f in e2.files(tid)}
    assert files2[ep1.index].downloaded and files2[ep1.index].priority > 0
    assert files2[_by_name(files2.values(), "S01E02.mkv").index].priority == 0
    assert e2.get_position(tid, ep1.index) == 42.5


def test_magnet_fetches_metadata_without_downloading(engine_factory, swarm):
    e = engine_factory()
    got = []

    class L:
        def on_metadata(self, tid):
            got.append(tid)

    e.listener = L()
    tid, new = e.add_magnet(lt.make_magnet_uri(swarm.info))
    assert new
    assert e.files(tid) == []
    connect(e, tid, swarm)
    wait_until(lambda: got, 30, what="metadata")
    files = e.files(tid)
    assert len(files) == 5 and all(f.priority == 0 for f in files)
    assert e.status(tid).name == TORRENT_NAME
    e.shutdown()
    # restored from resume data with metadata, no peer needed
    e2 = engine_factory()
    assert len(e2.files(tid)) == 5


def test_pause_resume(engine_factory, swarm):
    e = engine_factory()
    tid, _ = e.add_torrent_file(swarm.torrent_path)
    e.set_paused(tid, True)
    assert e.status(tid).paused and e.status(tid).state == "Paused"
    e.set_paused(tid, False)
    assert not e.status(tid).paused


def test_subtitles_for():
    files = [
        FileEntry(0, "R/Show.E01.mkv", 10, 0, 0),
        FileEntry(1, "R/Show.E02.mkv", 10, 0, 0),
        FileEntry(2, "R/Show.E01.en.srt", 1, 0, 0),
        FileEntry(3, "R/Subs/Show.E02.no.srt", 1, 0, 0),
        FileEntry(4, "R/Subs/Show.E01/2_English.srt", 1, 0, 0),
        FileEntry(5, "R/other.srt", 1, 0, 0),
        FileEntry(6, "Single/Movie.mp4", 10, 0, 0),
        FileEntry(7, "Single/whatever.ass", 1, 0, 0),
    ]
    assert subtitles_for(files, files[0]) == [2, 4]
    assert subtitles_for(files, files[1]) == [3]
    assert subtitles_for(files, files[6]) == [7]


def test_seeds_kept_while_nothing_is_selected(engine_factory, swarm):
    """Regression: with nothing selected the torrent counts as finished, and
    libtorrent used to drop its seeds; clicking a file a few seconds later
    then stalled with no peers."""
    import time
    e = engine_factory()
    tid, _ = e.add_torrent_file(swarm.torrent_path)
    connect(e, tid, swarm)
    time.sleep(4)
    ep2 = _by_name(e.files(tid), "S01E02.mkv")
    needed = e.prepare_stream(tid, ep2.index)
    wait_until(lambda: not e.missing_pieces(tid, needed), 15, what="pieces after a pause")
