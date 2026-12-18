# SPDX-License-Identifier: BSD-3-Clause
"""JTAG DMI transport tests against a fake pyftdi JtagEngine (no hardware).

Focus: the parts that only fail on silicon otherwise -- the sticky-busy recovery
invariant (dmireset -> re-collect NOP, never re-launch, bounded), the DTMSTS
intercept, op=3 -> dmihardreset, and the IDCODE liveness check.
"""

import pytest

pytest.importorskip("pyftdi")

import pyftdi.jtag as pjtag
from pyftdi.bits import BitSequence

from arvern_debug.dmi import encode_request, OP_READ, OP_HARDRESET
from arvern_debug.errors import DmiError, SyncError, TransportError
from arvern_debug.transport.jtag import (
    JtagTransport, IR_IDCODE, IR_DTMCS, IR_DMI, DTMCS_DMIRESET, DTMCS_DMIHARDRESET,
    RESP_BUSY,
)

# dtmcs: version=1, abits=7 (0x7<<4), idle=3 (0x3<<12)
DTMCS_OK = 0x0000_3071
IDCODE_OK = 0x0800_01F7


class FakeJtag:
    def __init__(self, idcode=IDCODE_OK, dtmcs=DTMCS_OK, dr_resp=None,
                 frequency=None, trst=False, **kw):
        self.idcode = idcode
        self.dtmcs = dtmcs
        self.dr_resp = list(dr_resp or [])   # ints returned by shift_and_update_register
        self.ir = None
        self.scans = []                       # values shifted into shift_and_update_register
        self.dr_writes = []                   # (ir, value) for write_dr
        self.idle_calls = 0

    def configure(self, url):
        self.url = url

    def reset(self):
        self.ir = None

    def close(self):
        pass

    def write_ir(self, bs):
        self.ir = int(bs)

    def read_dr(self, length):
        val = self.idcode if self.ir == IR_IDCODE else self.dtmcs if self.ir == IR_DTMCS else 0
        return BitSequence(val, length=length)

    def shift_and_update_register(self, bs):
        self.scans.append(int(bs))
        val = self.dr_resp.pop(0) if self.dr_resp else 0
        return BitSequence(val, length=41)

    def write_dr(self, bs):
        self.dr_writes.append((self.ir, int(bs)))

    def write_tms(self, bs, should_read=False):
        pass

    def go_idle(self):
        self.idle_calls += 1

    def change_state(self, s):
        pass


def _transport(monkeypatch, fake, **kw):
    monkeypatch.setattr(pjtag, "JtagEngine", lambda **k: fake)
    return JtagTransport(url="ftdi://ftdi:232h/1", **kw)


def _req(addr, op, data=0):
    return encode_request(addr, op, data)


def test_connect_reads_idcode_and_idle_hint(monkeypatch):
    fake = FakeJtag()
    t = _transport(monkeypatch, fake)
    t.connect()
    assert t.idcode == IDCODE_OK
    assert t.dtmcs == DTMCS_OK
    assert t.idle_cycles == 3                          # taken from dtmcs.idle
    assert (IR_DTMCS, DTMCS_DMIRESET) in fake.dr_writes  # stale-sticky clear at connect
    assert t._ir == IR_DMI                             # left ready for DMI ops


@pytest.mark.parametrize("bad", [0x00000000, 0xFFFFFFFF, 0x0ABE0DB0])  # 0/F../LSB=0
def test_dead_scan_chain_raises(monkeypatch, bad):
    fake = FakeJtag(idcode=bad)
    t = _transport(monkeypatch, fake)
    with pytest.raises(SyncError):
        t.connect()


def test_dmi_read_success(monkeypatch):
    V = 0xDEADBEEF
    # [launch captures prev (discard), collect captures result=success]
    fake = FakeJtag(dr_resp=[0x0, (V << 2) | 0])
    t = _transport(monkeypatch, fake)
    t.connect()
    resp = t.transact(_req(0x11, OP_READ), 5)
    status = resp[0] & 3
    data = (resp[1] << 24) | (resp[2] << 16) | (resp[3] << 8) | resp[4]
    assert status == 0 and data == V


