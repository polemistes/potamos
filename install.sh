#!/bin/sh
# Install Potamos for the current user: a launcher in ~/.local/bin, the
# desktop entry and icon, and (unless --no-default is given) make Potamos the
# default handler for .torrent files and magnet links.
set -eu
SRC=$(cd "$(dirname "$0")" && pwd)
DATA=${XDG_DATA_HOME:-$HOME/.local/share}
BIN=$HOME/.local/bin

mkdir -p "$DATA/applications" "$DATA/icons/hicolor/scalable/apps" "$BIN"
ln -sf "$SRC/bin/potamos" "$BIN/potamos"
cp "$SRC/potamos/data/potamos.svg" "$DATA/icons/hicolor/scalable/apps/potamos.svg"
sed "s|@EXEC@|$SRC/bin/potamos|" "$SRC/desktop/potamos.desktop.in" > "$DATA/applications/potamos.desktop"
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DATA/applications" || true
fi
if [ "${1:-}" != "--no-default" ]; then
    xdg-mime default potamos.desktop application/x-bittorrent
    xdg-mime default potamos.desktop x-scheme-handler/magnet
    echo "Potamos now opens .torrent files and magnet links."
fi
echo "Installed. Start it from your launcher or run: potamos"
