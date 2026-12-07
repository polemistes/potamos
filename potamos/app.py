"""Start-up and shut-down."""

from __future__ import annotations

import locale
import os
import signal
import sys

from . import __version__, log


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help"):
        print("usage: potamos [FILE.torrent | MAGNET-LINK ...]")
        return 0
    if args and args[0] == "--version":
        print(f"potamos {__version__}")
        return 0
    log.setup()

    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from .single_instance import SingleInstance

    QApplication.setApplicationName("Potamos")
    QApplication.setApplicationDisplayName("Potamos")
    QApplication.setDesktopFileName("potamos")
    app = QApplication(sys.argv[:1])
    instance = SingleInstance()
    if instance.forward(args):
        return 0

    locale.setlocale(locale.LC_NUMERIC, "C")  # libmpv needs it
    icon = os.path.join(os.path.dirname(__file__), "data", "potamos.svg")
    app.setWindowIcon(QIcon.fromTheme("potamos", QIcon(icon)))

    from . import privacy
    from .engine import Engine
    from .settings import Settings
    from .streamer import StreamServer
    from .ui.bridge import EngineBridge
    from .ui.mainwindow import MainWindow

    privacy.redirect_qt_settings()
    settings = Settings.load()
    bridge = EngineBridge()
    engine = Engine(settings, listener=bridge)
    engine.start()
    server = StreamServer(engine)
    win = MainWindow(engine, server, bridge, settings)
    instance.received.connect(win.handle_args)
    win.show()
    QTimer.singleShot(0, lambda: win.handle_args(args) if args else None)

    # Ctrl+C in a terminal closes the window cleanly.
    signal.signal(signal.SIGINT, lambda *_: win.close())
    signal.signal(signal.SIGTERM, lambda *_: win.close())
    tick = QTimer()
    tick.start(300)
    tick.timeout.connect(lambda: None)  # lets Python run signal handlers

    rc = app.exec()
    server.close()
    engine.shutdown()
    privacy.wipe_file_dialog_history()
    return rc
