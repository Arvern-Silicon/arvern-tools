# SPDX-License-Identifier: BSD-3-Clause
"""End-to-end transport test: UartTransport (pyserial) over a PTY-backed MockDtm.

This exercises the *real* transport stack -- the 0x80 auto-baud handshake, byte
framing, and pyserial I/O -- against the fake DTM, with no hardware. It is the
software analog of the RTL block-level bench. Skips cleanly where pyserial or
os.openpty is unavailable (e.g. Windows / minimal CI).
"""

import os

import pytest

pytest.importorskip("serial")
if not hasattr(os, "openpty"):
    pytest.skip("PTY unavailable on this platform", allow_module_level=True)

from arvern_debug.dm import DebugModule  # noqa: E402
from arvern_debug.mock import MockDm  # noqa: E402
from arvern_debug.mock.pty_server import MockDtmServer  # noqa: E402
from arvern_debug.transport.uart import UartTransport  # noqa: E402


@pytest.fixture
def dtm():
    dm_model = MockDm()
    server = MockDtmServer(dm_model).start()
    yield server, dm_model
    server.stop()


@pytest.fixture
def dtm_fifo():
    # Advertise an RX-FIFO depth so the host pipelines block ops (window > 1),
    # exercising UartTransport.transact_many's write-all/read-all over real I/O.
    dm_model = MockDm(rx_fifo_depth=64)
    server = MockDtmServer(dm_model).start()
    yield server, dm_model
    server.stop()


def test_autobaud_and_dmstatus(dtm):
    server, _ = dtm
    dm = DebugModule.over(UartTransport(server.port, baud=115200, read_timeout=2.0))
    dm.connect()  # runs the 0x80 handshake over the PTY
    assert dm.dm_version() == 3
    dm.close()


def test_connect_always_rearms_first(dtm):
    # connect() must send a re-arm break BEFORE the first 0x80, even on a clean
    # link where the sync would have succeeded on its own -- so a wedged DTM is
    # always flushed before any command byte reaches it.
    server, _ = dtm
    t = UartTransport(server.port, baud=115200, read_timeout=2.0)
    breaks = []
    orig_break = t._break

    def spy_break():
        breaks.append(True)
        orig_break()

    t._break = spy_break
    dm = DebugModule.over(t)
    dm.connect()                 # clean PTY: first 0x80 echoes, no retry break
    assert breaks, "connect() did not send a leading re-arm break"
    assert dm.dm_version() == 3  # link is up after the break + sync
    dm.close()


def test_halt_and_sba_over_pty(dtm):
    server, _ = dtm
    dm = DebugModule.over(UartTransport(server.port, baud=115200, read_timeout=2.0))
    dm.connect()
    dm.halt()
    assert dm.is_halted()
    dm.sba_write32(0x20000000, 0xABCD1234)
    assert dm.sba_read32(0x20000000) == 0xABCD1234
    dm.resume()
    assert not dm.is_halted()
    dm.close()


def test_gpr_over_pty(dtm):
    server, _ = dtm
    dm = DebugModule.over(UartTransport(server.port, baud=115200, read_timeout=2.0))
    dm.connect()
    dm.halt()
    dm.write_gpr(10, 0x600DF00D)
    assert dm.read_gpr(10) == 0x600DF00D
    dm.close()


def test_pipelined_block_over_pty(dtm_fifo):
    # Real UartTransport, window > 1: a block larger than the window streams
    # several requests ahead per batch, so the response split must stay in order.
    server, _ = dtm_fifo
    dm = DebugModule.over(UartTransport(server.port, baud=115200, read_timeout=2.0))
    dm.connect()
    assert dm.pipeline_window == 8  # depth 64 -> 64//7 - 1
    dm.halt()
    words = [0xC0DE0000 + i for i in range(20)]  # spans multiple 8-wide batches
    dm.write_mem_block(0x20000000, words)
    assert dm.read_mem_block(0x20000000, len(words)) == words
    dm.close()
