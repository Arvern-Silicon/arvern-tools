# SPDX-License-Identifier: BSD-3-Clause
"""Regression tests for Debug-Module / mock fixes (run control, SBA busy
handling, RV32E detection, trigger probing, DMI error recovery)."""

import pytest

from arvern_debug.dm import (
    DMCONTROL,
    DMCTL_DMACTIVE,
    DMCTL_HALTREQ,
    DMCTL_RESUMEREQ,
    DMST_ALLRESUMEACK,
    DMSTATUS,
    REGNO_DCSR,
    TINFO,
    TSELECT,
    DebugModule,
)
from arvern_debug.dmi import Dmi, OP_WRITE
from arvern_debug.errors import AbstractError, DmError, DmiError, SbaError
from arvern_debug.mock import LoopbackTransport, MockDm

STEP = 1 << 2


def make(timeout=1.0, **kw):
    mock = MockDm(**kw)
    dm = DebugModule.over(LoopbackTransport(mock), timeout=timeout)
    dm.connect()
    return dm, mock


def cause(dm):
    return (dm.read_csr(REGNO_DCSR) >> 6) & 0x7


# -- D1: resethaltreq must not stay armed --------------------------------------
def test_reset_after_reset_halt_runs():
    dm, mock = make()
    dm.reset_halt()
    assert dm.is_halted() and cause(dm) == 5
    assert mock.resethaltreq is False          # disarmed once the halt landed
    dm.resume()
    dm.reset()
    assert not dm.is_halted()                  # plain reset runs again


def test_reset_clears_a_stale_resethaltreq():
    dm, mock = make()
    dm.set_resethaltreq()                      # e.g. left over from an earlier session
    dm.reset()
    assert not dm.is_halted()


def test_reset_halt_repeatable():
    dm, _ = make()
    dm.reset_halt()
    dm.reset_halt()
    assert dm.is_halted() and cause(dm) == 5


def test_mock_dmcontrol_readback_matches_rtl():
    # RTL: resethaltreq is not readable; only ndmreset[1] and dmactive[0] read back.
    dm, _ = make()
    dm.set_resethaltreq()
    assert dm.dmi.read(DMCONTROL) == DMCTL_DMACTIVE


# -- D2: a step must wait for the resume to take effect ------------------------
def test_step_waits_for_resumeack():
    dm, mock = make(resume_latency=3)
    dm.halt()
    dm.step()
    assert mock.steps == 1                     # the stepped resume really ran
    assert dm.is_halted() and cause(dm) == 4
    assert dm.read_csr(REGNO_DCSR) & STEP == 0


def test_step_range_waits_for_each_resume():
    dm, mock = make(resume_latency=2)
    dm.halt()
    n = {"i": 0}

    def in_range(pc):
        n["i"] += 1
        return n["i"] < 5

    assert dm.step_range(in_range) == 4
    assert mock.steps == 5
    assert dm.read_csr(REGNO_DCSR) & STEP == 0


def test_resume_waits_with_latency():
    dm, mock = make(resume_latency=3)
    dm.halt()
    dm.resume()
    assert not dm.is_halted()


# -- D3: resume handshake ----------------------------------------------------
def test_resume_on_running_hart_is_a_noop():
    dm, _ = make(timeout=0.2)
    assert not dm.is_halted()
    dm.resume()                                # must not time out on resumeack
    assert not dm.is_halted()


def test_mock_resumereq_clears_ack_and_needs_halted():
    dm, mock = make()
    dm.halt()
    dm.resume()
    assert dm.dmstatus() & DMST_ALLRESUMEACK
    dm.halt()
    assert dm.dmstatus() & DMST_ALLRESUMEACK   # haltreq does not clear resumeack
    dm.resume()
    dm.dmi.write(DMCONTROL, DMCTL_DMACTIVE | DMCTL_RESUMEREQ)   # hart running
    st = dm.dmstatus()
    assert not st & DMST_ALLRESUMEACK          # cleared by the write ...
    assert not dm.is_halted()                  # ... and the resume itself ignored