def test_dmi_busy_recovers_via_dmireset_recollect(monkeypatch):
    V = 0x1234_5678
    # launch -> collect#1 BUSY -> (dmireset) -> collect#2 success
    fake = FakeJtag(dr_resp=[0x0, RESP_BUSY, (V << 2) | 0])
    t = _transport(monkeypatch, fake)
    t.connect()
    fake.dr_writes.clear()                              # ignore the connect-time dmireset
    resp = t.transact(_req(0x11, OP_READ), 5)
    data = (resp[1] << 24) | (resp[2] << 16) | (resp[3] << 8) | resp[4]
    assert resp[0] & 3 == 0 and data == V
    # a dmireset happened during recovery ...
    assert (IR_DTMCS, DTMCS_DMIRESET) in fake.dr_writes
    # ... and exactly ONE launch (op=read); every later scan is a NOP (op=0) --
    # re-launching on busy would be secondary-busy livelock.
    ops = [s & 3 for s in fake.scans]
    assert ops[0] == OP_READ and all(o == 0 for o in ops[1:])


def test_dmi_busy_exhaustion_raises_not_spins(monkeypatch):
    fake = FakeJtag(dr_resp=[0x0] + [RESP_BUSY] * 40)   # never clears
    t = _transport(monkeypatch, fake, busy_retries=8)
    t.connect()
    with pytest.raises(TransportError, match="busy"):
        t.transact(_req(0x11, OP_READ), 5)


def test_dtmsts_read_is_intercepted(monkeypatch):
    fake = FakeJtag()
    t = _transport(monkeypatch, fake)
    t.connect()
    n_before = len(fake.scans)
    resp = t.transact(_req(0x7F, OP_READ), 5)           # DTMSTS: no RX FIFO on JTAG
    assert resp == bytes([0, 0, 0, 0, 0])
    assert len(fake.scans) == n_before                  # never touched the DMI bus


def test_hardreset_op3_maps_to_dmihardreset(monkeypatch):
    fake = FakeJtag()
    t = _transport(monkeypatch, fake)
    t.connect()
    n_before = len(fake.scans)
    t.transact(_req(0x0, OP_HARDRESET), 5)
    assert (IR_DTMCS, DTMCS_DMIHARDRESET) in fake.dr_writes
    assert len(fake.scans) == n_before                  # a dtmcs strobe, not a dmi DR op=3


# --- pipelined batch (transact_many) -----------------------------------------
# A fake that models the DMI capture-previous pipeline (scan N carries op N-1's
# result) plus pyftdi's stacking controller, so the batch bit-packing and the
# result[i] = scan[i+1] alignment are verified without hardware.

class _SM:
    def handle_events(self, ev):
        pass


class _BurstCtrl:
    def __init__(self, engine):
        self.eng = engine
        self._q = []                       # queued (length, BitSequence), in stack order

    def write_with_read(self, bits, use_last=False):
        cap = self.eng._scan(int(bits))    # 41-bit capture of the PREVIOUS op
        self._q.append((40, BitSequence(cap & ((1 << 40) - 1), length=40)))
        self._q.append((2, BitSequence((cap >> 40) & 1, length=2)))
        return 40                          # main-chunk length (len(out)-1, use_last)

    def read_from_buffer(self, length):
        n, bs = self._q.pop(0)
        assert n == length, f"read order mismatch: {n} != {length}"
        return bs


SBADDRESS0, SBDATA0 = 0x39, 0x3C


