"""Step 2: the streaming server."""

from __future__ import annotations

import http.client
import json
import subprocess
from urllib.parse import urlparse

import pytest

from conftest import connect, wait_until
from potamos.streamer import StreamServer, _parse_range


def _get(url, headers=None, method="GET"):
    u = urlparse(url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=60)
    c.request(method, u.path, headers=headers or {})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r, body


@pytest.fixture
def streaming(engine_factory, swarm):
    e = engine_factory()
    tid, _ = e.add_torrent_file(swarm.torrent_path)
    connect(e, tid, swarm)
    server = StreamServer(e)
    yield e, tid, server, swarm
    server.close()


def _video(e, tid, suffix="S01E01.mkv"):
    return next(f for f in e.files(tid) if f.path.endswith(suffix))


def test_url_is_opaque(streaming):
    e, tid, server, swarm = streaming
    f = _video(e, tid)
    url = server.url(tid, f.index)
    assert url.startswith("http://127.0.0.1:")
    for secret in (tid, "Zebra", "Quokka", str(swarm.info.info_hashes().v1)):
        assert secret.lower() not in url.lower()
    assert server.url(tid, f.index) == url  # stable within a session


def test_ranges_stream_undownloaded_file(streaming):
    e, tid, server, swarm = streaming
    f = _video(e, tid)
    src = swarm.source(f.path)
    url = server.url(tid, f.index)

    r, body = _get(url, method="HEAD")
    assert r.status == 200 and int(r.getheader("Content-Length")) == len(src)
    assert r.getheader("Accept-Ranges") == "bytes" and body == b""

    # the end first, like a player reading a container index
    r, body = _get(url, {"Range": "bytes=-5000"})
    assert r.status == 206
    assert r.getheader("Content-Range") == f"bytes {len(src) - 5000}-{len(src) - 1}/{len(src)}"
    assert body == src[-5000:]

    # a range in the middle that straddles piece boundaries
    a, b = 123_457, 400_001
    r, body = _get(url, {"Range": f"bytes={a}-{b}"})
    assert r.status == 206 and body == src[a:b + 1]

    # the whole file
    r, body = _get(url)
    assert r.status == 200 and body == src

    # streaming made the file part of the download
    assert _video(e, tid).priority > 0


def test_errors(streaming):
    e, tid, server, swarm = streaming
    f = _video(e, tid)
    url = server.url(tid, f.index)
    r, _ = _get(url, {"Range": f"bytes={10**9}-"})
    assert r.status == 416
    r, _ = _get(f"http://127.0.0.1:{server.port}/nope")
    assert r.status == 404
    server.revoke(tid)
    r, _ = _get(url)
    assert r.status == 404


def test_player_can_probe_stream(streaming):
    """ffprobe reads the stream like mpv would: header, index, seeking."""
    e, tid, server, swarm = streaming
    f = _video(e, tid, "S01E02.mkv")
    url = server.url(tid, f.index)
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_name",
         "-of", "json", url], capture_output=True, text=True, timeout=60, check=True)
    info = json.loads(out.stdout)
    codecs = {s["codec_name"] for s in info["streams"]}
    assert codecs == {"h264", "aac"}
    assert abs(float(info["format"]["duration"]) - 8.0) < 0.5


def test_prepare_stream_fetches_head_and_tail(streaming):
    e, tid, server, swarm = streaming
    f = _video(e, tid)
    needed = e.prepare_stream(tid, f.index)
    loc = e.file_location(tid, f.index)
    assert loc.first_piece in needed and loc.last_piece in needed
    wait_until(lambda: not e.missing_pieces(tid, needed), 30, what="head and tail")


def test_parse_range():
    assert _parse_range("bytes=0-", 100) == (0, 99)
    assert _parse_range("bytes=10-20", 100) == (10, 20)
    assert _parse_range("bytes=90-200", 100) == (90, 99)
    assert _parse_range("bytes=-10", 100) == (90, 99)
    assert _parse_range("bytes=-1000", 100) == (0, 99)
    assert _parse_range("bytes=100-", 100) is None
    assert _parse_range("bytes=20-10", 100) is None
    assert _parse_range("items=0-1", 100) is None
    assert _parse_range("bytes=0-0,5-6", 100) == (0, 0)