def test_mock_haltreq_wins_over_resumereq():
    dm, mock = make()
    dm.halt()
    dm.dmi.write(DMCONTROL, DMCTL_DMACTIVE | DMCTL_HALTREQ | DMCTL_RESUMEREQ)
    assert dm.is_halted()


# -- D4: sbbusy / sbbusyerror ----------------------------------------------------
@pytest.mark.parametrize("depth", [0, 64])
def test_sba_single_word_with_slow_bus(depth):
    dm, mock = make(rx_fifo_depth=depth, sb_busy_ops=2)
    dm.sba_write32(0x20000000, 0x11223344)
    assert dm.sba_read32(0x20000000) == 0x11223344
    dm.sba_write32(0x20000004, 0x55667788)
    assert dm.sba_read32(0x20000004) == 0x55667788
    assert mock.sbbusyerror == 0 and mock.sberror == 0


@pytest.mark.parametrize("depth", [0, 64])
def test_sba_block_with_slow_bus(depth):
    dm, mock = make(rx_fifo_depth=depth, sb_busy_ops=2)
    words = [0xA000 + i for i in range(20)]
    dm.write_mem_block(0x1000, words)
    assert [mock.mem[0x1000 + 4 * i] for i in range(20)] == words
    assert dm.read_mem_block(0x1000, 20) == words
    assert mock.sbbusyerror == 0 and mock.sberror == 0
    assert dm.read_mem_block(0x1000, 3) == words[:3]   # engine left clean


def test_sba_block_slow_bus_progress_completes():
    dm, _ = make(rx_fifo_depth=64, sb_busy_ops=1)
    seen = []
    dm.write_mem_block(0x2000, list(range(9)), progress=lambda d, n: seen.append((d, n)))
    assert seen[-1] == (9, 9)
    seen.clear()
    assert dm.read_mem_block(0x2000, 9, progress=lambda d, n: seen.append((d, n))) \
        == list(range(9))
    assert seen[-1] == (9, 9)


def test_sba_wedged_bus_raises():
    dm, _ = make(timeout=0.05, sb_busy_ops=10 ** 9)
    with pytest.raises(SbaError) as ei:
        dm.sba_read32(0x20000000)
    assert "never completed" in str(ei.value)


def test_mock_access_while_busy_sets_busyerror_and_drops():
    mock = MockDm(sb_busy_ops=3)
    mock.write_reg(DMCONTROL, DMCTL_DMACTIVE)
    mock.write_reg(0x38, 2 << 17)              # sbcs: 32-bit, no autoread
    mock.write_reg(0x39, 0x100)                # sbaddress0
    mock.write_reg(0x3C, 0xAA)                 # write starts -> busy
    mock.write_reg(0x3C, 0xBB)                 # while busy: dropped
    assert mock.read_reg(0x38) & (1 << 22)     # sbbusyerror
    mock.read_reg(0x38)
    mock.read_reg(0x38)
    assert not mock.read_reg(0x38) & (1 << 21)  # idle again
    assert mock.mem[0x100] == 0xAA
    mock.write_reg(0x39, 0x104)
    mock.write_reg(0x3C, 0xCC)                 # blocked while sbbusyerror is set
    mock.read_reg(0x38); mock.read_reg(0x38); mock.read_reg(0x38)
    assert 0x104 not in mock.mem


@pytest.mark.parametrize("depth", [0, 64])
def test_sberror_mid_block_raises_and_clears(depth):
    dm, mock = make(rx_fifo_depth=depth, sb_error_addrs={0x3008})
    with pytest.raises(SbaError) as ei:
        dm.write_mem_block(0x3000, [1, 2, 3, 4, 5])
    assert ei.value.sberror == 2
    assert mock.sberror == 0                   # latch cleared
    assert mock.mem.get(0x3000) == 1 and mock.mem.get(0x3004) == 2
    assert 0x300C not in mock.mem              # nothing after the fault
    with pytest.raises(SbaError) as ei:
        dm.read_mem_block(0x3000, 5)
    assert ei.value.sberror == 2
    assert mock.sberror == 0
    assert dm.read_mem_block(0x3000, 2) == [1, 2]   # next access works


