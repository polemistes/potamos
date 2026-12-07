# Potamos

A desktop program for video torrents: open a `.torrent` file or a magnet link,
see its files, stream one straight away or download the ones you pick, and keep
a library of everything you have opened. Deleting a torrent removes every trace
of it from this machine.

Python + PySide6 (Qt 6), libtorrent-rasterbar for the torrents, mpv for
playback (embedded in the window, with external mpv or VLC as alternatives).

## Requirements (Arch Linux packages)

    pacman -S python libtorrent-rasterbar pyside6 python-mpv mpv
    pacman -S vlc                    # optional, as an external player
    pacman -S python-pytest ffmpeg   # only for running the tests

Nothing is bundled or installed with pip.

## Running

    ./bin/potamos                       # open the window
    ./bin/potamos file.torrent          # open a torrent
    ./bin/potamos 'magnet:?xt=urn:...'  # open a magnet link

To get a launcher entry and make Potamos open `.torrent` files and magnet
links (this replaces the current default, e.g. Deluge):

    ./install.sh            # or ./install.sh --no-default to skip the handlers
    ./uninstall.sh          # undo

### As an Arch package

    packaging/arch/make-package.sh            # builds and runs the tests (~1 min)
    sudo pacman -U packaging/arch/potamos-0.2.0-1-any.pkg.tar.zst

The package installs the `potamos` command, the desktop entry (registered for
`application/x-bittorrent` and `x-scheme-handler/magnet`) and the icon. A
package can't pick your default apps, so make Potamos the default once, as
your own user:

    xdg-mime default potamos.desktop application/x-bittorrent x-scheme-handler/magnet

If you install the package, don't also run `install.sh`, or you'll have two
launcher entries.

Only one Potamos runs at a time. Opening another torrent while it runs hands
the torrent to the open window.

## Using it

* **Open** a torrent (Ctrl+O), paste a magnet link (Ctrl+U) or drop either on
  the window. Nothing downloads yet; the file list appears (for magnets as
  soon as peers have sent the metadata). Videos are listed first.
* **Stream**: click ▶ next to a file, double-click it, or use *Play*. Potamos
  fetches the start and end of the file, then starts the player while the rest
  follows. A streamed file becomes part of the download. Subtitle files next
  to the video are loaded with it. Right-click a file to choose the player.
* **Download**: tick files and press *Download selected*. Ticking a video
  ticks its subtitles too. Untick a file and press the button to stop it.
* **Library**: every opened torrent stays in the list with progress, speed
  and peers. Downloaded files are marked ✓; play them the same way. Torrents
  seed while Potamos is open; *Pause* stops one.
* **Delete** (Del key or *Delete…*) removes the torrent and everything about
  it. If it was opened from a `.torrent` file, the dialog offers to delete that
  file too.
* **Player**: the built-in player opens in a pane to the right of the
  library; drag the divider to resize it, and close it with ✕ or Esc. Click
  anywhere on the seek bar to jump there, or drag the knob. In fullscreen the
  controls stay out of the way: move the pointer to the bottom of the screen
  to bring them up; they go two seconds after it leaves.
* **Player keys**: Space/K pause, F or double-click fullscreen, Esc leave
  fullscreen or close the player, ←/→ 5 s, Shift+←/→ 1 s, ↑/↓ 60 s, wheel
  seeks, A/S cycle audio/subtitle tracks, M mute, 9/0 volume, Home restart.
  Playback resumes where you stopped.
* **Settings** (Ctrl+,): download folder, speed limits, listening port, and
  which player to use.

## Where things are

| What | Where |
|---|---|
| Downloaded data | `~/Videos/Potamos/<id>/` (folder changeable in Settings) |
| Per-torrent state | `~/.local/share/potamos/torrents/<id>/`: `meta.json`, `metadata.torrent`, `resume.dat`, `positions.json` |
| Settings | `~/.config/potamos/settings.json` (no torrent names in it) |
| Qt's file-dialog state | `~/.local/state/potamos/qt/` (wiped after each dialog) |
| Sockets, player scratch | `$XDG_RUNTIME_DIR/potamos/` |

