# SPDX-License-Identifier: BSD-3-Clause
"""SEGGER RTT host-protocol tests against a fake target (no hardware).

The fake is a bytearray with the four memory primitives, so these exercise the
real :mod:`arvern_debug.rtt` code paths -- including the ring-buffer wrap, which
needs more than a buffer's worth of output and so is the branch least likely to
be hit by hand on real hardware.
"""

import pytest

from arvern_debug.errors import ArvernDebugError
from arvern_debug.rtt import (B_RDOFF, B_WROFF, CB_BUFFERS, CB_MAX_DOWN,
                              CB_MAX_UP, RTT_ID, RttSession, find_control_block)

MEM_BASE = 0x8000_0000
MEM_SIZE = 0x8000

CB_ADDR = 0x8000_0000
UP_PTR = 0x8000_0100
UP_SIZE = 64
DOWN_PTR = 0x8000_0200
DOWN_SIZE = 32


class FakeTarget:
    """A flat little-endian memory with the Target API surface rtt.py uses."""

    def __init__(self, base=MEM_BASE, size=MEM_SIZE):
        self.base = base
        self.mem = bytearray(size)
        self.writes = []            # (addr, bytes) -- to assert on side effects

    def _off(self, addr, length):
        off = addr - self.base
        if off < 0 or off + length > len(self.mem):
            raise ArvernDebugError(f"fake: out of range 0x{addr:08x}")
        return off

    def read_mem(self, addr, length):
        return bytes(self.mem[self._off(addr, length):][:length])

    def write_mem(self, addr, data):
        data = bytes(data)
        off = self._off(addr, len(data))
        self.mem[off:off + len(data)] = data
        self.writes.append((addr, data))

    def read_word(self, addr):
        return int.from_bytes(self.read_mem(addr, 4), "little")

    def write_word(self, addr, value):
        self.write_mem(addr, int(value & 0xFFFFFFFF).to_bytes(4, "little"))


def build_cb(t, n_up=1, n_down=1, ident=RTT_ID, up_size=UP_SIZE,
             down_size=DOWN_SIZE):
    """Lay a control block into the fake exactly as SEGGER_RTT_Init would."""
    t.write_mem(CB_ADDR, ident.ljust(16, b"\0"))
    t.write_word(CB_ADDR + CB_MAX_UP, n_up)
    t.write_word(CB_ADDR + CB_MAX_DOWN, n_down)
    for slot, (ptr, size) in enumerate([(UP_PTR, up_size)] * n_up
                                       + [(DOWN_PTR, down_size)] * n_down):
        desc = CB_ADDR + CB_BUFFERS + slot * 24
        t.write_word(desc + 0, 0)          # sName -- NULL, keeps the fake simple
        t.write_word(desc + 4, ptr)
        t.write_word(desc + 8, size)
        t.write_word(desc + B_WROFF, 0)
        t.write_word(desc + B_RDOFF, 0)
        t.write_word(desc + 20, 0)         # Flags = NO_BLOCK_SKIP
    t.writes.clear()
    return t


def put_up(t, text, wr=None):
    """Place `text` in the up-buffer and move WrOff, as the target would."""
    desc = CB_ADDR + CB_BUFFERS
    start = t.read_word(desc + B_WROFF) if wr is None else wr
    for i, byte in enumerate(text):
        t.mem[(UP_PTR - t.base) + (start + i) % UP_SIZE] = byte
    t.write_word(desc + B_WROFF, (start + len(text)) % UP_SIZE)


@pytest.fixture
def target():
    return build_cb(FakeTarget())


# -- discovery ----------------------------------------------------------------
class FakeVars:
    def __init__(self, entries):
        self._e = entries

    def __bool__(self):
        return bool(self._e)

    def variables(self):
        return self._e


def test_find_via_symbol_does_not_touch_the_bus(target):
    """The symbol path must be a pure lookup -- no scan reads at all."""
    calls = []
    target.read_mem = lambda a, n, _o=target.read_mem: (calls.append(a), _o(a, n))[1]
    addr = find_control_block(target, variables=FakeVars([(CB_ADDR, 0x48, "_SEGGER_RTT")]))
    assert addr == CB_ADDR
    assert calls == []


def test_find_via_scan(target):
    assert find_control_block(target, base=MEM_BASE, size=0x1000) == CB_ADDR


def test_find_scan_spots_id_straddling_a_chunk_boundary():
    """The scan reads in 0x400 steps; an ID crossing one must still be found."""
    t = FakeTarget()
    addr = MEM_BASE + 0x400 - 4          # ID spans the first chunk boundary
    t.write_mem(addr, RTT_ID)
    assert find_control_block(t, base=MEM_BASE, size=0x1000) == addr


def test_find_failure_is_explanatory():
    t = FakeTarget()
    with pytest.raises(ArvernDebugError, match="SEGGER_RTT_Init"):
        find_control_block(t, base=MEM_BASE, size=0x800)


# -- attach validation --------------------------------------------------------
def test_attach_reads_geometry(target):
    s = RttSession.attach(target, addr=CB_ADDR)
    assert len(s.up) == 1 and len(s.down) == 1
    assert s.up[0].ptr == UP_PTR and s.up[0].size == UP_SIZE
    assert s.down[0].ptr == DOWN_PTR and s.down[0].size == DOWN_SIZE
    assert s.up[0].mode == "NO_BLOCK_SKIP"