class FakeBurstJtag:
    """DMI DTM model matching arv_dtm_tap.v's busy / sticky-error semantics.

    * A launch (Update-DR, op != nop) executes only if no op is in flight and no
      sticky error is set; otherwise it is DROPPED (never queued).
    * A capture while an op is in flight reports busy(3) and latches sticky busy.
      That happens at Capture-DR, i.e. BEFORE the same scan's Update-DR, so the
      op launched by that scan is dropped too.
    * An op completing with failed(2) latches sticky failed (if sticky is already
      busy, the failure is held and exposed by the next dmireset).
    * While sticky is set, captures report it and launches are dropped.
    * dtmcs.dmireset clears sticky without touching the in-flight op;
      dtmcs.dmihardreset also forgets the in-flight op.

    ``busy_at`` maps an executed-op ordinal to the number of captures it stays in
    flight (busy) for; ``fail_at`` is a set of ordinals that complete failed;
    ``raise_at`` makes the launch of that ordinal raise (a USB error).
    SBADDRESS0/SBDATA0 model a bus with sbautoincrement (and sbreadondata), so a
    re-executed op shows up as an extra/misplaced bus access.
    """

    def __init__(self, mem=None, idcode=IDCODE_OK, dtmcs=DTMCS_OK, busy_at=None,
                 fail_at=None, raise_at=None, bus=None, **kw):
        self.mem = dict(mem or {})
        self.idcode = idcode
        self.dtmcs = dtmcs
        self.ir = None
        self._pending = (0, 0)             # last completed op's (status, data)
        self._read_status = 0              # inject a non-success DMI status on reads
        self.busy_at = dict(busy_at or {})
        self.fail_at = set(fail_at or ())
        self.raise_at = raise_at
        self.inflight = None               # [status, data, busy_captures_left]
        self.sticky = 0
        self.fail_pend = False
        self.n_exec = 0                    # executed (accepted) launches
        self.n_dropped = 0
        self.sbaddr = 0
        self.bus = dict(bus or {})
        self.bus_writes = []               # (addr, data) in execution order
        self.bus_reads = []                # addr in execution order
        self.dr_writes = []
        self.controller = _BurstCtrl(self)
        self.state_machine = _SM()

    def _execute(self, addr, op, data):
        n = self.n_exec
        if self.raise_at is not None and n == self.raise_at:
            self.raise_at = None
            raise OSError("UsbError: [Errno 60] Operation timed out")
        self.n_exec += 1
        st = 2 if n in self.fail_at else 0
        if op == 1:
            st = st or self._read_status
            if addr == SBDATA0:
                d = self.bus.get(self.sbaddr, 0)
                self.bus_reads.append(self.sbaddr)
                self.sbaddr += 4
            else:
                d = self.mem.get(addr, 0)
        else:
            d = 0
            if addr == SBADDRESS0:
                self.sbaddr = data
            elif addr == SBDATA0:
                self.bus_writes.append((self.sbaddr, data))
                self.bus[self.sbaddr] = data
                self.sbaddr += 4
            else:
                self.mem[addr] = data
        self.inflight = [st, d, self.busy_at.get(n, 0)]

    def _scan(self, val):
        addr = (val >> 34) & 0x7F
        data = (val >> 2) & 0xFFFFFFFF
        op = val & 0x3
        # -- Capture-DR --
        if self.inflight is not None and self.inflight[2] > 0:
            self.inflight[2] -= 1
            if self.sticky == 0:
                self.sticky = 3            # primary busy
            cap_st, cap_d = 3, 0
        else:
            if self.inflight is not None:  # completes
                st, d, _ = self.inflight
                self.inflight = None
                self._pending = (st, d)
                if st == 2:
                    if self.sticky == 0:
                        self.sticky = 2
                    else:
                        self.fail_pend = True
            cap_st = self.sticky if self.sticky else self._pending[0]
            cap_d = self._pending[1]
        cap = (cap_st & 0x3) | ((cap_d & 0xFFFFFFFF) << 2)
        # -- Update-DR --
        if op in (1, 2):
            if self.sticky or self.inflight is not None:
                self.n_dropped += 1        # dropped, never queued
            else:
                self._execute(addr, op, data)
        return cap

    def configure(self, url): pass
    def reset(self): self.ir = None
    def close(self): pass
    def write_ir(self, bs): self.ir = int(bs)

    def read_dr(self, length):
        v = self.idcode if self.ir == IR_IDCODE else self.dtmcs if self.ir == IR_DTMCS else 0
        return BitSequence(v, length=length)

    def shift_and_update_register(self, bs):           # un-pipelined path
        return BitSequence(self._scan(int(bs)), length=41)

    def write_dr(self, bs):
        v = int(bs)
        self.dr_writes.append((self.ir, v))
        if self.ir != IR_DTMCS:
            return
        if v & DTMCS_DMIHARDRESET:
            self.inflight = None
            self.sticky = 0
            self.fail_pend = False
        elif v & DTMCS_DMIRESET:
            self.sticky = 2 if self.fail_pend else 0
            self.fail_pend = False
    def change_state(self, s): pass
    def write_tms(self, bs, should_read=False): pass
    def go_idle(self): pass


def _decode(resp):
    return (resp[0] & 0x3,
            (resp[1] << 24) | (resp[2] << 16) | (resp[3] << 8) | resp[4])


def test_jtag_pipelined_batch_reads_match(monkeypatch):
    mem = {0x10: 0xDEADBEEF, 0x11: 0x12345678, 0x04: 0xCAFEBABE, 0x2A: 0x00000001}
    fake = FakeBurstJtag(mem=mem)
    t = _transport(monkeypatch, fake, pipeline=True)
    t.connect()
    assert t.batch_window >= 2
    addrs = [0x10, 0x11, 0x04, 0x2A]
    resps = t.transact_many([_req(a, OP_READ) for a in addrs], 5)
    assert [_decode(r) for r in resps] == [(0, mem[a]) for a in addrs]


