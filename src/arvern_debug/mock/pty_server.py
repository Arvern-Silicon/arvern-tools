# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.mock.pty_server
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""A PTY-backed fake DTM: a real serial endpoint driven by a :class:`MockDm`.

Opens a pseudo-terminal; the *slave* path (``.port``) looks like an ordinary
serial device that :class:`~arvern_debug.transport.uart.UartTransport` can open
with pyserial, so the entire real transport stack -- including the ``0x80``
auto-baud handshake -- is exercised end-to-end with no hardware. A background
thread runs the DTM byte state machine on the master side:

* ``0x80``  -> echo ``0x80`` (auto-baud sync / resync ACK).
* ``0x55``  -> collect a 7-byte DMI request frame, answer with 5 response bytes.
* anything else -> ignored (framing junk between transactions).

POSIX only (uses ``os.openpty``); tests that use it skip on Windows.
"""

from __future__ import annotations

import os
import select
import threading

from .dm_model import MockDm

SYNC_CHAR = 0x80
FRAME_SYNC = 0x55
REQUEST_LEN = 7
RESPONSE_LEN = 5


class MockDtmServer:
    """Serve a :class:`MockDm` over a PTY as a fake UART DTM."""

    def __init__(self, dm: MockDm | None = None):
        self.dm = dm if dm is not None else MockDm()
        self._master_fd = None
        self._slave_fd = None
        self.port = None
        self._thread = None
        self._stop = threading.Event()

    def start(self) -> "MockDtmServer":
        self._master_fd, self._slave_fd = os.openpty()
        self.port = os.ttyname(self._slave_fd)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="mock-dtm", daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        frame = bytearray()
        collecting = False
        while not self._stop.is_set():
            r, _, _ = select.select([self._master_fd], [], [], 0.1)
            if not r:
                continue
            try:
                chunk = os.read(self._master_fd, 256)
            except OSError:
                break
            if not chunk:
                continue
            for b in chunk:
                if collecting:
                    frame.append(b)
                    if len(frame) == REQUEST_LEN:
                        resp = self.dm.transact(bytes(frame))
                        self._write(resp)
                        frame = bytearray()
                        collecting = False
                elif b == FRAME_SYNC:
                    frame = bytearray([b])
                    collecting = True
                elif b == SYNC_CHAR:
                    self._write(bytes([SYNC_CHAR]))  # auto-baud echo
                # else: ignore stray byte

    def _write(self, data: bytes) -> None:
        try:
            os.write(self._master_fd, data)
        except OSError:
            pass

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        for fd in (self._master_fd, self._slave_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._master_fd = self._slave_fd = None

    def __enter__(self) -> "MockDtmServer":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()
