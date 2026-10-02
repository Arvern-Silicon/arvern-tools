# SPDX-License-Identifier: BSD-3-Clause
"""Host-side auto-baud sweep in UartTransport.connect().

Pure unit tests: a fake serial object that only echoes 0x80 at a chosen baud, so
we can prove connect() re-arms and retries across baud rates (no pyserial, no PTY).
"""

import pytest

from arvern_debug.errors import SyncError
from arvern_debug.transport.uart import SYNC_CHAR, UartTransport


class _FakeSer:
    """Serial double that echoes 0x80 only when clocked at ``echo_baud``."""

    def __init__(self, echo_baud):
        self.baudrate = 115200
        self._echo_baud = echo_baud
        self._out = b""
        self.writes = []

    def reset_input_buffer(self):
        self._out = b""

    def reset_output_buffer(self):
        pass

    def write(self, data):
        self.writes.append((self.baudrate, data))
        if data == bytes([SYNC_CHAR]) and self.baudrate == self._echo_baud:
            self._out += bytes([SYNC_CHAR])

    def flush(self):
        pass

    def read(self, n):
        b, self._out = self._out[:n], self._out[n:]
        return b


def _transport(echo_baud, **kw):
    t = UartTransport("/dev/fake", read_timeout=0.02, sync_attempts=2, **kw)
    t._ser = _FakeSer(echo_baud)
    t.open = lambda: None          # _ser already installed
    return t


def test_sweep_locks_when_selected_baud_fails():
    # selected 115200 never echoes; the DTM only locks at 500000 -> sweep finds it
    t = _transport(echo_baud=500000, baud=115200)
    t.connect()
    assert t.baud == 500000        # connect() adopted the rate that worked
    # and it actually clocked a 0x80 at 500000
    assert any(baud == 500000 and data == bytes([SYNC_CHAR]) for baud, data in t._ser.writes)


def test_selected_baud_wins_without_sweeping():
    # when the selected baud echoes, connect() returns on it and never sweeps
    t = _transport(echo_baud=500000, baud=500000)
    t.connect()
    assert t.baud == 500000
    assert all(baud in (500000, t.break_baud) for baud, _ in t._ser.writes)  # no other rate tried


def test_sweep_disabled_raises_on_selected_baud():
    # baud_sweep=() -> only the selected baud is tried; a non-echoing link fails
    t = _transport(echo_baud=500000, baud=115200, baud_sweep=())
    with pytest.raises(SyncError):
        t.connect()
    assert t.baud == 115200        # restored to the originally selected baud