def test_jtag_pipelined_batch_multichunk(monkeypatch):
    # 20 ops > _BURST_CHUNK (8): exercises chunking across sub-burst boundaries,
    # the case that overflowed pyftdi's 512-byte auto-flush and timed out.
    mem = {a: (0xA5000000 | a) for a in range(0x20, 0x34)}
    fake = FakeBurstJtag(mem=mem)
    t = _transport(monkeypatch, fake, pipeline=True)
    t.connect()
    addrs = list(mem)
    resps = t.transact_many([_req(a, OP_READ) for a in addrs], 5)
    assert [_decode(r) for r in resps] == [(0, mem[a]) for a in addrs]


def test_jtag_burst_failed_status_raises_without_replay(monkeypatch):
    # A failed (2) DMI status aborts the burst with DmiError, clears the sticky
    # error, and never re-launches anything (the ops after it were dropped by
    # the DTM). The link is usable afterwards.
    fake = FakeBurstJtag(mem={0x10: 0x1, 0x11: 0x2})
    fake._read_status = 2                               # RESP_FAILED
    t = _transport(monkeypatch, fake, pipeline=True)
    t.connect()
    with pytest.raises(DmiError):
        t.transact_many([_req(0x10, OP_READ), _req(0x11, OP_READ)], 5)
    assert fake.n_exec == 1                             # only op 0 ran; no replay
    assert fake.sticky == 0
    fake._read_status = 0
    assert _decode(t.transact(_req(0x11, OP_READ), 5)) == (0, 0x2)


def test_jtag_batch_on_by_default(monkeypatch):
    monkeypatch.delenv("ARVERN_JTAG_PIPELINE", raising=False)
    fake = FakeBurstJtag()
    t = _transport(monkeypatch, fake)                  # default -> batching on
    t.connect()
    assert t.batch_window >= 2


def test_jtag_batch_disabled_via_env(monkeypatch):
    monkeypatch.setenv("ARVERN_JTAG_PIPELINE", "0")
    fake = FakeBurstJtag()
    t = _transport(monkeypatch, fake)                  # env opt-out -> off
    t.connect()
    assert t.batch_window == 0


def test_jtag_batch_disabled_falls_back_and_correct(monkeypatch):
    fake = FakeBurstJtag(mem={0x10: 0xABCD})
    t = _transport(monkeypatch, fake, pipeline=False)  # explicit off
    t.connect()
    assert t.batch_window == 0
    resps = t.transact_many([_req(0x10, OP_READ)], 5)  # per-op fallback
    assert _decode(resps[0]) == (0, 0xABCD)


# --- T1: a busy mid-burst must never replay executed ops ----------------------
import arvern_debug.transport.jtag as jtag_mod  # noqa: E402

_N = 10
_CHUNK = 4                                              # N=10 crosses 2 boundaries
_BASE = 0x2000_0000


def _write_reqs(words):
    return [_req(SBDATA0, 2, w) for w in words]


@pytest.mark.parametrize("busy_caps", [1, 3])
@pytest.mark.parametrize("pos", range(_N))
def test_jtag_burst_busy_writes_never_replay(monkeypatch, pos, busy_caps):
    monkeypatch.setattr(jtag_mod, "_BURST_CHUNK", _CHUNK)
    fake = FakeBurstJtag(busy_at={pos: busy_caps})
    fake.sbaddr = _BASE
    t = _transport(monkeypatch, fake, pipeline=True)
    t.connect()
    words = [0xA000_0000 | i for i in range(_N)]
    resps = t.transact_many(_write_reqs(words), 5)
    assert [r[0] for r in resps] == [0] * _N
    assert fake.bus_writes == [(_BASE + 4 * i, w) for i, w in enumerate(words)]
    assert fake.sticky == 0 and fake.inflight is None


@pytest.mark.parametrize("pos", range(_N))
def test_jtag_burst_busy_reads_correct(monkeypatch, pos):
    monkeypatch.setattr(jtag_mod, "_BURST_CHUNK", _CHUNK)
    bus = {_BASE + 4 * i: 0xB000_0000 | i for i in range(_N)}
    fake = FakeBurstJtag(busy_at={pos: 1}, bus=bus)
    fake.sbaddr = _BASE
    t = _transport(monkeypatch, fake, pipeline=True)
    t.connect()
    resps = t.transact_many([_req(SBDATA0, OP_READ)] * _N, 5)
    assert [_decode(r) for r in resps] == [(0, bus[_BASE + 4 * i]) for i in range(_N)]
    assert fake.bus_reads == [_BASE + 4 * i for i in range(_N)]


