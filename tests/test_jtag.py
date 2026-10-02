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
from arvern_debug.errors import SyncError, TransportError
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


class FakeBurstJtag:
    def __init__(self, mem=None, idcode=IDCODE_OK, dtmcs=DTMCS_OK, **kw):
        self.mem = dict(mem or {})
        self.idcode = idcode
        self.dtmcs = dtmcs
        self.ir = None
        self._pending = (0, 0)             # (status, data) the next scan will capture
        self._read_status = 0              # inject a non-success DMI status on reads
        self.controller = _BurstCtrl(self)
        self.state_machine = _SM()

    def _scan(self, val):
        addr = (val >> 34) & 0x7F
        data = (val >> 2) & 0xFFFFFFFF
        op = val & 0x3
        st, d = self._pending
        cap = (st & 0x3) | ((d & 0xFFFFFFFF) << 2)
        if op == 1:                        # READ launches; result seen next scan
            self._pending = (self._read_status, self.mem.get(addr, 0))
        elif op == 2:                      # WRITE
            self.mem[addr] = data
            self._pending = (0, 0)
        return cap                         # NOP: pending unchanged

    def configure(self, url): pass
    def reset(self): self.ir = None
    def close(self): pass
    def write_ir(self, bs): self.ir = int(bs)

    def read_dr(self, length):
        v = self.idcode if self.ir == IR_IDCODE else self.dtmcs if self.ir == IR_DTMCS else 0
        return BitSequence(v, length=length)

    def shift_and_update_register(self, bs):           # un-pipelined fallback path
        return BitSequence(self._scan(int(bs)), length=41)

    def write_dr(self, bs): pass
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


def test_jtag_burst_failed_status_recovers(monkeypatch):
    # A non-success DMI status (2=failed, as abstract-command register reads
    # provoke) must abort the burst and fall back to per-op -- never propagate /
    # wedge the session. The per-op path still surfaces the status for the DM.
    fake = FakeBurstJtag(mem={0x10: 0x1, 0x11: 0x2})
    fake._read_status = 2                               # RESP_FAILED
    t = _transport(monkeypatch, fake, pipeline=True)
    t.connect()
    resps = t.transact_many([_req(0x10, OP_READ), _req(0x11, OP_READ)], 5)
    assert len(resps) == 2
    assert all(r[0] == 2 for r in resps)               # fallback surfaced, no crash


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