# -- D5: activate() polls dmactive ---------------------------------------------
def test_mock_discards_fields_written_with_dmactive():
    mock = MockDm()
    mock.write_reg(DMCONTROL, DMCTL_DMACTIVE | DMCTL_HALTREQ)
    assert not mock.halted
    mock.write_reg(DMCONTROL, DMCTL_DMACTIVE | DMCTL_HALTREQ)
    assert mock.halted


def test_activate_times_out_if_dmactive_never_sets(monkeypatch):
    mock = MockDm()
    real = mock.read_reg
    monkeypatch.setattr(mock, "read_reg",
                        lambda a: 0 if a == DMCONTROL else real(a))
    dm = DebugModule.over(LoopbackTransport(mock), timeout=0.05)
    with pytest.raises(DmError, match="dmactive"):
        dm.connect()


def test_dmactive_low_soft_resets_resethaltreq():
    dm, mock = make()
    dm.set_resethaltreq()
    dm.dmi.write(DMCONTROL, 0)
    dm.activate()
    assert mock.resethaltreq is False


# -- D6: RV32E detection without a usable misa ---------------------------------
@pytest.mark.parametrize("misa", [0, None])
@pytest.mark.parametrize("depth", [0, 64])
def test_rv32e_without_misa(misa, depth):
    dm, _ = make(misa=misa, rv32e=True, rx_fifo_depth=depth)
    dm.halt()
    for i in range(1, 16):
        dm.write_gpr(i, 0x100 + i)
    assert dm.gpr_count() == 16
    regs = dm.read_gprs()
    assert regs[:16] == [0] + [0x100 + i for i in range(1, 16)]
    assert regs[16:] == [0] * 16
    assert dm.read_gpr(20) == 0


def test_rv32i_with_unreadable_misa_is_32():
    dm, _ = make(misa=None)
    dm.halt()
    assert dm.gpr_count() == 32


def test_gpr_count_caches_definitive_misa_failure(monkeypatch):
    dm, _ = make(misa=None, rv32e=True)
    dm.halt()
    calls = []
    real = dm.read_csr
    monkeypatch.setattr(dm, "read_csr", lambda c: calls.append(c) or real(c))
    for _ in range(3):
        dm.read_gpr(3)
    assert calls.count(0x301) == 1


def test_gpr_count_not_cached_while_running():
    dm, _ = make(misa=0, rv32e=True)
    assert dm.gpr_count() == 32                # hart running: undecided
    dm.halt()
    assert dm.gpr_count() == 16


# -- D7: _step_disarm must not leave dcsr.step armed ---------------------------
def test_step_disarm_halts_a_running_hart_first():
    dm, mock = make()
    dm.halt()
    orig = dm._step_arm()
    mock.halted = False                        # e.g. forced-halt poll gave up
    dm._step_disarm(orig)
    assert dm.is_halted()
    assert dm.read_csr(REGNO_DCSR) & STEP == 0


def test_step_disarm_raises_if_hart_will_not_halt(monkeypatch):
    dm, mock = make()
    dm.halt()
    orig = dm._step_arm()
    mock.halted = False
    monkeypatch.setattr(dm, "halt", lambda: (_ for _ in ()).throw(DmError("stuck")))
    with pytest.raises(DmError, match="dcsr.step"):
        dm._step_disarm(orig)


def test_step_with_failed_forced_halt_still_disarms(monkeypatch):
    dm, mock = make()
    dm.halt()
    real_poll = dm._poll

    def fake_poll(addr, mask, want, what, timeout=None):
        if what in ("single-step re-halt", "single-step forced halt"):
            mock.halted = False                # stepped insn never re-halted
            raise DmError("timeout")
        return real_poll(addr, mask, want, what, timeout)

    monkeypatch.setattr(dm, "_poll", fake_poll)
    with pytest.raises(DmError):
        dm.step()
    assert dm.is_halted()
    assert dm.read_csr(REGNO_DCSR) & STEP == 0