def test_attach_rejects_a_block_without_the_id():
    """_DoInit writes acID last; a missing ID means half-built, not broken."""
    t = build_cb(FakeTarget(), ident=b"\0" * 10)
    with pytest.raises(ArvernDebugError, match="no RTT signature"):
        RttSession.attach(t, addr=CB_ADDR)


def test_attach_rejects_implausible_buffer_counts(target):
    target.write_word(CB_ADDR + CB_MAX_UP, 0xDEADBEEF)
    with pytest.raises(ArvernDebugError, match="implausible"):
        RttSession.attach(target, addr=CB_ADDR)


def test_attach_locates_down_buffer_after_all_up_buffers():
    """aDown starts after MaxNumUpBuffers descriptors -- not at a fixed offset."""
    t = build_cb(FakeTarget(), n_up=3, n_down=1)
    s = RttSession.attach(t, addr=CB_ADDR)
    assert s.down[0].desc == CB_ADDR + CB_BUFFERS + 3 * 24


# -- up-channel ---------------------------------------------------------------
def test_read_empty_returns_nothing_and_writes_nothing(target):
    s = RttSession.attach(target, addr=CB_ADDR)
    target.writes.clear()
    assert s.read() == b""
    assert target.writes == []          # an idle poll must not touch the target


def test_read_simple(target):
    s = RttSession.attach(target, addr=CB_ADDR)
    put_up(target, b"hello world")
    assert s.read() == b"hello world"
    assert s.read() == b""              # drained: RdOff advanced


def test_read_wraps_around_the_ring(target):
    """The tail+head branch: RdOff near the end, WrOff past the wrap."""
    s = RttSession.attach(target, addr=CB_ADDR)
    desc = CB_ADDR + CB_BUFFERS
    target.write_word(desc + B_RDOFF, UP_SIZE - 5)
    put_up(target, b"ABCDE" + b"fghij", wr=UP_SIZE - 5)
    assert s.read() == b"ABCDEfghij"
    assert target.read_word(desc + B_RDOFF) == 5


def test_read_advances_rdoff_only_after_the_data_is_in_hand(target):
    """A failure mid-read must not lose bytes."""
    s = RttSession.attach(target, addr=CB_ADDR)
    put_up(target, b"payload")
    # Fail only the payload read, not the WrOff/RdOff word reads that precede
    # it -- the point is a link that dies *after* we have committed to reading.
    original = target.read_mem

    def exploding(addr, n):
        if addr >= UP_PTR:
            raise ArvernDebugError("link died")
        return original(addr, n)
    target.read_mem = exploding
    with pytest.raises(ArvernDebugError):
        s.read()
    assert target.read_word(CB_ADDR + CB_BUFFERS + B_RDOFF) == 0


def test_read_rejects_out_of_range_offsets(target):
    s = RttSession.attach(target, addr=CB_ADDR)
    target.write_word(CB_ADDR + CB_BUFFERS + B_WROFF, UP_SIZE + 99)
    with pytest.raises(ArvernDebugError, match="out of range"):
        s.read()


def test_pending_does_not_consume(target):
    s = RttSession.attach(target, addr=CB_ADDR)
    put_up(target, b"1234")
    assert s.pending() == 4
    assert s.read() == b"1234"


# -- down-channel -------------------------------------------------------------
def test_write_down(target):
    s = RttSession.attach(target, addr=CB_ADDR)
    assert s.write(b"go\n") == 3
    desc = s.down[0].desc
    assert target.read_word(desc + B_WROFF) == 3
    assert target.read_mem(DOWN_PTR, 3) == b"go\n"


def test_write_down_wraps(target):
    s = RttSession.attach(target, addr=CB_ADDR)
    desc = s.down[0].desc
    target.write_word(desc + B_WROFF, DOWN_SIZE - 2)
    target.write_word(desc + B_RDOFF, DOWN_SIZE - 2)
    assert s.write(b"XYZ") == 3
    assert target.read_mem(DOWN_PTR + DOWN_SIZE - 2, 2) == b"XY"
    assert target.read_mem(DOWN_PTR, 1) == b"Z"
    assert target.read_word(desc + B_WROFF) == 1


def test_write_down_is_short_when_full_and_never_laps_rdoff(target):
    """The ring holds size-1 bytes; a full buffer accepts nothing, not garbage."""
    s = RttSession.attach(target, addr=CB_ADDR)
    assert s.write(b"x" * 100) == DOWN_SIZE - 1
    assert s.write(b"more") == 0
    desc = s.down[0].desc
    assert target.read_word(desc + B_WROFF) != target.read_word(desc + B_RDOFF)


def test_write_updates_wroff_after_the_payload(target):
    """The target must never see WrOff covering bytes that have not landed."""
    s = RttSession.attach(target, addr=CB_ADDR)
    target.writes.clear()
    s.write(b"abc")
    assert target.writes[-1][0] == s.down[0].desc + B_WROFF


def test_unknown_channel_is_rejected(target):
    s = RttSession.attach(target, addr=CB_ADDR)
    with pytest.raises(ArvernDebugError, match="no RTT up-channel 4"):
        s.read(4)
    with pytest.raises(ArvernDebugError, match="no RTT down-channel 9"):
        s.write(b"x", 9)
