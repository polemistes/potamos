#!/bin/sh
# Remove what install.sh added. Potamos's library and downloads are left alone;
# delete torrents inside Potamos first if you want them gone.
set -eu
DATA=${XDG_DATA_HOME:-$HOME/.local/share}
rm -f "$HOME/.local/bin/potamos" "$DATA/applications/potamos.desktop" \
      "$DATA/icons/hicolor/scalable/apps/potamos.svg"
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DATA/applications" || true
fi
echo "Removed. Set another torrent client as default if you want one, e.g.:"
echo "  xdg-mime default deluge.desktop x-scheme-handler/magnet application/x-bittorrent"
