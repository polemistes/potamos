"""Step 6: desktop integration, installed into a scratch home."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(not shutil.which("xdg-mime"), reason="xdg-utils not installed")
def test_install_registers_handlers(home):
    env = os.environ.copy()
    subprocess.run([str(ROOT / "install.sh")], check=True, env=env, capture_output=True)
    desktop = home / ".local/share/applications/potamos.desktop"
    text = desktop.read_text()
    assert f'Exec="{ROOT}/bin/potamos" %U' in text
    assert "x-scheme-handler/magnet" in text and "application/x-bittorrent" in text
    assert (home / ".local/bin/potamos").resolve() == (ROOT / "bin/potamos").resolve()
    if shutil.which("desktop-file-validate"):
        r = subprocess.run(["desktop-file-validate", str(desktop)], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
    for mime in ("x-scheme-handler/magnet", "application/x-bittorrent"):
        out = subprocess.run(["xdg-mime", "query", "default", mime], env=env,
                             capture_output=True, text=True).stdout.strip()
        assert out == "potamos.desktop"
    subprocess.run([str(ROOT / "uninstall.sh")], check=True, env=env, capture_output=True)
    assert not desktop.exists()


def test_launcher_help():
    out = subprocess.run([str(ROOT / "bin/potamos"), "--version"], capture_output=True, text=True, check=True)
    assert out.stdout.startswith("potamos ")
