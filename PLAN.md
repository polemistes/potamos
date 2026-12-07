# Potamos: plan

Potamos is a desktop program for opening torrents that contain video, streaming or downloading the files, and keeping a library of the torrents that have been opened.

This plan was written on 2026-12-06, before any code existed. Nothing has been built yet.

## Instructions for the session that builds this

- **The whole plan is approved.** On 2026-12-06 the user agreed to everything in this file: the requirements, the stack, the design, the defaults, and the three limits on deletion. There is no need to ask about any of it again.
- **Build it all in one go.** The user asked for all six build steps to be done in a single run, without stopping for approval between steps.
- **Embedded player fallback:** if the embedded player in step 5 cannot be made to work, keep the external player from step 4, finish step 6, and report plainly what was tried and why it failed.

## Requirements

1. Open a `.torrent` file or a magnet link.
2. On first open, show the list of files in the torrent. From there the user can either:
   - click a file to start streaming it straight away, or
   - select which files to download and start the download.
3. Every opened torrent is added to a library list. From the list the user can:
   - watch files that are already downloaded,
   - choose to download other files from the same torrent,
   - delete the torrent.
4. Deleting a torrent removes any trace of it having been downloaded (see "Deletion").
5. The video player should ideally be inside the program. Handing playback to an external player such as VLC is acceptable if embedding turns out to be much harder.

## Environment

Checked on the user's machine on 2026-12-06:

| Item | State |
|---|---|
| OS | Arch Linux, Hyprland on Wayland |
| Python 3 | installed |
| libtorrent-rasterbar | 2.1.3 installed, Python bindings import as `libtorrent` |
| mpv | 0.42.0 installed |
| VLC | installed |
| Qt 6 (`qt6-base`) | 6.12.1 installed |
| PySide6 | not installed |
| Python bindings for libmpv | not installed |

Notes:

- `libtorrent.version` does not exist in this build of the bindings, so do not rely on it.
- A virtual environment needs `--system-site-packages` to see the system libtorrent bindings.
- The libmpv bindings are published on PyPI as `mpv` (the project is called python-mpv). Verify the package name when installing.

## Stack

- **Language and UI:** Python with PySide6 (Qt 6).
- **Torrent engine:** libtorrent-rasterbar through its Python bindings.
- **Player:** mpv, embedded through libmpv, with external mpv or VLC as the fallback.

Electron or WebTorrent was considered and rejected: a browser-based player cannot handle many common video formats (HEVC, AC3 and DTS audio, many MKV files), while mpv plays everything.

## Design

### Streaming

The app runs a small HTTP server bound to 127.0.0.1. The player opens a local URL for the file it should play.

- The server supports HTTP range requests, so the player can seek.
- When a request arrives for a byte range, the server maps it to torrent pieces, asks libtorrent to fetch those pieces first (piece deadlines), and waits until they have arrived before answering.
- The first and last pieces of a file are fetched before playback starts, because many containers keep their index at the end.
- A read-ahead window follows the playback position.
- Files that are fully downloaded are served the same way, so the player code has one path.
- URLs use an opaque id, never the torrent or file name, so that nothing identifying ends up in an external player's history. The title is passed to the player separately for display.

Because playback goes through a URL, embedded mpv, external mpv and VLC are interchangeable.

### File selection

- Files the user has not selected get priority 0.
- libtorrent 2 stores the edge pieces of unselected files in a `.parts` file next to the data. Deletion must remove it.

### Storage layout

Everything belonging to one torrent lives in two directories and nowhere else:

- **Downloaded data:** `~/Videos/Potamos/<id>/` (the default, changeable in settings).
- **App state:** `~/.local/share/potamos/torrents/<id>/`, holding the torrent metadata or magnet link, the libtorrent resume data, the file selection, and playback positions.

The library list is built by scanning the state directories. There is no shared database, because deleted rows can linger inside a database file.

### Opening torrents from the desktop

- A `.desktop` entry registers the app for `application/x-bittorrent` and `x-scheme-handler/magnet`.
- The app is single-instance. A second launch passes its file or link to the running window and exits.

## Deletion

Deleting a torrent must remove:

- **Downloaded data:** all files, partial files, the `.parts` file, and the torrent's data folder.
- **App records:** the torrent's state directory, which covers the library entry, the saved metadata or magnet link, and the resume data.
- **Player records:** saved playback positions and any thumbnails or cached track information.
- **Logs and history:** nothing identifying may be left in logs or in desktop history.

How to make that hold:

- Remove the torrent from the libtorrent session with the delete-files option, wait for the confirmation alert, then remove whatever is left of both directories.
- Never write torrent names, file names or info-hashes to log files.
- Keep playback positions in the app's own per-torrent state. Stop mpv from writing its own watch-later files, and start external players with their history features turned off.
- Opening a `.torrent` through the file dialog may add it to the desktop's recent-files list (`~/.local/share/recently-used.xbel`). Avoid that if possible, otherwise remove the entry on delete. This needs checking on the user's setup.
- Add an automated test that opens a torrent, downloads part of it, deletes it, and then searches the app's data, config, cache and state directories for the torrent's name and info-hash. The test passes only if nothing is found.

Limits the user has accepted:

- **The original `.torrent` file:** a file the user opened from, say, the Downloads folder is outside the app's storage. The delete dialog offers to remove it as well.
- **Normal deletion only:** files are deleted the ordinary way, not overwritten, so disk recovery tools could in principle find them. Secure overwriting is slow and unreliable on SSDs and is left out.
- **Outside the machine:** nothing can undo what trackers and peers saw while the torrent was active.

## Build steps

1. **Engine:** add a torrent or magnet, fetch its metadata, list files, set which files download, save and restore state, and delete as described above.
2. **Streaming server:** the local HTTP server with range support and piece prioritisation. Test it by hand with `mpv http://127.0.0.1:<port>/<id>`.
3. **Main window:** the library list with progress, speed and peers, and a file view per torrent. Clicking a file streams it. Checkboxes and a Download button fetch the selection. Downloaded files are marked.
4. **Player, external first:** a Play button that launches mpv or VLC on the stream URL. After this step the program meets every requirement except the in-app player.
5. **Player, embedded:** mpv inside the window, with seek bar, audio and subtitle track selection, fullscreen and resume position.
6. **Desktop integration:** the file and magnet handlers, single-instance behaviour, and settings for the download folder and speed limits.

### Main risk

The embedded player. mpv's simple window embedding (`--wid`) only works on X11. On Hyprland and Wayland, mpv has to draw through its OpenGL render API into a Qt OpenGL widget. This is doable but fiddly, which is why it comes after the external player works. If it proves too costly, the external player from step 4 stays as the solution.

## Defaults

- **Download folder:** `~/Videos/Potamos/`, changeable in settings.
- **Seeding:** torrents seed while the app is open, with a per-torrent pause and a global upload limit.
- **Files shown:** all files in the torrent are listed, with video files sorted first. Subtitle files next to a video are picked up automatically.
