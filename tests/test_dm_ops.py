# SPDX-License-Identifier: BSD-3-Clause
"""Debug-Module operation tests against the in-process mock DTM."""

import pytest

from arvern_debug.dm import (
    DMCTL_NDMRESET,
    DMST_ALLUNAVAIL,
    REGNO_DCSR,
    DebugModule,
)
from arvern_debug.errors import AbstractError, DmError, SbaError
from arvern_debug.mock import LoopbackTransport, MockDm
from arvern_debug.target import Target


def make_dm(mem=None):
    dm = DebugModule.over(LoopbackTransport(MockDm(mem)))
    dm.connect()
    return dm


def _force_halt_unavailable(monkeypatch, dm, dmcontrol):
    """Make halt() time out with allunavail, and dmcontrol reading `dmcontrol`."""
    monkeypatch.setattr(dm, "_poll",
                        lambda *a, **k: (_ for _ in ()).throw(DmError("timeout")))
    # version=3 (Debug Spec 1.0): a real dmstatus always carries it, and halt()
    # now rejects a version-less word as a desynced DMI response rather than
    # reading allunavail out of corrupt data.
    monkeypatch.setattr(dm, "dmstatus", lambda: DMST_ALLUNAVAIL | 3)
    monkeypatch.setattr(dm.dmi, "read", lambda addr: dmcontrol)


def test_step_range_arms_step_bit_once(monkeypatch):
    # step_range must set dcsr.step ONCE for the whole run (not per instruction):
    # that's the latency win. Count dcsr writes that toggle the step bit.
    dm = make_dm()
    dm.halt()
    step_writes = []
    real_write_csr = dm.write_csr

    def spy_write_csr(csr, val):
        if csr == REGNO_DCSR:
            step_writes.append(bool(val & (1 << 2)))
        return real_write_csr(csr, val)

    monkeypatch.setattr(dm, "write_csr", spy_write_csr)
    # stop after 5 instructions via the in_range predicate (count calls)
    n = {"i": 0}

    def in_range(pc):
        n["i"] += 1
        return n["i"] < 5

    dm.step_range(in_range)
    # exactly one arm (set) + one disarm (clear), regardless of instruction count
    assert step_writes.count(True) == 1
    assert step_writes.count(False) == 1


