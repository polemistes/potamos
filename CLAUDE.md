# Potamos

Desktop program for video torrents: open a `.torrent` or magnet link, stream a
file or download selected ones, keep a library, and delete a torrent without
leaving any trace. Python 3 + PySide6 (Qt 6), libtorrent-rasterbar, mpv
(embedded via libmpv, external mpv/VLC as alternatives). Targets Arch Linux on
Hyprland/Wayland. `PLAN.md` is the original approved design; `README.md`
documents usage and behaviour for people.

## Commands

    ./bin/potamos [file.torrent | magnet:...]     # run from the source tree
    python -m pytest tests                        # full suite, ~70 s, all must pass
    python -m pytest tests/test_engine.py -k NAME # one test
    packaging/arch/make-package.sh [--nocheck]    # build the pacman package

Use the system `python3`. There is no virtualenv and nothing is installed with
pip.

## Rules for this project

- **Dependencies come from Arch packages.** Before adding or bundling any
  dependency, check `pacman -Q` / `pacman -Ss` for an Arch package and use that.
  New runtime dependencies go in `depends=` in `packaging/arch/PKGBUILD`, not in
  `pyproject.toml`.
- **Never log identifying data.** No torrent names, file names, paths,
  info-hashes or torrent ids in log messages. Use `potamos.log.get(...)`; its
  formatter drops exception messages because they can contain paths. Error text
  from libtorrent (`Torrent.error`) may be shown in the UI but never logged.
- **Deletion must leave no trace.** Everything for one torrent lives in two
  directories, `<download dir>/<id>/` and `~/.local/share/potamos/torrents/<id>/`,
  plus entries in `recently-used.xbel`, which are scrubbed. Never add per-torrent
  data anywhere else (no shared database, no cache dir, no player history).
  `tests/test_deletion.py` is the acceptance test for this. If you add state,
  extend that test so it covers the new state.
- **Stream URLs stay opaque**: `http://127.0.0.1:<port>/<random token>`, never a
  name or hash. Players get the title separately and run with history, resume
  and watch-later features off (see `players.py`, `ui/player.py`).
- **Don't touch the user's real desktop setup** while testing. Don't run
  `install.sh` or `xdg-mime default` against the real home, and don't open
  windows on their screen without saying so. Tests already isolate everything.

## Layout

- `potamos/engine.py`: libtorrent session, per-torrent state files (`meta.json`,
  `metadata.torrent`, `resume.dat`, `positions.json`), file selection, deletion,
  streaming support. A background thread pops alerts; listener callbacks run on
  it.
- `potamos/streamer.py`: local HTTP server with range requests, piece deadlines
  and a read-ahead window.
- `potamos/players.py`: external mpv/VLC, reading position back over IPC.
- `potamos/privacy.py`: xbel scrubbing; Qt settings redirect and file-dialog
  history wipe.
- `potamos/paths.py`: every location, computed from `HOME`/XDG variables at call
  time.
- `potamos/ui/`: `mainwindow.py` (library, file view, play/delete flows; a
  horizontal `QSplitter` with the player pane on the right, shown only while
  playing), `player.py` (embedded mpv: `MpvWidget` + `PlayerView`; fullscreen
  controls float over the video and are shown by polling the pointer), `dialogs.py`,
  `bridge.py` (engine callbacks → Qt signals).
- `potamos/app.py`, `single_instance.py`: start-up, single instance over a
  `QLocalServer` socket in `$XDG_RUNTIME_DIR/potamos/`.
- `packaging/arch/`: PKGBUILD, install hooks, build script. `install.sh` is the
  non-package alternative; use one or the other, not both.

## Hard-won details (don't undo these)

- **Read pieces through libtorrent** (`Engine.read_piece`), never from the files
  on disk. `have_piece()` can be true before the data reaches the file; direct
  reads returned zeros.
- **Seeds and "nothing selected"**: a torrent with no files selected counts as
  finished, seeds drop it, and libtorrent's peer list goes on excluding them
  after files are picked. `set_selection` reconnects remembered peers,
  re-announces, and adds a dummy peer at 127.0.0.1:9 so that the peer list
  re-evaluates. The session also sets `close_redundant_connections=False` and
  `min_reconnect_time=5`. Covered by `test_seeds_kept_while_nothing_is_selected`.
- **New torrents start with every file at priority 0**: `default_dont_download`
  for magnets, `file_priorities` for `.torrent` files. Streaming a file adds it to
  the download.
- **Embedded player** renders through mpv's OpenGL render API into a
  `QOpenGLWidget`, because `--wid` embedding is X11-only. libmpv needs
  `LC_NUMERIC=C`. Guard every mpv call with `MpvWidget.alive`: queued signals
  arriving after `terminate()` crash. If OpenGL setup fails, the window falls back
  to external mpv/VLC.
- **File dialogs** use Qt's own dialog (`DontUseNativeDialog`), because the
  portal's GTK chooser writes to `recently-used.xbel`. Destroy the dialog, then
  call `privacy.wipe_file_dialog_history()`.
- libtorrent 2.1 bindings: use `ti.layout()` (not the deprecated `files()`) and
  `lt.list_files()` with `create_torrent`. `libtorrent.version` does not exist.

## Tests

`tests/conftest.py` points `HOME` and all XDG variables at a scratch dir, sets
`QT_QPA_PLATFORM=offscreen`, generates small videos with ffmpeg, and seeds them
from a second libtorrent session on 127.0.0.1 (`connect(engine, tid, swarm)`
links the two). There is no network access. On the off-screen platform, don't
`show()` a window that contains the player; render it with
`grabFramebuffer()`, as `test_gui.py` does. External mpv runs in tests are made
silent with an `MPV_HOME` holding `vo=null`/`ao=null`.

## Releasing

Bump `__version__` in `potamos/__init__.py`. `make-package.sh` copies it into
`pkgver`, makes the source tarball, updates the checksums and runs `makepkg`.
The PKGBUILD's `license=('unknown')` is a placeholder until the user picks a
licence.