`<id>` is random, unrelated to the info-hash. The library is simply the set of
state folders; there is no database.

## Deletion and privacy

Deleting a torrent:

1. stops any player showing it and revokes its stream URLs;
2. removes it from libtorrent with *delete files* and waits for the
   confirmation, then removes whatever is left of its data folder (including
   libtorrent's `.parts` file) and its state folder (library entry, metadata or
   magnet link, resume data, playback positions);
3. removes entries for its files and for the original `.torrent` from the
   desktop's recent-files list (`~/.local/share/recently-used.xbel`);
4. optionally deletes the original `.torrent` file.

To keep anything from being recorded elsewhere in the first place:

* Log messages never contain torrent names, file names, paths or info-hashes;
  for exceptions only the type and code location are logged.
* Stream URLs are `http://127.0.0.1:<port>/<random token>`, made fresh each
  session, so a player's history learns nothing. The title is passed
  separately, for display only.
* Embedded mpv runs without config, watch-later files or watch history. External
  mpv runs with `--save-position-on-quit=no --resume-playback=no
  --save-watch-history=no` and a throwaway watch-later folder. VLC runs with its
  recent list, "continue playback" and media library off. Positions are kept
  in Potamos's own state, read from the player over its IPC socket.
* File dialogs are Qt's own, not the desktop portal's (the GTK chooser behind
  the portal adds picked files to the recent list), and Qt's dialog history is
  redirected to a private folder and wiped after each use.

Limits (accepted in the plan): files are deleted normally, not overwritten;
the original `.torrent` lives outside Potamos's storage and is removed only if
you tick the box; and nothing can undo what trackers and peers saw. While an
external player is open, its window title shows the file name and its command
line holds the title; both disappear when it closes.

## Tests

    python -m pytest tests

The tests use a scratch home directory (all XDG variables point into it) and
a second libtorrent session on 127.0.0.1 as the seeder, with generated test
videos, so they need no network and never touch your real folders.
Qt runs on its off-screen platform, so no windows appear.

* `test_engine.py`: adding, file lists, selection, state saved and restored,
  magnets, pausing, subtitle matching.
* `test_stream.py`: range requests on files that are not downloaded yet,
  opaque URLs, errors, ffprobe reading the stream like a player.
* `test_deletion.py`: the acceptance test from the plan. Open, download part,
  stream part, restart, delete, then search the whole scratch home (data,
  config, cache, state, download folder) and the runtime folder for the
  torrent's name, file names, id and info-hashes (hex and raw). Also checks
  the recent-files clean-up and deleting during an active stream.
* `test_gui.py`: the window: open, tick, download, embedded playback (drawn
  pixels, subtitle track, seeking past the downloaded part, resume), deleting,
  external mpv reporting its position, falling back to mpv when OpenGL fails,
  single-instance hand-off.
* `test_desktop.py`: `install.sh` in the scratch home: desktop file valid,
  handlers registered.

## Notes on the implementation

* **Reading pieces**: the stream server reads data through libtorrent
  (`read_piece`), not from the files on disk. libtorrent reports a piece as
  present once its hash checks out, which can be before the data reaches the
  file; reading the file directly returned zeros in testing.
* **Seeds and "nothing selected"**: a torrent with no files selected counts as
  finished, seeds hang up on it, and libtorrent's peer list then keeps
  excluding them after you pick a file. Potamos remembers recent peers,
  reconnects them, re-announces, and nudges the peer list to re-evaluate,
  so a click on a file starts at once even minutes after opening.
* **Embedded player**: mpv draws through its OpenGL render API into a
  `QOpenGLWidget`, which works on Wayland (mpv's `--wid` embedding is X11
  only). If OpenGL cannot be set up, Potamos says so, switches the setting to
  external mpv (or VLC) and plays the file there.

## Licence

Copyright © 2026 polemistes

Potamos is free software: you can redistribute it and/or modify it under the
terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version. It is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See [LICENSE](LICENSE) for the full text.