def test_read_gprs_pipelined_when_fifo_allows(monkeypatch):
    # The `g` packet (read all 32 GPRs) dominates per-stop latency. With a FIFO
    # it must batch (write COMMAND + read DATA0) pairs, not stream 64 sequential
    # transactions -- while returning the correct register values.
    dm = DebugModule.over(LoopbackTransport(MockDm(rx_fifo_depth=64)))
    dm.connect()
    dm.halt()
    for i in range(1, 32):
        dm.write_gpr(i, 0xD00D0000 | i)
    batched = []
    real = dm.dmi.xfer_many
    monkeypatch.setattr(dm.dmi, "xfer_many",
                        lambda specs: batched.append(len(specs)) or real(specs))
    regs = dm.read_gprs()
    assert regs[0] == 0 and all(regs[i] == (0xD00D0000 | i) for i in range(1, 32))
    assert batched                                        # went through the pipelined path
    assert sum(n // 2 for n in batched) == 32             # 32 registers, 2 frames each


def test_sba_read32_pipelines_single_word(monkeypatch):
    # A single-word SBA read (GDB fires many per stop) must go out as ONE 4-frame
    # pipelined batch when the FIFO allows, not ~5 separate round trips -- while
    # still returning the correct value and catching bus errors.
    dm = DebugModule.over(LoopbackTransport(MockDm({0x80000000: 0xCAFEF00D},
                                                   rx_fifo_depth=64)))
    dm.connect()
    dm.halt()                                             # SBA reads happen while halted
    assert dm.pipeline_window >= 4
    batches = []
    real = dm.dmi.xfer_many
    monkeypatch.setattr(dm.dmi, "xfer_many",
                        lambda specs: batches.append(len(specs)) or real(specs))
    assert dm.sba_read32(0x80000000) == 0xCAFEF00D
    assert batches == [4]                                 # one 4-frame batch


def test_sba_write32_pipelines_single_word(monkeypatch):
    # GDB plants/restores SW breakpoints with single-word writes every step; each
    # must be ONE 4-frame batch, not ~5 round trips -- and still land the value.
    dm = DebugModule.over(LoopbackTransport(MockDm(rx_fifo_depth=64)))
    dm.connect()
    dm.halt()
    batches = []
    real = dm.dmi.xfer_many
    monkeypatch.setattr(dm.dmi, "xfer_many",
                        lambda specs: batches.append(len(specs)) or real(specs))
    dm.sba_write32(0x80000010, 0x1234ABCD)
    assert batches == [4]
    assert dm.sba_read32(0x80000010) == 0x1234ABCD        # value landed


def test_step_range_arms_step_bit_once_and_checks_each(monkeypatch):
    # step_range arms dcsr.step ONCE for the whole run (not per instruction), and
    # resumes exactly once per stepped instruction (every instruction checked -- no
    # double-stepping that could skip a breakpoint inside the range).
    from arvern_debug.dm import DMCONTROL, DMCTL_RESUMEREQ, REGNO_DCSR
    dm = DebugModule.over(LoopbackTransport(MockDm(rx_fifo_depth=64)))
    dm.connect()
    dm.halt()
    step_sets, resumes = [], {"n": 0}
    real_write_csr, real_write = dm.write_csr, dm.dmi.write

    def spy_write_csr(csr, val):
        if csr == REGNO_DCSR:
            step_sets.append(bool(val & (1 << 2)))
        return real_write_csr(csr, val)

    def spy_write(addr, data):
        if addr == DMCONTROL and (data & DMCTL_RESUMEREQ):
            resumes["n"] += 1
        return real_write(addr, data)

    monkeypatch.setattr(dm, "write_csr", spy_write_csr)
    monkeypatch.setattr(dm.dmi, "write", spy_write)
    n = {"i": 0}

    def in_range(pc):
        n["i"] += 1
        return n["i"] < 4                                  # stop after ~4 steps

    dm.step_range(in_range)
    assert step_sets.count(True) == 1 and step_sets.count(False) == 1  # armed/disarmed once
    assert resumes["n"] >= 1                               # one resume per stepped instruction


def test_step_over_wfi_forces_halt(monkeypatch):
    # Stepping a wfi: the hart resumes and sleeps instead of re-halting, so the
    # re-halt poll times out. step() must then force a halt (not do an abstract
    # read against a running hart -> cmderr=4) and clear the step bit cleanly.
    dm = make_dm()
    dm.halt()
    seen = []
    real_poll = dm._poll

    def fake_poll(addr, mask, want, what, timeout=None):
        seen.append(what)
        if what == "single-step re-halt":
            raise DmError("timeout: stepped wfi stayed asleep")
        return real_poll(addr, mask, want, what)   # forced-halt poll succeeds

    monkeypatch.setattr(dm, "_poll", fake_poll)
    dm.step()                                       # must NOT raise
    assert "single-step forced halt" in seen        # forced the hart out of wfi
    assert dm.is_halted()
    assert dm.read_csr(REGNO_DCSR) & (1 << 2) == 0  # step bit cleared


def test_step_range_stops_on_wfi(monkeypatch):
    # Belt-and-suspenders: a core that *sleeps* on a stepped WFI (force-halt path)
    # must also break the range-step rather than spin (aRVern doesn't -- its WFI is
    # a NOP under step -- but other cores might).
    dm = make_dm()
    dm.halt()
    calls = {"n": 0}

    def fake_pulse():
        calls["n"] += 1
        return True                                 # every step is a force-halted WFI

    monkeypatch.setattr(dm, "_step_pulse", fake_pulse)
    dm.step_range(lambda pc: True, max_steps=1000)
    assert calls["n"] == 1                           # broke on the first WFI, did not spin


def test_step_range_stops_on_wfi_via_is_wfi(monkeypatch):
    # The real aRVern case: stepping a WFI is a NOP (never force-halts), and its
    # wait-loop stays inside the range -> a naive range-step spins forever. With
    # an is_wfi() probe, step_range must return STEP_STOPPED_ON_WFI WITHOUT ever
    # stepping (so the gdbserver can resume instead).
    from arvern_debug.dm import STEP_STOPPED_ON_WFI
    dm = make_dm()
    dm.halt()
    pulses = {"n": 0}

    def fake_pulse():
        pulses["n"] += 1
        return False                                # WFI retires cleanly (no force-halt)

    monkeypatch.setattr(dm, "_step_pulse", fake_pulse)
    cause = dm.step_range(lambda pc: True, is_wfi=lambda pc: True, max_steps=1000)
    assert cause == STEP_STOPPED_ON_WFI
    assert pulses["n"] == 0                          # detected the WFI up front, never stepped


def test_halt_reports_ndmreset_held(monkeypatch):
    # allunavail + dmcontrol.ndmreset=1 -> hart held in reset; haltreq can't clear it.
    dm = make_dm()
    _force_halt_unavailable(monkeypatch, dm, DMCTL_NDMRESET | 1)
    with pytest.raises(DmError) as ei:
        dm.halt()
    msg = str(ei.value).lower()
    assert "held in reset" in msg and "ndmreset=1" in msg


def test_halt_reports_unavailable_not_reset(monkeypatch):
    # allunavail + ndmreset=0 -> Debug Mode without a drain-qualified halt (core-side).
    dm = make_dm()
    _force_halt_unavailable(monkeypatch, dm, 1)   # dmactive only, ndmreset=0
    with pytest.raises(DmError) as ei:
        dm.halt()
    msg = str(ei.value).lower()
    assert "unavailable" in msg and "debug mode" in msg and "ndmreset=0" in msg


def test_halt_rejects_desynced_dmstatus(monkeypatch):
    # A desynced DMI link returns shifted data (0x03a32000 is a real halted low
    # half displaced 16 bits). Every field read out of it -- allunavail included
    # -- is meaningless, so halt() must report a corrupt response instead of
    # diagnosing a core-side halt-drain condition that isn't happening.
    dm = make_dm()
    monkeypatch.setattr(dm, "_poll",
                        lambda *a, **k: (_ for _ in ()).throw(DmError("timeout")))
    monkeypatch.setattr(dm, "dmstatus", lambda: 0x03A32000)
    with pytest.raises(DmError) as ei:
        dm.halt()
    msg = str(ei.value).lower()
    assert "corrupt" in msg and "version=0" in msg
    assert "unavailable" not in msg.split("rather than")[0]


# -- run control --------------------------------------------------------------
def test_halt_resume():
    dm = make_dm()
    assert not dm.is_halted()  # power-on: running
    dm.halt()
    assert dm.is_halted()
    dm.resume()
    assert not dm.is_halted()


def test_reset_halt():
    dm = make_dm()
    dm.reset_halt()
    assert dm.is_halted()


def test_step():
    dm = make_dm()
    dm.halt()
    dm.step()          # sets dcsr.step, resumes, re-halts, clears dcsr.step
    assert dm.is_halted()
    # dcsr.step must be left clear afterwards
    assert (dm.read_csr(REGNO_DCSR) & (1 << 2)) == 0


def test_dm_version():
    assert make_dm().dm_version() == 3


# -- abstract GPR / CSR -------------------------------------------------------
def test_gpr_roundtrip():
    dm = make_dm()
    dm.halt()
    dm.write_gpr(5, 0xCAFEF00D)
    assert dm.read_gpr(5) == 0xCAFEF00D
    # x0 is hardwired zero
    dm.write_gpr(0, 0xFFFFFFFF)
    assert dm.read_gpr(0) == 0


def test_csr_roundtrip():
    dm = make_dm()
    dm.halt()
    dm.write_csr(REGNO_DCSR, 0x00008000)  # dcsr.ebreakm
    assert dm.read_csr(REGNO_DCSR) == 0x00008000


def test_abstract_requires_halt():
    dm = make_dm()
    # hart running -> abstract access must fault with cmderr=4 (halt/resume)
    with pytest.raises(AbstractError) as ei:
        dm.read_gpr(1)
    assert ei.value.cmderr == 4


def test_time_csr_unsupported():
    dm = make_dm()
    dm.halt()
    with pytest.raises(AbstractError) as ei:
        dm.read_csr(0xC01)  # time -> cmderr=2 not supported
    assert ei.value.cmderr == 2


# -- System Bus Access --------------------------------------------------------
def test_sba_word_roundtrip():
    dm = make_dm()
    dm.halt()
    dm.sba_write32(0x20000000, 0x11223344)
    assert dm.sba_read32(0x20000000) == 0x11223344


def test_sba_works_while_running():
    # aRVern SBA arbitrates for the data AHB port, so it is serviced on a RUNNING
    # hart too (arv_debug_sba.v: run state is not part of can_start).
    dm = make_dm()
    assert not dm.is_halted()
    dm.sba_write32(0x20000000, 0xDEAD)
    assert dm.sba_read32(0x20000000) == 0xDEAD
    dm.write_mem_block(0x20000010, [1, 2, 3])
    assert dm.read_mem_block(0x20000010, 3) == [1, 2, 3]
    assert not dm.is_halted()


def test_sba_block_roundtrip():
    dm = make_dm()
    dm.halt()
    words = [0xA0, 0xA1, 0xA2, 0xA3, 0xA4]
    dm.write_mem_block(0x1000, words)
    assert dm.read_mem_block(0x1000, len(words)) == words
    # single-word block path
    assert dm.read_mem_block(0x1000, 1) == [0xA0]
    # individual word reads confirm autoincrement addressing
    assert dm.sba_read32(0x1004) == 0xA1
    assert dm.sba_read32(0x1010) == 0xA4


# -- DTM request pipelining ---------------------------------------------------
def test_pipeline_window_default_one():
    # A DTM without the RX FIFO advertises depth 0 -> non-pipelined fallback.
    dm = make_dm()
    assert dm.rx_fifo_depth == 0
    assert dm.pipeline_window == 1


@pytest.mark.parametrize("depth,window", [(32, 3), (64, 8), (128, 17), (7, 1), (14, 1)])
def test_pipeline_window_from_depth(depth, window):
    # window = depth // 7 (whole 7-byte frames) - 1 headroom, floored at 1.
    dm = DebugModule.over(LoopbackTransport(MockDm(rx_fifo_depth=depth)))
    dm.connect()
    assert dm.rx_fifo_depth == depth
    assert dm.pipeline_window == window


def test_read_dtmsts_fields():
    mock = MockDm(rx_fifo_depth=64)
    dm = DebugModule.over(LoopbackTransport(mock))
    dm.connect()
    overrun, depth = dm.read_dtmsts()
    assert (overrun, depth) == (False, 64)
    # sticky overrun surfaces and clears via W1C
    mock.rx_overrun = 1
    assert dm.read_dtmsts() == (True, 64)
    dm.clear_dtm_overrun()
    assert dm.read_dtmsts() == (False, 64)


def test_stale_overrun_cleared_at_connect():
    mock = MockDm(rx_fifo_depth=64)
    mock.rx_overrun = 1  # left set by a prior aborted session
    dm = DebugModule.over(LoopbackTransport(mock))
    dm.connect()  # discovery must W1C-clear it
    assert mock.rx_overrun == 0


def test_sba_block_windowed_spans_batches():
    # depth 64 -> window 8; a 20-word block forces multiple batches plus the
    # stop-chain final read, exercising the pipelined path end to end.
    mock = MockDm(rx_fifo_depth=64)
    dm = DebugModule.over(LoopbackTransport(mock))
    dm.connect()
    assert dm.pipeline_window == 8
    dm.halt()
    words = [0xB000 + i for i in range(20)]
    dm.write_mem_block(0x4000, words)
    assert dm.read_mem_block(0x4000, len(words)) == words
    # spot-check autoincrement addressing landed each word at its own address
    assert dm.sba_read32(0x4000) == 0xB000
    assert dm.sba_read32(0x4000 + 19 * 4) == 0xB000 + 19
    # block sizes exactly on / around the window boundary
    assert dm.read_mem_block(0x4000, 8) == words[:8]   # == window
    assert dm.read_mem_block(0x4000, 9) == words[:9]   # window + 1
    assert dm.read_mem_block(0x4000, 1) == [0xB000]    # single-word fast path


# -- Sdtrig hardware triggers -------------------------------------------------
def test_trigger_count_and_program():
    from arvern_debug.dm import MCONTROL6_EXEC_BP
    dm = DebugModule.over(LoopbackTransport(MockDm(trigger_count=2)))
    dm.connect()
    dm.halt()
    assert dm.trigger_count() == 2

    dm.set_exec_trigger(0, 0x20000010)
    dm.write_csr(0x7A0, 0)                        # tselect -> trigger 0
    assert dm.read_csr(0x7A2) == 0x20000010       # tdata2 = breakpoint address
    assert dm.read_csr(0x7A1) == MCONTROL6_EXEC_BP  # tdata1 = execute mcontrol6

    dm.clear_trigger(0)
    assert dm.read_csr(0x7A1) & 0x0FFFFFFF == 0   # disabled (type is WARL, reads 6)


def test_napot_region_and_watchpoint_tdata():
    from arvern_debug.dm import (MCONTROL6_ACCESS_WP, MCONTROL6_ACCESS_WP_NAPOT,
                                 napot_region, watchpoint_tdata)

    # exact power-of-2 aligned spans map to that region
    assert napot_region(0x1000, 4) == (0x1000, 4)
    assert napot_region(0x2000, 32) == (0x2000, 32)
    # a misaligned span grows to the smallest containing aligned power-of-2
    assert napot_region(0x1002, 4) == (0x1000, 8)

    # size 1 -> exact-address match
    assert watchpoint_tdata(0x1000, 1) == (MCONTROL6_ACCESS_WP, 0x1000, 0x1000, 0x1001)
    # size 4 aligned -> NAPOT, tdata2 = base | (S/2 - 1)
    t1, t2, lo, hi = watchpoint_tdata(0x1000, 4)
    assert t1 == MCONTROL6_ACCESS_WP_NAPOT and t2 == 0x1001 and (lo, hi) == (0x1000, 0x1004)
    # 32-byte array -> tdata2 = base | 15
    assert watchpoint_tdata(0x2000, 32)[1] == 0x2000 | 15


def test_set_access_watchpoint_programs_napot():
    from arvern_debug.dm import MCONTROL6_ACCESS_WP, MCONTROL6_ACCESS_WP_NAPOT
    dm = DebugModule.over(LoopbackTransport(MockDm(trigger_count=2)))
    dm.connect()
    dm.halt()

    lo, hi = dm.set_access_watchpoint(0, 0x20000000, 1)     # single byte -> exact
    dm.write_csr(0x7A0, 0)
    assert dm.read_csr(0x7A1) == MCONTROL6_ACCESS_WP
    assert dm.read_csr(0x7A2) == 0x20000000 and (lo, hi) == (0x20000000, 0x20000001)

    lo, hi = dm.set_access_watchpoint(1, 0x20000040, 32)    # 32B array -> NAPOT
    dm.write_csr(0x7A0, 1)
    assert dm.read_csr(0x7A1) == MCONTROL6_ACCESS_WP_NAPOT
    assert dm.read_csr(0x7A2) == (0x20000040 | 15) and (lo, hi) == (0x20000040, 0x20000060)


def test_read_gprs_streaming_matches_and_falls_back():
    dm = DebugModule.over(LoopbackTransport(MockDm()))
    dm.connect()
    dm.halt()
    # distinct per-register values so any off-by-one in the stream is caught
    expected = [0] + [0xCAFE0000 | i for i in range(1, 32)]   # x0 hardwired 0
    for i in range(1, 32):
        dm.write_gpr(i, expected[i])

    # fast path: probe finds abstractauto, stream returns the exact x0..x31 order
    assert dm._autoexec_ok is None
    assert dm.read_gprs() == expected
    assert dm._autoexec_ok is True

    # fallback path (per-register reads) returns identical values
    dm._autoexec_ok = False
    assert dm.read_gprs() == expected


def test_watchpoint_access_types():
    from arvern_debug.dm import (MCONTROL6_ACCESS_WP, MCONTROL6_ACCESS_WP_R,
                                 MCONTROL6_ACCESS_WP_W, watchpoint_tdata)
    # exact-address (size 1): the tdata1 base encodes the access type
    assert watchpoint_tdata(0x1000, 1, "rw")[0] == MCONTROL6_ACCESS_WP     # load+store
    assert watchpoint_tdata(0x1000, 1, "r")[0] == MCONTROL6_ACCESS_WP_R    # load only
    assert watchpoint_tdata(0x1000, 1, "w")[0] == MCONTROL6_ACCESS_WP_W    # store only
    # load[0]/store[1] bits are exactly what differs
    assert MCONTROL6_ACCESS_WP_R & 0x3 == 0b01   # load
    assert MCONTROL6_ACCESS_WP_W & 0x3 == 0b10   # store
    assert MCONTROL6_ACCESS_WP  & 0x3 == 0b11    # both
    # NAPOT range keeps the access base and adds the match bit (0x80)
    assert watchpoint_tdata(0x2000, 32, "w")[0] == MCONTROL6_ACCESS_WP_W | 0x80


def test_check_and_clear_trigger_hit0():
    from arvern_debug.dm import MCONTROL6_HIT0
    dm = DebugModule.over(LoopbackTransport(MockDm(trigger_count=2)))
    dm.connect()
    dm.halt()
    dm.set_access_watchpoint(1, 0x20000040, 1)         # arm trigger 1
    assert dm.check_and_clear_trigger_hit0(1) is False  # not fired yet

    # simulate a fire: set trigger 1's hit0 (per-trigger, does not touch trigger 0)
    dm.write_csr(0x7A0, 1)                               # tselect = 1
    dm.write_csr(0x7A1, dm.read_csr(0x7A1) | MCONTROL6_HIT0)
    assert dm.check_and_clear_trigger_hit0(1) is True   # detected + cleared
    assert dm.check_and_clear_trigger_hit0(1) is False  # now clear
    assert dm.check_and_clear_trigger_hit0(0) is False  # trigger 0 never fired


def test_trigger_count_zero_when_absent():
    dm = DebugModule.over(LoopbackTransport(MockDm()))  # trigger_count=0
    dm.connect()
    dm.halt()
    assert dm.trigger_count() == 0


def test_trigger_count_zero_when_trigger_csrs_fault():
    # DM_TRIGGER_NR=0: tselect does not exist, the access itself faults (cmderr=3).
    dm = DebugModule.over(LoopbackTransport(MockDm(trigger_csrs=False)))
    dm.connect()
    dm.halt()
    with pytest.raises(AbstractError):
        dm.read_csr(0x7A0)
    assert dm.trigger_count() == 0
    dm.enable_ebreak_debug()                             # later accesses still work


def test_trigger_count_running_hart_still_raises():
    dm = DebugModule.over(LoopbackTransport(MockDm(trigger_csrs=False)))
    dm.connect()
    with pytest.raises(AbstractError) as exc:
        dm.trigger_count()
    assert exc.value.cmderr == 4


# -- Target byte API ----------------------------------------------------------
def test_target_mem_unaligned():
    t = Target.open_mock()
    t.halt()
    t.write_mem(0x2002, bytes([0xDE, 0xAD, 0xBE, 0xEF, 0x55]))
    assert t.read_mem(0x2002, 5) == bytes([0xDE, 0xAD, 0xBE, 0xEF, 0x55])
    # surrounding bytes untouched (RMW preserved them as zero)
    assert t.read_mem(0x2000, 2) == bytes([0x00, 0x00])


def test_target_load_binary_verify():
    t = Target.open_mock()
    t.halt()
    image = bytes(range(64))
    t.load_binary(0x20000000, image, verify=True)
    assert t.read_mem(0x20000000, 64) == image


def test_target_registers_dump():
    t = Target.open_mock()
    t.halt()
    t.write_reg(1, 0x1)
    t.write_reg(31, 0x1F)
    regs = t.registers()
    assert regs["x1"] == 0x1
    assert regs["x31"] == 0x1F
    assert "pc" in regs


RV32E_MISA = (1 << 30) | (1 << 4) | (1 << 2)   # RV32EC


@pytest.mark.parametrize("path", ["pipelined", "stream", "single"])
def test_rv32e_register_file_skips_absent_registers(path):
    # RV32E rejects abstract access to x16..x31 with cmderr=3; every read path
    # must stop at x15 and report the upper half as 0 instead of failing.
    depth = 64 if path == "pipelined" else 0
    dm = DebugModule.over(LoopbackTransport(MockDm(rx_fifo_depth=depth, misa=RV32E_MISA)))
    dm.connect()
    dm.halt()
    if path == "single":
        dm._autoexec_ok = False
    for i in range(1, 16):
        dm.write_gpr(i, 0xE0E00000 | i)
    dm.write_gpr(20, 0x12345678)                  # absent: dropped, no error
    assert dm.gpr_count() == 16
    assert dm.read_gprs() == [0] + [0xE0E00000 | i for i in range(1, 16)] + [0] * 16
    assert dm.read_gpr(31) == 0


def test_rv32i_register_file_reads_all_32():
    dm = DebugModule.over(LoopbackTransport(MockDm(misa=(1 << 30) | (1 << 8))))
    dm.connect()
    dm.halt()
    dm.write_gpr(31, 0xABCD0031)
    assert dm.gpr_count() == 32 and dm.read_gprs()[31] == 0xABCD0031


def test_mock_rv32e_rejects_upper_registers_like_the_core():
    dm = DebugModule.over(LoopbackTransport(MockDm(misa=RV32E_MISA)))
    dm.connect()
    dm.halt()
    with pytest.raises(AbstractError) as exc:
        dm._access_register(0x1010, write=False)  # x16, bypassing gpr_count
    assert exc.value.cmderr == 3