def test_jtag_burst_busy_mixed_ops_keep_order(monkeypatch):
    # SBADDRESS0 write then data writes, busy on the address write itself.
    monkeypatch.setattr(jtag_mod, "_BURST_CHUNK", _CHUNK)
    fake = FakeBurstJtag(busy_at={0: 2})
    t = _transport(monkeypatch, fake, pipeline=True)
    t.connect()
    reqs = [_req(SBADDRESS0, 2, _BASE)] + _write_reqs([1, 2, 3, 4, 5])
    t.transact_many(reqs, 5)
    assert fake.bus_writes == [(_BASE + 4 * i, i + 1) for i in range(5)]


def test_jtag_burst_busy_never_clears_raises_and_hardresets(monkeypatch):
    monkeypatch.setattr(jtag_mod, "_BURST_CHUNK", _CHUNK)
    fake = FakeBurstJtag(busy_at={5: 1000})
    fake.sbaddr = _BASE
    t = _transport(monkeypatch, fake, pipeline=True, busy_retries=3)
    t.connect()
    with pytest.raises(TransportError, match="busy"):
        t.transact_many(_write_reqs(range(_N)), 5)
    assert len(fake.bus_writes) == 6                    # ops 0..5 ran once, no replay
    assert (IR_DTMCS, DTMCS_DMIHARDRESET) in fake.dr_writes
    assert fake.inflight is None and fake.sticky == 0


@pytest.mark.parametrize("pos", [0, 3, 4, 9])
def test_jtag_burst_exception_raises_no_replay(monkeypatch, pos):
    monkeypatch.setattr(jtag_mod, "_BURST_CHUNK", _CHUNK)
    fake = FakeBurstJtag(raise_at=pos)
    fake.sbaddr = _BASE
    t = _transport(monkeypatch, fake, pipeline=True)
    t.connect()
    words = list(range(0x100, 0x100 + _N))
    with pytest.raises(TransportError, match="I/O error"):
        t.transact_many(_write_reqs(words), 5)
    assert fake.bus_writes == [(_BASE + 4 * i, words[i]) for i in range(pos)]
    assert (IR_DTMCS, DTMCS_DMIHARDRESET) in fake.dr_writes


def test_jtag_burst_fail_behind_busy(monkeypatch):
    # Op 2 is busy and then completes failed: dmireset exposes failed, a second
    # dmireset clears it, the batch raises DmiError and the rest never runs.
    monkeypatch.setattr(jtag_mod, "_BURST_CHUNK", _CHUNK)
    fake = FakeBurstJtag(busy_at={2: 1}, fail_at={2})
    fake.sbaddr = _BASE
    t = _transport(monkeypatch, fake, pipeline=True)
    t.connect()
    with pytest.raises(DmiError):
        t.transact_many(_write_reqs(range(_N)), 5)
    assert len(fake.bus_writes) == 3
    assert fake.sticky == 0


# --- T2 / T3: per-op sticky state is always cleared --------------------------

def test_busy_exhaustion_next_op_gets_fresh_data(monkeypatch):
    fake = FakeBurstJtag(mem={0x10: 0x1111, 0x11: 0x2222}, busy_at={0: 20})
    t = _transport(monkeypatch, fake, pipeline=False, busy_retries=3)
    t.connect()
    with pytest.raises(TransportError, match="busy"):
        t.transact(_req(0x10, OP_READ), 5)
    assert _decode(t.transact(_req(0x11, OP_READ), 5)) == (0, 0x2222)


def test_failed_op_clears_sticky_so_next_op_runs(monkeypatch):
    fake = FakeBurstJtag(mem={0x10: 0x1111, 0x11: 0x2222}, fail_at={0})
    t = _transport(monkeypatch, fake, pipeline=False)
    t.connect()
    assert _decode(t.transact(_req(0x10, OP_READ), 5))[0] == 2
    assert _decode(t.transact(_req(0x11, OP_READ), 5)) == (0, 0x2222)


def test_per_op_io_error_wrapped(monkeypatch):
    fake = FakeBurstJtag(raise_at=0)
    t = _transport(monkeypatch, fake, pipeline=False)
    t.connect()
    with pytest.raises(TransportError, match="I/O error"):
        t.transact(_req(0x10, OP_READ), 5)


# --- T11a: unsupported abits is fatal ----------------------------------------

def test_wrong_abits_raises(monkeypatch):
    fake = FakeJtag(dtmcs=(DTMCS_OK & ~0x3F0) | (6 << 4))
    t = _transport(monkeypatch, fake)
    with pytest.raises(SyncError, match="abits"):
        t.connect()


def test_connect_io_error_wrapped(monkeypatch):
    class _Dead(FakeJtag):
        def read_dr(self, length):
            raise Exception("JtagError: device gone")      # not an OSError
    t = _transport(monkeypatch, _Dead())
    with pytest.raises(TransportError, match="I/O error"):
        t.connect()
