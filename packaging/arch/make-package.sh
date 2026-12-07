#!/bin/sh
# Build the Arch package from this source tree:
#   packaging/arch/make-package.sh            (runs the tests too, ~1 minute)
#   packaging/arch/make-package.sh --nocheck  (skip them)
# Then install with: sudo pacman -U packaging/arch/potamos-*.pkg.tar.zst
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
VER=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$ROOT/potamos/__init__.py")
sed -i "s/^pkgver=.*/pkgver=$VER/" "$HERE/PKGBUILD"

tar -C "$ROOT" --exclude=__pycache__ --exclude='*.pyc' \
    --transform "s|^|potamos-$VER/|" \
    -czf "$HERE/potamos-$VER.tar.gz" \
    pyproject.toml README.md LICENSE potamos bin desktop tests install.sh uninstall.sh
cd "$HERE"
updpkgsums
makepkg -fc "$@"
rm -rf "$HERE/src" "$HERE/pkg"