# -- D8: transient stream errors keep the autoexec fast path -------------------
@pytest.mark.parametrize("exc,keeps", [
    (AbstractError("x", cmderr=4), True),
    (DmiError("x"), True),
    (AbstractError("x", cmderr=3), False),
    (AbstractError("x", cmderr=2), False),
])
def test_stream_error_only_disables_on_unsupported(monkeypatch, exc, keeps):
    dm, _ = make()
    dm.halt()
    dm.write_gpr(7, 0x77)

    def boom(count=32):
        raise exc

    monkeypatch.setattr(dm, "_read_gprs_stream", boom)
    assert dm.read_gprs()[7] == 0x77           # fell back, still correct
    assert dm._autoexec_ok is keeps


# -- D10: trigger_count without tinfo, tselect restored -----------------------
@pytest.mark.parametrize("n", [0, 1, 2])
def test_trigger_count_without_tinfo(n):
    dm, _ = make(trigger_count=n, tinfo=False, tdata1_type_warl=True)
    dm.halt()
    assert dm.trigger_count() == n
    assert dm.read_csr(TSELECT) == 0


def test_trigger_count_restores_tselect_on_error(monkeypatch):
    dm, _ = make(trigger_count=2)
    dm.halt()
    real_read = dm.read_csr
    writes = []
    real_write = dm.write_csr

    tinfo_reads = {"n": 0}

    def bad_read(c):
        if c == TINFO:
            tinfo_reads["n"] += 1
            if tinfo_reads["n"] == 2:              # fail with tselect=1 selected
                raise AbstractError("boom", cmderr=5)
        return real_read(c)

    monkeypatch.setattr(dm, "read_csr", bad_read)
    monkeypatch.setattr(dm, "write_csr", lambda c, v: writes.append((c, v)) or real_write(c, v))
    with pytest.raises(AbstractError) as ei:
        dm.trigger_count()
    assert ei.value.cmderr == 5
    assert writes[-1] == (TSELECT, 0)


# -- DMI: failure recovery without retry ---------------------------------------
class _FailingTransport:
    def __init__(self, fail_index):
        self.fail_index = fail_index
        self.recovered = 0
        self.batches = 0
        self.singles = 0

    def _resp(self, ok):
        return bytes([0 if ok else 2, 0, 0, 0, 0])

    def transact(self, req, n):
        self.singles += 1
        return self._resp(False)

    def transact_many(self, reqs, n):
        self.batches += 1
        return [self._resp(i != self.fail_index) for i in range(len(reqs))]

    def recover_link(self):
        self.recovered += 1


def test_xfer_many_failure_partway_recovers_once_no_retry():
    t = _FailingTransport(fail_index=1)
    dmi = Dmi(t)
    with pytest.raises(DmiError) as ei:
        dmi.xfer_many([(0x3C, OP_WRITE, 1), (0x3C, OP_WRITE, 2), (0x3C, OP_WRITE, 3)])
    assert ei.value.addr == 0x3C
    assert t.recovered == 1 and t.batches == 1 and t.singles == 0


@pytest.mark.parametrize("op", ["read", "write"])
def test_single_op_failure_recovers_link_no_retry(op):
    t = _FailingTransport(fail_index=0)
    dmi = Dmi(t)
    with pytest.raises(DmiError):
        if op == "read":
            dmi.read(DMSTATUS)
        else:
            dmi.write(DMCONTROL, 1)
    assert t.recovered == 1 and t.singles == 1


def test_single_op_failure_tolerates_transport_without_recover():
    class Bare:
        def transact(self, req, n):
            return bytes([2, 0, 0, 0, 0])

    with pytest.raises(DmiError):
        Dmi(Bare()).read(DMSTATUS)


@pytest.mark.parametrize("depth", [0, 64])
def test_late_bus_error_on_slow_write_is_reported_here(depth):
    # The write is still on the bus at the trailing SBCS read: the error that
    # lands afterwards must be reported by THIS call, not the next access.
    dm, mock = make(rx_fifo_depth=depth, sb_busy_ops=2, sb_error_addrs={0x4000})
    with pytest.raises(SbaError) as ei:
        dm.sba_write32(0x4000, 1)
    assert ei.value.sberror == 2
    assert mock.sberror == 0
    dm.sba_write32(0x4004, 2)
    assert mock.mem[0x4004] == 2
    with pytest.raises(SbaError) as ei:
        dm.write_mem_block(0x3FF8, [7, 8, 9])
    assert ei.value.sberror == 2
    assert mock.sberror == 0
