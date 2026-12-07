"""Only one Potamos runs at a time. A second launch hands its arguments (files
or magnet links) to the running window over a local socket and exits."""

from __future__ import annotations

import json

from PySide6.QtCore import QObject, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from . import paths


class SingleInstance(QObject):
    received = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.path = str(paths.runtime_dir() / "instance.sock")
        self.server: QLocalServer | None = None

    def forward(self, args: list[str]) -> bool:
        """True if another instance took the arguments; this one should exit."""
        sock = QLocalSocket()
        sock.connectToServer(self.path)
        if sock.waitForConnected(1000):
            sock.write(json.dumps(args).encode() + b"\n")
            sock.waitForBytesWritten(2000)
            sock.waitForReadyRead(2000)  # wait for the acknowledgement
            sock.disconnectFromServer()
            return True
        QLocalServer.removeServer(self.path)  # stale socket from a crash
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not self.server.listen(self.path):
            self.server = None
            return False
        self.server.newConnection.connect(self._on_connection)
        return False

    def _on_connection(self):
        assert self.server is not None
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            buf = bytearray()

            def ready(sock=sock, buf=buf):
                buf.extend(bytes(sock.readAll()))
                if b"\n" in buf:
                    try:
                        args = json.loads(bytes(buf).split(b"\n", 1)[0])
                    except ValueError:
                        args = []
                    sock.write(b"ok\n")
                    sock.flush()
                    sock.disconnectFromServer()
                    if isinstance(args, list):
                        self.received.emit([str(a) for a in args])

            sock.readyRead.connect(ready)
            sock.disconnected.connect(sock.deleteLater)
            if sock.bytesAvailable():
                ready()
