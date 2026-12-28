"""
One TapsyncSHP at a time: a second copy would fight the first one for the lights.

A Windows mutex says who is running (Windows frees it even if the app crashes) and a
local socket lets a second copy ask the first one to show its window.
"""

import ctypes
import logging
import time
from ctypes import wintypes

from PyQt6.QtCore import QCoreApplication, QObject, pyqtSignal
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

log = logging.getLogger("tapsyncshp.instance")

APP_ID = "TapsyncSHP-6C2E7B4E"
FIRST, ALREADY_OPEN, NO_ANSWER = "first", "already open", "no answer"
CLAIM_TIMEOUT_S = 15.0      # longer than Quit takes to switch the lights off
CONNECT_TIMEOUT_MS = 500
ANSWER_TIMEOUT_MS = 4000    # Stop can block the first copy's window for ~2 s
POLL_S = 0.2

_WAIT_OBJECT_0, _WAIT_ABANDONED = 0x00, 0x80
_ASFW_ANY = 0xFFFFFFFF


def _kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateMutexW.restype = wintypes.HANDLE
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    return k


class SingleInstance(QObject):
    show_requested = pyqtSignal()   # another copy was opened: show this one's window

    def __init__(self, name=None, parent=None):
        super().__init__(parent)
        name = name or APP_ID
        self._name = name
        self._server = None
        self._k32 = _kernel32()
        self._mutex = self._k32.CreateMutexW(None, False, f"Local\\{name}")

    def claim(self, show=True, timeout_s=CLAIM_TIMEOUT_S):
        """FIRST: this copy is the one that runs. ALREADY_OPEN: another one is (and shows its
        window if ``show``). NO_ANSWER: another one holds the place but does not react.
        Waits while the other copy is closing or still starting."""
        deadline = time.monotonic() + timeout_s
        while True:
            if self._acquire():
                self._listen()
                return FIRST
            if self._ask(show) == "ok":
                return ALREADY_OPEN
            if time.monotonic() >= deadline:
                return NO_ANSWER
            time.sleep(POLL_S)


    def _acquire(self):
        if not self._mutex:
            log.warning("No mutex (error %s): other copies are not detected", ctypes.get_last_error())
            return True
        return self._k32.WaitForSingleObject(self._mutex, 0) in (_WAIT_OBJECT_0, _WAIT_ABANDONED)

    def _listen(self):
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._on_connection)
        if not self._server.listen(self._name):
            log.warning("Other copies cannot reach this one: %s", self._server.errorString())

    def _on_connection(self):
        sock = self._server.nextPendingConnection()
        if sock is None:
            return
        sock.disconnected.connect(sock.deleteLater)
        sock.readyRead.connect(lambda: self._answer(sock))
        if sock.bytesAvailable():
            self._answer(sock)

    def _answer(self, sock):
        if not sock.canReadLine():
            return
        command = bytes(sock.readLine()).strip()
        # While Quit switches the lights off, the new copy must wait and then open by itself
        quitting = bool(QCoreApplication.instance().property("quitting"))
        sock.write(b"quitting\n" if quitting else b"ok\n")
        sock.flush()
        if command == b"show" and not quitting:
            self.show_requested.emit()

    def _ask(self, show):
        """Answer of the running copy ("ok" / "quitting"), or None."""
        # Windows only lets the program the user just opened hand over the foreground
        ctypes.windll.user32.AllowSetForegroundWindow(wintypes.DWORD(_ASFW_ANY))
        sock = QLocalSocket()
        sock.connectToServer(self._name)
        if not sock.waitForConnected(CONNECT_TIMEOUT_MS):
            return None
        sock.write(b"show\n" if show else b"ping\n")
        sock.flush()
        if not sock.canReadLine() and not sock.waitForReadyRead(ANSWER_TIMEOUT_MS):
            return None
        answer = bytes(sock.readLine()).strip().decode("ascii", "replace")
        sock.disconnectFromServer()
        return answer
