# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.mock.transport
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""In-process loopback transport onto a :class:`MockDm`.

This bypasses the OS serial layer entirely and hands request frames straight to
the model, so the DMI codec + DM ops can be unit-tested with zero I/O. For a
faithful pyserial-over-PTY path (exercising :class:`UartTransport` itself), see
:mod:`arvern_debug.mock.pty_server`.
"""

from __future__ import annotations

from ..errors import TransportError
from ..transport.base import Transport
from .dm_model import MockDm


class LoopbackTransport(Transport):
    """Transport that calls directly into an in-process :class:`MockDm`."""

    kind = "mock"

    def __init__(self, dm: MockDm | None = None):
        self.dm = dm if dm is not None else MockDm()
        self._connected = False

    def connect(self) -> None:
        # Model the auto-baud handshake as a trivially-successful open.
        self._connected = True

    def transact(self, request: bytes, response_len: int) -> bytes:
        if not self._connected:
            raise TransportError("transact() before connect()")
        resp = self.dm.transact(request)
        if len(resp) != response_len:
            raise TransportError(
                f"mock returned {len(resp)} bytes, expected {response_len}"
            )
        return resp

    def close(self) -> None:
        self._connected = False

    def __repr__(self) -> str:
        return "LoopbackTransport(mock)"
