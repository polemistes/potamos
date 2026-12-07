"""Deleting a torrent leaves no trace.

The plan's acceptance test: open a torrent, download part of it, delete it,
then search the app's data, config, cache and state directories (here: the
whole scratch home, which holds all of them plus the download folder) for the
torrent's name, its file names and its info-hashes.
"""

from __future__ import annotations

import http.client
import threading
from pathlib import Path
from urllib.parse import quote, urlparse

from conftest import TORRENT_NAME, connect, find_traces, wait_until
from potamos import paths
from potamos.streamer import StreamServer


def _needles(swarm, tid):
    ih = swarm.info.info_hashes()
    text = [TORRENT_NAME, "zebra", "quokka", "kvokka", tid]
    raw = []
    if ih.has_v1():
        text.append(str(ih.v1))
        raw.append(ih.v1.to_bytes())
    if ih.has_v2():
        text += [str(ih.v2), str(ih.v2)[:40]]
        raw.append(ih.v2.to_bytes())
    return text, raw


def _xbel(entries: list[Path]) -> str:
    items = "".join(
        f'  <bookmark href="file://{quote(str(p))}" added="2026-12-06T10:00:00Z" '
        f'modified="2026-12-06T10:00:00Z" visited="2026-12-06T10:00:00Z">\n'
        f'    <info>\n      <metadata owner="http://freedesktop.org">\n'
        f'        <mime:mime-type type="application/x-bittorrent"/>\n'
        f'      </metadata>\n    </info>\n  </bookmark>\n'
        for p in entries)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<xbel version="1.0" xmlns:bookmark="http://www.freedesktop.org/standards/desktop-bookmarks"'
            ' xmlns:mime="http://www.freedesktop.org/standards/shared-mime-info">\n'
            f'{items}</xbel>\n')


def _read_range(url, rng):
    u = urlparse(url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=60)
    c.request("GET", u.path, headers={"Range": rng})
    r = c.getresponse()
    data = r.read()
    c.close()
    return data


def test_delete_leaves_no_trace(home, engine_factory, hybrid_swarm):
    swarm = hybrid_swarm
    e = engine_factory()
    tid, _ = e.add_torrent_file(swarm.torrent_path)
    connect(e, tid, swarm)
    files = e.files(tid)
    ep1 = next(f for f in files if f.path.endswith("S01E01.mkv"))
    ep2 = next(f for f in files if f.path.endswith("S01E02.mkv"))

    # download one episode fully
    e.set_selection(tid, [ep2.index])
    wait_until(lambda: next(f for f in e.files(tid) if f.index == ep2.index).downloaded, 60,
               what="episode 2")
    # stream part of the other one
    server = StreamServer(e)
    url = server.url(tid, ep1.index)
    assert _read_range(url, "bytes=0-200000") == swarm.source(ep1.path)[:200001]
    e.set_position(tid, ep1.index, 120.0)

    # restart, so state is written to disk and read back
    e.shutdown()
    server.close()
    e = engine_factory()
    assert e.ids() == [tid]
    connect(e, tid, swarm)

    # the desktop's recent-files list knows about the torrent file and a video
    data_file = e.file_location(tid, ep2.index).path
    unrelated = home / "Documents" / "letter.odt"
    xbel = paths.recently_used_xbel()
    xbel.parent.mkdir(parents=True, exist_ok=True)
    xbel.write_text(_xbel([swarm.torrent_path, data_file, unrelated]))

    text, raw = _needles(swarm, tid)
    before = find_traces(home, text, raw)
    assert any("resume.dat" in h for h in before), "sanity: the search must find the live state"
    assert any("recently-used.xbel" in h for h in before)

    done = threading.Event()
    assert e.delete(tid, callback=lambda _tid: done.set(), delete_source=True)
    assert done.wait(20), "deletion did not finish"

    assert e.ids() == []
    assert not swarm.torrent_path.exists(), "the original .torrent was offered for deletion"
    assert not (paths.default_download_dir() / tid).exists()
    assert not (paths.torrents_state_root() / tid).exists()
    remaining = xbel.read_text()
    assert "letter.odt" in remaining and "x-bittorrent" in remaining  # unrelated entry kept

    hits = find_traces(home, text, raw)
    assert hits == [], "traces left after delete:\n" + "\n".join(hits)

    # and nothing comes back on shutdown or the next start
    e.shutdown()
    e = engine_factory()
    assert e.ids() == []
    e.shutdown()
    assert find_traces(home, text, raw) == []
    assert find_traces(Path(paths.runtime_dir()), text, raw) == []


def test_delete_keeps_source_when_asked(home, engine_factory, swarm):
    e = engine_factory()
    tid, _ = e.add_torrent_file(swarm.torrent_path)
    done = threading.Event()
    e.delete(tid, callback=lambda _t: done.set(), delete_source=False)
    assert done.wait(20)
    assert swarm.torrent_path.exists()
    text, raw = _needles(swarm, tid)
    assert find_traces(home, text, raw) == []


def test_delete_magnet_without_metadata(home, engine_factory):
    e = engine_factory()
    tid, _ = e.add_magnet("magnet:?xt=urn:btih:" + "ab" * 20 + "&dn=Zebra%20Quokka%20Magnet")
    done = threading.Event()
    e.delete(tid, callback=lambda _t: done.set())
    assert done.wait(20)
    assert find_traces(home, ["zebra", "ab" * 20, tid], []) == []


def test_delete_ends_active_stream(home, engine_factory, swarm):
    """A stream waiting for pieces that will never come ends when the torrent
    is deleted (no peer is connected here)."""
    e = engine_factory()
    tid, _ = e.add_torrent_file(swarm.torrent_path)
    ep1 = next(f for f in e.files(tid) if f.path.endswith("S01E01.mkv"))
    server = StreamServer(e)
    url = server.url(tid, ep1.index)
    result = {}

    def reader():
        try:
            result["data"] = _read_range(url, "bytes=0-")
        except Exception as exc:  # incomplete read is expected
            result["error"] = type(exc).__name__

    th = threading.Thread(target=reader)
    th.start()
    wait_until(lambda: server._readers, 10, what="reader registered")
    done = threading.Event()
    server.revoke(tid)
    e.delete(tid, callback=lambda _t: done.set())
    assert done.wait(20)
    th.join(10)
    assert not th.is_alive()
    server.close()
    assert find_traces(home, ["zebra", "quokka", tid], []) == []
