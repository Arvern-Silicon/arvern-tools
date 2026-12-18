# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.dm
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""RISC-V Debug Module (DM) operations for the aRVern frozen-hart core.

This is the "OpenOCD-equivalent" layer: run control, System Bus Access (memory),
and abstract Access-Register (GPR/CSR) access, built on the :class:`Dmi` codec.
It is transport-agnostic -- swapping UART for I2C changes nothing here.

The register map and semantics come from ``arvern/doc/debug_interface.md`` (§6)
and the executable bench tasks ``debug_dmi_tasks.v`` (halt/resume/reset/SBA) --
those tasks are the reference this module reimplements. Notable aRVern traits:

* **Frozen-hart** model: no Program Buffer. GPRs/CSRs are reached via the
  abstract Access-Register command, which is only valid **while the hart is
  halted**. Memory goes via SBA, which arbitrates for the core's data AHB port
  and therefore works on a **halted or running** hart.
* Over serial, DMI ``busy`` is hidden (the DTM holds the response until the
  DMI/APB access completes). That does NOT cover the background AHB transfer an
  SBA access starts: the triggering DMI write returns immediately and
  ``sbcs.sbbusy`` covers the bus cycle. SBA ops therefore check ``sbbusy`` in
  the same SBCS read that checks ``sberror`` (no extra round-trip when the bus
  keeps up) and redo an access in a polled mode if it collided with a busy
  engine (``sbbusyerror``). Polls use a wall-clock timeout -- never fixed
  sim-style delays.
"""

from __future__ import annotations

import logging
import time

from .dmi import Dmi, OP_READ, OP_WRITE, REQUEST_LEN
from .errors import AbstractError, ArvernDebugError, DmError, SbaError

_log = logging.getLogger("arvern_debug.dm")

# -- DMI register addresses (§6) ----------------------------------------------
DATA0 = 0x04
DMCONTROL = 0x10
DMSTATUS = 0x11
ABSTRACTCS = 0x16
COMMAND = 0x17
ABSTRACTAUTO = 0x18
SBCS = 0x38
SBADDRESS0 = 0x39
SBDATA0 = 0x3C

# -- DTMSTS (0x7F): DTM-local status, intercepted by arv_dtm_cmd (never reaches
# the DMI bus). READ = {16'b0, rx_fifo_depth[7:0]@[15:8], 7'b0, rx_overrun@[0]};
# WRITE bit0=1 is W1C of the sticky RX-FIFO overrun flag. The depth field lets
# the host size its request-pipelining window (see connect()). A DTM without the
# RX FIFO (or the mock) reads back 0 here -> depth 0 -> non-pipelined fallback.
DTMSTS = 0x7F
DTMSTS_DEPTH_SHIFT = 8
DTMSTS_DEPTH_MASK = 0xFF << DTMSTS_DEPTH_SHIFT
DTMSTS_OVERRUN = 1 << 0
DTMSTS_CLR_OVERRUN = 1 << 0  # W1C write payload

# -- dmcontrol (0x10) bits -----------------------------------------------------
DMCTL_HALTREQ = 1 << 31
DMCTL_RESUMEREQ = 1 << 30
DMCTL_ACKHAVERESET = 1 << 28
DMCTL_SETRESETHALTREQ = 1 << 3
DMCTL_CLRRESETHALTREQ = 1 << 2
DMCTL_NDMRESET = 1 << 1
DMCTL_DMACTIVE = 1 << 0

# -- dmstatus (0x11) bits ------------------------------------------------------
DMST_VERSION = 0x0000000F
DMST_ANYHALTED = 1 << 8
DMST_ALLHALTED = 1 << 9
DMST_ANYRUNNING = 1 << 10
DMST_ALLRUNNING = 1 << 11
DMST_ANYUNAVAIL = 1 << 12
DMST_ALLUNAVAIL = 1 << 13
DMST_ANYRESUMEACK = 1 << 16
DMST_ALLRESUMEACK = 1 << 17
DMST_ANYHAVERESET = 1 << 18
DMST_ALLHAVERESET = 1 << 19

# -- abstractcs (0x16) bits ----------------------------------------------------
ABSTRACTCS_BUSY = 1 << 12
ABSTRACTCS_CMDERR = 0x7 << 8
ABSTRACTCS_DATACOUNT = 0xF

# -- Access-Register command (0x17) fields ------------------------------------
CMD_ACCESS_REGISTER = 0  # cmdtype
AARSIZE_32 = 2 << 20
CMD_AARPOSTINCREMENT = 1 << 19  # regno auto-advances after each transfer
CMD_TRANSFER = 1 << 17
CMD_WRITE = 1 << 16
AUTOEXECDATA0 = 1  # abstractauto bit 0: a data0 access re-runs the last command

# regno namespaces
REGNO_GPR_BASE = 0x1000  # x0..x31 -> 0x1000..0x101F
MISA = 0x301
MISA_E = 1 << 4           # RV32E: only x0..x15 exist
REGNO_DCSR = 0x7B0
REGNO_DPC = 0x7B1

# -- sbcs (0x38) bits / fields -------------------------------------------------
SBCS_SBBUSYERROR = 1 << 22
SBCS_SBBUSY = 1 << 21
SBCS_SBREADONADDR = 1 << 20
SBCS_SBACCESS_SHIFT = 17
SBCS_SBAUTOINCREMENT = 1 << 16
SBCS_SBREADONDATA = 1 << 15
SBCS_SBERROR_SHIFT = 12
SBCS_SBERROR_MASK = 0x7 << SBCS_SBERROR_SHIFT

SBACCESS_8 = 0
SBACCESS_16 = 1
SBACCESS_32 = 2

# cmderr codes (abstractcs[10:8])
_CMDERR_TEXT = {
    0: "none",
    1: "busy",
    2: "not supported",
    3: "exception",
    4: "halt/resume (hart not halted)",
    5: "bus",
    7: "other",
}

# sberror codes (sbcs[14:12])
_SBERR_TEXT = {
    0: "none",
    1: "timeout",
    2: "address (AHB HRESP error)",
    3: "alignment",
    4: "unsupported size",
    7: "other",
}

# -- Sdtrig trigger CSRs (Debug Spec 1.0) -------------------------------------
TSELECT = 0x7A0
TDATA1 = 0x7A1
TDATA2 = 0x7A2
TINFO = 0x7A4

# mcontrol6 hit0 status bit (tdata1[22]): hardware sets it on the trigger that
# fired and entered Debug Mode; software clears it by writing tdata1 with bit=0.
MCONTROL6_HIT0 = 1 << 22

# mcontrol6 for an execute (instruction-address) breakpoint that enters Debug
# Mode on an exact PC match in any privilege mode. Fields (see aRVern
# arv_debug_trigger.v / RISC-V Sdtrig): type=6, dmode=1, size=any, action=1,
# match=equal, m/s/u=1, execute=1.
MCONTROL6_EXEC_BP = 0x6800105C
# Data-address watchpoint: execute=0, match=equal(0). The low two bits select
# the access type -- store[1], load[0]:
MCONTROL6_ACCESS_WP = 0x6800105B    # load=1 store=1 -> reads AND writes
MCONTROL6_ACCESS_WP_R = 0x68001059  # load=1 store=0 -> reads only
MCONTROL6_ACCESS_WP_W = 0x6800105A  # load=0 store=1 -> writes only
_WP_ACCESS = {"rw": MCONTROL6_ACCESS_WP, "r": MCONTROL6_ACCESS_WP_R,
              "w": MCONTROL6_ACCESS_WP_W}
# NAPOT variant (match=NAPOT, tdata1[10:7]=1 -> +0x80): tdata2 encodes a
# naturally-aligned power-of-2 region so one trigger can watch a whole
# variable/array instead of just its first word.
MCONTROL6_ACCESS_WP_NAPOT = MCONTROL6_ACCESS_WP | 0x80


def napot_region(addr: int, size: int):
    """Smallest naturally-aligned power-of-2 region ``[lo, lo+S)`` covering
    ``[addr, addr+size)``. Returns ``(lo, S)`` with ``S`` a power of two >= 2."""
    size = max(1, size)
    m = max(1, (size - 1).bit_length())          # S = 2**m, at least 2 bytes
    while True:
        s = 1 << m
        lo = addr & ~(s - 1)
        if addr + size <= lo + s:
            return lo, s
        m += 1


def watchpoint_tdata(addr: int, size: int, access: str = "rw"):
    """``(tdata1, tdata2, lo, hi)`` for a data watchpoint over ``[addr, addr+size)``.

    ``access`` picks the access type -- ``"r"`` reads only, ``"w"`` writes only,
    ``"rw"`` both. A single byte uses an exact-address match; anything larger uses
    a NAPOT region (which may over-cover when ``addr`` is not naturally aligned to
    the rounded-up size -- the returned ``[lo, hi)`` is what actually gets watched).
    """
    base = _WP_ACCESS[access]
    if size <= 1:
        return base, addr & 0xFFFFFFFF, addr, addr + 1
    lo, s = napot_region(addr, size)
    tdata2 = (lo | (s // 2 - 1)) & 0xFFFFFFFF     # trailing ones encode the size
    return base | 0x80, tdata2, lo, lo + s        # +0x80 = NAPOT match

# dcsr ebreak-enter-Debug bits (per privilege). Set so an injected ``ebreak``
# (software breakpoint) enters Debug Mode instead of trapping to the program.
DCSR_EBREAK_ALL = (1 << 15) | (1 << 13) | (1 << 12)  # ebreakm | ebreaks | ebreaku

# Software-breakpoint opcodes (little-endian bytes written into code memory).
EBREAK_BYTES = b"\x73\x00\x10\x00"   # ebreak    (0x00100073, 4 bytes)
C_EBREAK_BYTES = b"\x02\x90"          # c.ebreak  (0x9002, 2 bytes, RVC)

DEFAULT_TIMEOUT = 1.0  # seconds, per polled DM operation
# Re-halt after a single-step lands within a couple of link round-trips (the hart
# halts in HW before the first poll returns). The one instruction that never
# re-halts is a WFI that slept (interrupts masked during a stepie=0 step, so it
# waits forever). Bound the step re-halt poll well under DEFAULT_TIMEOUT so that
# case is detected in a fraction of a second (then recovered) rather than stalling
# a full second per stepped WFI. Harmless if it fires early on a slow link: the
# hart is already halted, so the recovery haltreq is a no-op.
STEP_REHALT_TIMEOUT = 0.25  # seconds
# step_range() sentinel: the next instruction is a WFI. Stepping it is pointless
# -- it's a NOP under dcsr.step and its wait-loop lives inside the step range, so
# range-stepping would spin forever (interrupts are masked during a step, so the
# loop never exits). The caller resumes (free-run) instead: the pending IRQ then
# vectors out of the range to its handler.
STEP_STOPPED_ON_WFI = -1
WFI_ENCODING = 0x10500073  # `wfi` (always 32-bit; no compressed form)


class DebugModule:
    """High-level Debug-Module operations over a :class:`Dmi` link."""

    def __init__(self, dmi: Dmi, timeout: float = DEFAULT_TIMEOUT):
        self.dmi = dmi
        self.timeout = float(timeout)
        self.step_timeout = min(self.timeout, STEP_REHALT_TIMEOUT)
        # RX-FIFO request-pipelining window, discovered at connect() from DTMSTS.
        # 1 = non-pipelined (one request in flight); >1 lets block memory ops
        # stream that many DMI requests ahead to defeat USB read latency.
        self.rx_fifo_depth = 0
        self.pipeline_window = 1
        # abstractauto+aarpostincrement fast register-file streaming: None until
        # probed, then True/False. When absent, read_gprs falls back to a loop.
        self._autoexec_ok = None
        # Implemented GPR count (16 on RV32E, 32 otherwise), read from misa.E on
        # first use. RV32E rejects abstract access to x16..x31 with cmderr=3.
        self._gpr_count = None

    # -- construction / session ------------------------------------------------
    @classmethod
    def over(cls, transport, timeout: float = DEFAULT_TIMEOUT) -> "DebugModule":
        """Build a DebugModule directly over a transport (wraps it in Dmi)."""
        return cls(Dmi(transport), timeout=timeout)

    def connect(self) -> None:
        """Bring the link up, activate the DM, and size the pipelining window."""
        self.dmi.connect()
        self.activate()
        self._discover_pipeline_window()

    def close(self) -> None:
        self.dmi.close()

    # -- DTM request pipelining ------------------------------------------------
    def read_dtmsts(self):
        """Read the DTM-local DTMSTS register; return ``(overrun, depth)``.

        ``depth`` is the RX-FIFO size in bytes (0 if the DTM has no FIFO, e.g. the
        mock or a DTM built without it); ``overrun`` is the sticky RX-FIFO overrun
        flag. This transaction is intercepted inside ``arv_dtm_cmd`` and never
        reaches the DMI bus, so it always succeeds.
        """
        _, val = self.dmi.xfer(DTMSTS, OP_READ)
        depth = (val & DTMSTS_DEPTH_MASK) >> DTMSTS_DEPTH_SHIFT
        overrun = bool(val & DTMSTS_OVERRUN)
        return overrun, depth

    def clear_dtm_overrun(self) -> None:
        """W1C the sticky RX-FIFO overrun flag in DTMSTS."""
        self.dmi.write(DTMSTS, DTMSTS_CLR_OVERRUN)

    def _discover_pipeline_window(self) -> None:
        """Read DTMSTS and set ``pipeline_window`` from the advertised FIFO depth.

        Window = ``depth // REQUEST_LEN - 1`` (floored at 1): as many whole 7-byte
        request frames as the FIFO holds, minus one frame of headroom so a late
        drain can never overrun it. A DTM without the RX FIFO advertises depth 0
        and falls back to window 1 (unchanged, non-pipelined behaviour). Any error
        reading DTMSTS (unexpected on a real link) also degrades to window 1.

        A transport may instead advertise a host-side batch window directly (JTAG
        has no RX FIFO but pipelines DR scans into one USB round-trip) via a
        ``batch_window`` attribute -- honoured as the pipeline window when set.
        """
        batch = getattr(self.dmi.transport, "batch_window", 0)
        if batch and batch >= 2:
            self.rx_fifo_depth = 0
            self.pipeline_window = int(batch)
            _log.debug("transport batch window -> pipeline window=%d",
                       self.pipeline_window)
            return
        try:
            overrun, depth = self.read_dtmsts()
        except Exception as exc:  # noqa: BLE001 - never let discovery break connect
            _log.debug("DTMSTS read failed (%s); pipelining disabled", exc)
            self.rx_fifo_depth = 0
            self.pipeline_window = 1
            return
        self.rx_fifo_depth = depth
        self.pipeline_window = max(1, depth // REQUEST_LEN - 1)
        if overrun:
            # Stale flag from a prior aborted session -- clear for a clean start.
            self.clear_dtm_overrun()
        _log.debug("DTM RX FIFO depth=%d -> pipeline window=%d",
                   depth, self.pipeline_window)

    # -- low-level poll helper -------------------------------------------------
    def _poll(self, addr: int, mask: int, want_set: bool, what: str, timeout=None):
        """Poll DMI register ``addr`` until ALL bits of ``mask`` are set
        (``want_set``) or all are clear, or timeout. A multi-bit mask therefore
        waits for every bit in ONE read (e.g. ``allresumeack | allhalted``).

        ``timeout`` overrides :attr:`timeout` for this poll (e.g. the shorter
        step re-halt bound). Returns the last-read value; raises
        :class:`DmError` on timeout.
        """
        to = self.timeout if timeout is None else timeout
        want = mask if want_set else 0
        deadline = time.monotonic() + to
        val = self.dmi.read(addr)
        polls = 1
        while ((val & mask) != want) and (time.monotonic() < deadline):
            val = self.dmi.read(addr)
            polls += 1
        if (val & mask) != want:
            raise DmError(
                f"timeout waiting for {what} (reg 0x{addr:02x} last=0x{val:08x}, "
                f"{polls} polls, {to}s)"
            )
        _log.debug("%s satisfied after %d polls", what, polls)
        return val

    # -- run control -----------------------------------------------------------
    def activate(self) -> None:
        """Assert ``dmactive`` (lift the DM soft-reset) and wait until it reads
        back 1. Debug Spec 1.0 / aRVern: other dmcontrol fields written in the
        access that raises ``dmactive`` are discarded, so it goes first, alone."""
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE)
        self._poll(DMCONTROL, DMCTL_DMACTIVE, True, "DM activation (dmactive)")

    def dmstatus(self) -> int:
        return self.dmi.read(DMSTATUS)

    def is_halted(self) -> bool:
        return bool(self.dmstatus() & DMST_ALLHALTED)

    def dm_version(self) -> int:
        return self.dmstatus() & DMST_VERSION

    def halt(self) -> None:
        """Halt the hart: assert haltreq, wait for ``allhalted``."""
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE)
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE | DMCTL_HALTREQ)
        try:
            self._poll(DMSTATUS, DMST_ALLHALTED, True, "hart halt (allhalted)")
        except DmError:
            # A hart that won't halt AND reports allunavail can't be reached by
            # haltreq. Read dmcontrol.ndmreset to say WHY: the DM makes a hart
            # unavailable iff ndmreset is asserted (held in system reset) OR it is
            # in Debug Mode without a drain-qualified halt. haltreq cannot clear
            # either -- ndmreset needs a dmcontrol write with ndmreset=0 (and
            # reset-halt to stop out of reset).
            st = self.dmstatus()
            # Only reason about dmstatus if it IS a dmstatus: version[3:0] must be
            # 2 (0.13) or 3 (1.0). A desynced DMI link returns shifted data --
            # 0x03a32000 is a real halted low half displaced 16 bits -- and every
            # field read out of it, allunavail included, is then meaningless.
            # Diagnosing "core-side halt-drain condition" from that sends the
            # reader hunting a hardware bug that does not exist.
            if (st & 0xF) not in (2, 3):
                raise DmError(
                    f"DMI response corrupt: dmstatus=0x{st:08x} has version="
                    f"{st & 0xF} (expected 2 or 3), so the link desynchronised "
                    "rather than the hart being unavailable. Retry; if it "
                    "persists, lower TCK or set ARVERN_JTAG_PIPELINE=0."
                ) from None
            if st & DMST_ALLUNAVAIL:
                ctl = self.dmi.read(DMCONTROL)
                if ctl & DMCTL_NDMRESET:
                    raise DmError(
                        f"hart is unavailable and held in reset "
                        f"(dmstatus=0x{st:08x}, dmcontrol.ndmreset=1): haltreq "
                        "cannot halt a hart in ndmreset. Deassert ndmreset "
                        "(dmcontrol write with ndmreset=0), or use reset-halt to "
                        "stop it out of reset."
                    ) from None
                raise DmError(
                    f"hart is unavailable (dmstatus=0x{st:08x}, allunavail=1, "
                    f"dmcontrol.ndmreset=0): it entered Debug Mode but never "
                    "drain-qualified its halt (pipeline not drained / dpc not "
                    "valid). This is a core-side halt-drain condition, not a link "
                    "or clock-gating issue."
                ) from None
            raise

    def resume(self) -> None:
        """Resume the hart: drop haltreq, assert resumereq, wait for the resume ack.

        We wait for ``allresumeack`` rather than ``allrunning``: with breakpoints
        armed the hart can resume and re-halt at another trigger faster than a DMI
        poll can ever observe the running state. ``resumeack`` still confirms the
        resume happened; a subsequent breakpoint halt is picked up by polling.

        A hart that is not halted is left alone (no-op): the DM ignores resumereq
        then and never sets ``resumeack``, so waiting for it would only time out.
        """
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE)  # drop haltreq
        if not self.is_halted():
            return                                 # already running (or in reset)
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE | DMCTL_RESUMEREQ)
        self._poll(DMSTATUS, DMST_ALLRESUMEACK, True, "hart resume (resumeack)")

    def set_resethaltreq(self) -> None:
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE | DMCTL_SETRESETHALTREQ)

    def clr_resethaltreq(self) -> None:
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE | DMCTL_CLRRESETHALTREQ)

    def ndmreset_pulse(self, settle: float = 0.01) -> None:
        """Pulse ``ndmreset``: hold the system in reset, then release it."""
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE | DMCTL_NDMRESET)
        time.sleep(settle)
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE)

    def reset(self) -> None:
        """Reset the system (ndmreset) and let it run.

        Clears ``resethaltreq`` first: the DM keeps it across resets (and across
        sessions), so a stale request from an earlier reset-halt would otherwise
        stop the hart at the reset vector."""
        self.clr_resethaltreq()
        self.ndmreset_pulse()

    def reset_halt(self) -> None:
        """Reset-halt: arm resethaltreq, pulse ndmreset, wait ``allhalted``,
        then disarm resethaltreq so later resets run normally."""
        self.set_resethaltreq()
        try:
            self.ndmreset_pulse()
            self._poll(DMSTATUS, DMST_ALLHALTED, True, "reset-halt (allhalted)")
        finally:
            self.clr_resethaltreq()

    def ack_havereset(self) -> None:
        """Clear the sticky ``havereset`` flags."""
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE | DMCTL_ACKHAVERESET)

    def step(self) -> None:
        """Single-step one instruction (hart must be halted).

        Sets ``dcsr.step``, resumes, waits for the re-halt, then clears
        ``dcsr.step``. Interrupts stay masked during the step (``stepie`` left 0).

        Stepping a ``wfi`` is the awkward case: the hart resumes into ``wfi`` and
        sleeps waiting for an interrupt instead of re-halting after one
        instruction, so the re-halt poll times out. We then force ``haltreq`` to
        pull it out of ``wfi`` before clearing the step bit -- otherwise the
        clearing abstract-CSR access would run against a *running* hart and fail
        with cmderr=4 ("hart not halted"), leaving GDB desynced.
        """
        if not self.is_halted():
            raise DmError("step() requires the hart to be halted first")
        orig = self._step_arm()
        try:
            self._step_pulse()
        finally:
            self._step_disarm(orig)

    # -- single-step primitives (arm once, pulse N times) ----------------------
    def _step_arm(self) -> int:
        """Set ``dcsr.step`` for a run of single-steps; return the prior ``dcsr``
        so :meth:`_step_disarm` can restore it. Hart must be halted. Arming once
        for a whole range-step (rather than per instruction) removes two abstract
        ``dcsr`` accesses per stepped instruction -- the dominant cost over a
        high-latency link."""
        dcsr = self.read_csr(REGNO_DCSR)
        if not (dcsr & (1 << 2)):
            self.write_csr(REGNO_DCSR, dcsr | (1 << 2))
        return dcsr

    def _step_pulse(self) -> bool:
        """Execute one instruction with ``dcsr.step`` already armed: resume and
        wait for the re-halt.

        Returns True if the instruction had to be **force-halted** -- i.e. it was
        a WFI that slept instead of retiring.

        The re-halt poll waits for ``allresumeack`` AND ``allhalted`` in the same
        dmstatus read: ``allhalted`` alone is still 1 before the resume takes
        effect, while the resumereq write clears ``resumeack`` -- so both set
        means the step really ran and re-halted, at no extra round-trip. During a ``stepie=0`` step the core
        masks interrupts, so a WFI is never woken by its IRQ and never completes;
        we time out the re-halt poll and pull the hart out with ``haltreq`` (which
        lands at WFI+4). The caller uses this flag to STOP a range-step rather
        than spin the surrounding wait-loop forever -- a WFI wait-loop lives
        entirely inside the step range and, with interrupts masked, can never
        exit, so plain range-stepping would loop to ``max_steps``. A normal
        instruction re-halts within a poll or two, so ``forced`` is False."""
        self.dmi.write(DMCONTROL, DMCTL_DMACTIVE | DMCTL_RESUMEREQ)
        try:
            self._poll(DMSTATUS, DMST_ALLRESUMEACK | DMST_ALLHALTED, True,
                       "single-step re-halt", timeout=self.step_timeout)
            return False
        except DmError:
            self.dmi.write(DMCONTROL, DMCTL_DMACTIVE | DMCTL_HALTREQ)
            try:
                self._poll(DMSTATUS, DMST_ALLHALTED, True, "single-step forced halt")
            finally:
                self.dmi.write(DMCONTROL, DMCTL_DMACTIVE)   # drop the haltreq level
            return True

    def _step_disarm(self, orig_dcsr: int) -> None:
        """Restore ``dcsr.step`` to its pre-arm value (only touches HW if it was
        clear before arming).

        Needs a halted hart (abstract CSR access). If the hart is not halted --
        e.g. the forced halt in :meth:`_step_pulse` timed out -- halt it first:
        leaving ``dcsr.step`` armed would make the next resume run one
        instruction and stop with cause=step. Raises :class:`DmError` if the hart
        cannot be halted (``dcsr.step`` may then still be set)."""
        if orig_dcsr & (1 << 2):
            return                                  # step was set before arming
        if not self.is_halted():
            try:
                self.halt()
            except DmError as exc:
                raise DmError(
                    f"cannot halt the hart to clear dcsr.step ({exc}); dcsr.step "
                    "may still be set, so the next resume could stop after one "
                    "instruction") from exc
            finally:
                self.dmi.write(DMCONTROL, DMCTL_DMACTIVE)   # drop the haltreq level
        dcsr = self.read_csr(REGNO_DCSR)
        self.write_csr(REGNO_DCSR, dcsr & ~(1 << 2))

    def step_range(self, in_range, interrupted=None, max_steps=1 << 20,
                   is_wfi=None) -> int:
        """Single-step while ``in_range(pc)`` holds. Arms ``dcsr.step`` ONCE for
        the whole run (the one valid step optimization -- it saves a per-instruction
        dcsr read/write); each instruction is then a plain resume+halt and two CSR
        reads. The resume/halt/read chain is fundamentally sequential -- a resume
        cannot be pipelined with the reads that depend on the halt it triggers, so
        every instruction pays a few serial round-trips. Returns the ``dcsr.cause``
        of the final halt, or :data:`STEP_STOPPED_ON_WFI`.

        Stops when pc leaves the range, a breakpoint/trigger fires (cause !=
        single-step), ``interrupted()`` is true, or ``max_steps``. If ``is_wfi``
        is given and the next instruction is a WFI, it returns
        :data:`STEP_STOPPED_ON_WFI` WITHOUT stepping it -- a WFI wait-loop lives
        inside the range and can't be stepped out of (interrupts are masked during
        a step, so the loop never exits and range-stepping would spin to
        ``max_steps``); the caller resumes instead so the pending IRQ can vector
        out of the range."""
        if not self.is_halted():
            self.halt()
        orig = self._step_arm()
        cause = 4
        try:
            dpc = self.read_csr(REGNO_DPC)
            for _ in range(max_steps):
                if is_wfi is not None and is_wfi(dpc):
                    return STEP_STOPPED_ON_WFI       # don't step a WFI -> spins the wait-loop
                forced = self._step_pulse()          # resume + confirm halt (force-halt wfi)
                dcsr = self.read_csr(REGNO_DCSR)
                dpc = self.read_csr(REGNO_DPC)
                cause = (dcsr >> 6) & 0x7
                if forced:                           # stepped a WFI that slept -> force-halted
                    break                            # at WFI+4; stop, don't spin the wait-loop
                if cause != 4:                       # bp/trigger/ebreak -> stop
                    break
                if not in_range(dpc):
                    break
                if interrupted is not None and interrupted():
                    break
        finally:
            self._step_disarm(orig)
        return cause

    # -- abstract Access-Register (GPR / CSR) ----------------------------------
    def _abstract_wait(self, what: str) -> None:
        """Wait for abstractcs.busy to clear, then raise on cmderr."""
        deadline = time.monotonic() + self.timeout
        cs = self.dmi.read(ABSTRACTCS)
        while (cs & ABSTRACTCS_BUSY) and (time.monotonic() < deadline):
            cs = self.dmi.read(ABSTRACTCS)
        if cs & ABSTRACTCS_BUSY:
            raise DmError(f"abstract {what}: busy stuck (abstractcs=0x{cs:08x})")
        cmderr = (cs & ABSTRACTCS_CMDERR) >> 8
        if cmderr:
            self.dmi.write(ABSTRACTCS, ABSTRACTCS_CMDERR)  # W1C
            raise AbstractError(
                f"abstract {what} failed: cmderr={cmderr} "
                f"({_CMDERR_TEXT.get(cmderr, '?')})",
                cmderr=cmderr,
            )

    def _access_register(self, regno: int, write: bool, data: int = 0):
        """Run one Access-Register command; return read value (or None)."""
        cmd = CMD_ACCESS_REGISTER | AARSIZE_32 | CMD_TRANSFER | (regno & 0xFFFF)
        if write:
            self.dmi.write(DATA0, data & 0xFFFFFFFF)
            cmd |= CMD_WRITE
        self.dmi.write(COMMAND, cmd)
        self._abstract_wait("write" if write else "read")
        if not write:
            return self.dmi.read(DATA0)
        return None

    def gpr_count(self) -> int:
        """Implemented integer registers: 16 on RV32E (misa.E), else 32.

        ``misa`` may legally read 0 or be unsupported (cmderr=2/3). Then x16 is
        probed once: cmderr=3 (exception) means it does not exist -> RV32E. The
        answer is cached once definitive; a transient failure (hart not halted,
        link error) answers 32 without caching, so the next halted call retries."""
        if self._gpr_count is None:
            try:
                try:
                    misa = self.read_csr(MISA)
                except AbstractError as exc:
                    if exc.cmderr not in (2, 3):
                        raise
                    misa = 0                        # misa not implemented
                if misa:
                    self._gpr_count = 16 if misa & MISA_E else 32
                else:
                    self._gpr_count = self._probe_x16()
            except ArvernDebugError:
                return 32
        return self._gpr_count

    def _probe_x16(self) -> int:
        """Probe x16 directly (misa is 0/unreadable): 16 if it faults with
        cmderr=3 (absent register, RV32E), 32 if it reads. Other errors propagate
        (not definitive)."""
        try:
            self._access_register(REGNO_GPR_BASE + 16, write=False)
        except AbstractError as exc:
            if exc.cmderr == 3:
                return 16
            raise
        return 32

    def read_gpr(self, n: int) -> int:
        """Read integer register x``n`` (0..31); an absent RV32E register reads 0."""
        n &= 0x1F
        if n >= self.gpr_count():
            return 0
        return self._access_register(REGNO_GPR_BASE + n, write=False)

    def write_gpr(self, n: int, value: int) -> None:
        """Write integer register x``n`` (0..31). Writes to x0 and to an absent
        RV32E register are dropped."""
        n &= 0x1F
        if n >= self.gpr_count():
            return
        self._access_register(REGNO_GPR_BASE + n, write=True, data=value)

    def read_gprs(self) -> list:
        """Read x0..x31 as a list of 32 ints; on RV32E x16..x31 are not
        accessed and read 0.

        Uses ``abstractauto`` + ``aarpostincrement`` to stream the whole file
        with one command + 32 ``data0`` reads when the core supports it; else
        (or if the fast path ever errors) falls back to 32 individual reads.
        The fallback keeps this correct on any core -- a mismatch is only slow.
        """
        # Abstract-command pipelining needs a DTM that completes each command
        # before the next frame is decoded (serial DTMs). JTAG doesn't, so it
        # advertises abstract_pipeline=False and uses the stream path below.
        count = self.gpr_count()
        pad = [0] * (32 - count)
        if self.pipeline_window >= 2 and getattr(
                self.dmi.transport, "abstract_pipeline", True):
            try:
                return self._read_gprs_pipelined(count) + pad
            except ArvernDebugError:
                pass                               # fall back to the safe paths
        if self._autoexec_ok is None:
            self._autoexec_ok = self._probe_autoexec()
        if self._autoexec_ok:
            try:
                return self._read_gprs_stream(count) + pad
            except ArvernDebugError as exc:
                # Only "not supported"/"exception" says the core can't stream;
                # a hart that isn't halted (cmderr=4) or a link hiccup is
                # transient and must not disable the fast path for the session.
                if isinstance(exc, AbstractError) and exc.cmderr in (2, 3):
                    self._autoexec_ok = False
                try:
                    self.dmi.write(ABSTRACTAUTO, 0)    # make sure autoexec is off
                except ArvernDebugError:
                    pass
        return [self.read_gpr(n) for n in range(count)] + pad

    def _read_gprs_pipelined(self, count: int = 32) -> list:
        """Read x0..x(count-1) by pipelining (write COMMAND, read DATA0) pairs in
        FIFO-window-sized batches -- a few link round-trips instead of ~64. The
        ``g`` packet does this on every stop, so it dominates interactive latency
        over a serial link. Over serial the DTM processes frames in order and each
        abstract read completes before its DATA0-read frame is decoded, so no
        per-register busy poll is needed; one cmderr check covers the run."""
        regs_per_batch = max(1, self.pipeline_window // 2)   # 2 frames per register
        out = []
        for base in range(0, count, regs_per_batch):
            cnt = min(regs_per_batch, count - base)
            specs = []
            for i in range(cnt):
                regno = REGNO_GPR_BASE + base + i
                specs.append((COMMAND, OP_WRITE, CMD_ACCESS_REGISTER | AARSIZE_32
                              | CMD_TRANSFER | (regno & 0xFFFF)))
                specs.append((DATA0, OP_READ))
            res = self.dmi.xfer_many(specs)
            out.extend(res[i * 2 + 1][1] for i in range(cnt))
        cs = self.dmi.read(ABSTRACTCS)
        if cs & ABSTRACTCS_CMDERR:
            self.dmi.write(ABSTRACTCS, ABSTRACTCS_CMDERR)   # W1C
            raise AbstractError(
                f"gpr-pipelined read failed: cmderr={(cs >> 8) & 0x7}",
                cmderr=(cs >> 8) & 0x7)
        return out

    def _probe_autoexec(self):
        """True iff abstractauto.autoexecdata0 is a live writable bit; None
        (undecided, re-probed next time) if the probe hit a link error."""
        try:
            self.dmi.write(ABSTRACTAUTO, AUTOEXECDATA0)
            ok = bool(self.dmi.read(ABSTRACTAUTO) & AUTOEXECDATA0)
            self.dmi.write(ABSTRACTAUTO, 0)
            return ok
        except ArvernDebugError:
            return None

    def _read_gprs_stream(self, count: int = 32) -> list:
        """Stream x0..x(count-1) via autoexec + post-increment.

        Prime: read x0 with post-increment (regno -> x1, data0 = x0). Then each
        ``data0`` read returns the *current* register and triggers a replay that
        loads the *next* one -- so successive reads yield x0, x1, x2, ...  The
        last register is read with autoexec turned OFF so the replay does not run
        the regno past the last register (an invalid regno -> cmderr).
        """
        cmd = (CMD_ACCESS_REGISTER | AARSIZE_32 | CMD_TRANSFER
               | CMD_AARPOSTINCREMENT | REGNO_GPR_BASE)
        self.dmi.write(COMMAND, cmd)
        self._abstract_wait("gpr-stream prime")
        regs = []
        try:
            self.dmi.write(ABSTRACTAUTO, AUTOEXECDATA0)
            for _ in range(count - 1):             # each read triggers the next
                regs.append(self.dmi.read(DATA0))
                self._abstract_wait("gpr-stream")
        finally:
            self.dmi.write(ABSTRACTAUTO, 0)        # stop before the last read
        regs.append(self.dmi.read(DATA0))          # last register (no further replay)
        return regs

    def read_csr(self, csr: int) -> int:
        """Read CSR ``csr`` (12-bit address). Note: time/timeh are unsupported
        via abstract access (cmderr=2) -- read mtime over SBA instead."""
        return self._access_register(csr & 0xFFF, write=False)

    def write_csr(self, csr: int, value: int) -> None:
        self._access_register(csr & 0xFFF, write=True, data=value)

    # -- Sdtrig hardware triggers (breakpoints / watchpoints) ------------------
    # These are CSR accesses -- valid only while the hart is halted (Debug Mode).
    def trigger_count(self) -> int:
        """Probe the number of implemented Sdtrig triggers.

        Walks ``tselect`` and checks ``tinfo``: a real trigger exists at index i
        when ``tselect`` accepts i and ``tinfo`` advertises a type above 0. That
        distinguishes a genuine 1-trigger core from a trigger-less one (whose CSR
        bank reads 0). A core without ``tinfo`` (cmderr=2) is probed through
        ``tdata1.type`` instead (non-zero = trigger present). A core built without
        triggers (``DM_TRIGGER_NR=0``) has no trigger CSRs at all: ``tselect``
        itself faults (cmderr=2/3) and the count is 0. Restores ``tselect`` to 0,
        also on error.
        """
        try:
            self.write_csr(TSELECT, 0)
        except AbstractError as exc:
            if exc.cmderr in (2, 3):
                return 0                            # no trigger CSRs in this build
            raise
        n = 0
        use_tinfo = True
        try:
            for i in range(8):
                self.write_csr(TSELECT, i)
                if self.read_csr(TSELECT) != i:
                    break
                if use_tinfo:
                    try:
                        present = (self.read_csr(TINFO) & 0xFFFE) != 0
                    except AbstractError as exc:
                        if exc.cmderr != 2:
                            raise
                        use_tinfo = False           # no tinfo: fall back to tdata1.type
                if not use_tinfo:
                    present = (self.read_csr(TDATA1) >> 28) != 0
                if not present:
                    break
                n += 1
        except BaseException:
            try:
                self.write_csr(TSELECT, 0)
            except ArvernDebugError:
                pass                                # keep the original error
            raise
        self.write_csr(TSELECT, 0)
        return n

    def set_exec_trigger(self, index: int, addr: int) -> None:
        """Program trigger ``index`` as an execute breakpoint at ``addr``.

        Disables it first so it can't fire mid-reconfigure, sets ``tdata2`` to
        the address, then writes the enabling ``mcontrol6`` (action = enter-debug).
        """
        self._set_trigger(index, addr, MCONTROL6_EXEC_BP)

    def set_access_watchpoint(self, index: int, addr: int, size: int = 1,
                              access: str = "rw"):
        """Program trigger ``index`` as a data watchpoint over ``size`` bytes at
        ``addr``. ``access`` is ``"r"`` (reads), ``"w"`` (writes) or ``"rw"``
        (both). Returns the ``(lo, hi)`` range actually watched (a NAPOT region
        may over-cover a non-aligned span). ``size<=1`` is an exact match."""
        tdata1, tdata2, lo, hi = watchpoint_tdata(addr, size, access)
        self.write_csr(TSELECT, index)
        self.write_csr(TDATA1, 0)                   # disable while editing
        self.write_csr(TDATA2, tdata2)
        self.write_csr(TDATA1, tdata1)              # enable
        return lo, hi

    def _set_trigger(self, index: int, addr: int, tdata1: int) -> None:
        self.write_csr(TSELECT, index)
        self.write_csr(TDATA1, 0)                   # disable while editing
        self.write_csr(TDATA2, addr & 0xFFFFFFFF)
        self.write_csr(TDATA1, tdata1)              # enable

    def enable_ebreak_debug(self) -> None:
        """Set dcsr.ebreak{m,s,u} so an ``ebreak`` enters Debug Mode (for SW bps)."""
        dcsr = self.read_csr(REGNO_DCSR)
        self.write_csr(REGNO_DCSR, dcsr | DCSR_EBREAK_ALL)

    def clear_trigger(self, index: int) -> None:
        """Disable trigger ``index`` (``tdata1`` = 0)."""
        self.write_csr(TSELECT, index)
        self.write_csr(TDATA1, 0)

    def read_trigger_tdata1(self, index: int) -> int:
        """Read trigger ``index``'s ``tdata1`` (selects it via ``tselect`` first)."""
        self.write_csr(TSELECT, index)
        return self.read_csr(TDATA1)

    def write_trigger_tdata1(self, index: int, tdata1: int) -> None:
        """Write trigger ``index``'s ``tdata1`` (its ``tdata2`` is left untouched).
        Used to momentarily disable then restore a watchpoint for a step-off."""
        self.write_csr(TSELECT, index)
        self.write_csr(TDATA1, tdata1)

    def read_trigger_tdata2(self, index: int) -> int:
        """Read trigger ``index``'s ``tdata2`` (match value / NAPOT range)."""
        self.write_csr(TSELECT, index)
        return self.read_csr(TDATA2)

    def write_trigger(self, index: int, tdata1: int, tdata2: int) -> None:
        """Program trigger ``index`` from raw ``tdata1``/``tdata2`` (disable while
        editing). Used to re-enable a previously disabled watchpoint on any free
        trigger slot, restoring its exact match config."""
        self.write_csr(TSELECT, index)
        self.write_csr(TDATA1, 0)
        self.write_csr(TDATA2, tdata2)
        self.write_csr(TDATA1, tdata1)

    def set_trigger_access(self, index: int, access: str) -> None:
        """Change an existing data watchpoint's access type (``"r"``/``"w"``/``"rw"``)
        in place -- only the mcontrol6 load[0]/store[1] bits change; the address,
        NAPOT range and match type (tdata2 / rest of tdata1) are preserved. ``hit0``
        is cleared on the rewrite so a stale hit isn't re-latched."""
        bits = {"rw": 0b11, "w": 0b10, "r": 0b01}[access]
        self.write_csr(TSELECT, index)
        tdata1 = self.read_csr(TDATA1)
        tdata1 = (tdata1 & ~0x3 & ~MCONTROL6_HIT0) | bits
        self.write_csr(TDATA1, tdata1)

    def check_and_clear_trigger_hit0(self, index: int) -> bool:
        """Read trigger ``index``'s ``hit0`` (did it fire?), clearing it if set.

        Reads ``tdata1[22]``; when set, writes it back with ``hit0`` cleared
        (preserving the rest of the config, keeping the trigger armed). Used
        after a trigger halt to identify exactly which trigger fired."""
        self.write_csr(TSELECT, index)
        tdata1 = self.read_csr(TDATA1)
        if tdata1 & MCONTROL6_HIT0:
            self.write_csr(TDATA1, tdata1 & ~MCONTROL6_HIT0)
            return True
        return False

    # -- System Bus Access (memory) --------------------------------------------
    def _sbcs_write(self, readonaddr=0, readondata=0, autoincr=0, access=SBACCESS_32):
        val = (
            (SBCS_SBREADONADDR if readonaddr else 0)
            | (SBCS_SBREADONDATA if readondata else 0)
            | (SBCS_SBAUTOINCREMENT if autoincr else 0)
            | ((access & 0x7) << SBCS_SBACCESS_SHIFT)
        )
        self.dmi.write(SBCS, val)

    def _sba_wait_idle(self, cs=None, addr=None) -> int:
        """Return an SBCS value with ``sbbusy=0``. ``cs`` is an SBCS value the
        caller already read: when it is idle no DMI op is spent at all; else SBCS
        is polled until idle. A stuck ``sbbusy`` raises :class:`SbaError` -- on
        aRVern that means the access never got the data bus (hart wedged on a
        slave that never returns HREADY)."""
        if cs is not None and not (cs & SBCS_SBBUSY):
            return cs
        try:
            return self._poll(SBCS, SBCS_SBBUSY, False, "SBA idle (sbbusy)")
        except DmError as exc:
            where = f" at 0x{addr:08x}" if addr is not None else ""
            raise SbaError(
                f"SBA access{where} never completed: {exc} -- the system bus "
                "stalled (hart wedged on a slave that never returns HREADY?)",
                sberror=0,
            ) from None

    def _sba_settle(self, addr: int, cs=None, redo_on_busy: bool = False) -> bool:
        """Wait for the SBA engine to go idle, then check the error latches.

        ``cs`` is an SBCS value already read (e.g. the trailing read of a
        pipelined batch); None reads it here. Raises :class:`SbaError` on
        ``sberror`` (never retried). If the only fault is ``sbbusyerror`` (a DMI
        access hit a still-busy engine and was dropped) and ``redo_on_busy`` is
        set, the latch is cleared and True is returned so the caller redoes the
        access in the polled mode; otherwise that raises too. Returns False when
        the access completed cleanly."""
        if cs is None:
            cs = self.dmi.read(SBCS)
        cs = self._sba_wait_idle(cs, addr)
        sberr = (cs & SBCS_SBERROR_MASK) >> SBCS_SBERROR_SHIFT
        busyerr = bool(cs & SBCS_SBBUSYERROR)
        if not (sberr or busyerr):
            return False
        self.dmi.write(SBCS, SBCS_SBERROR_MASK | SBCS_SBBUSYERROR)  # W1C
        if busyerr and not sberr and redo_on_busy:
            _log.debug("SBA at 0x%08x collided with sbbusy; redoing polled", addr)
            return True
        raise SbaError(
            f"SBA error at 0x{addr:08x}: sberror={sberr} "
            f"({_SBERR_TEXT.get(sberr, '?')})"
            + (" +sbbusyerror" if busyerr else ""),
            sberror=sberr,
        )

    def sba_read32(self, addr: int) -> int:
        """Read one 32-bit word at ``addr`` via System Bus Access.

        Pipelines the four frames (SBCS setup, address write that triggers the
        read, data read, error check) into ONE DMI batch when the FIFO allows --
        so a single-word read (GDB does many per stop for variables/watch/
        disassembly) pays link latency once instead of ~5 times. The DM does not
        hold the DMI response while the bus fetch runs, but over a serial link
        the next frame arrives long after a normal fetch completes. If it did not
        (slow slave, data port busy with the running hart), the SBDATA0 read hit
        a busy engine: the trailing SBCS read shows ``sbbusyerror`` and the word
        is re-read in the polled mode below. ``sberror`` latches and raises."""
        sbcs = SBCS_SBREADONADDR | ((SBACCESS_32 & 0x7) << SBCS_SBACCESS_SHIFT)
        # Single-word SBA re-arms sbcs and triggers+reads in a tight 4-op batch.
        # JTAG has no serial-frame gap, so it advertises single_sba_pipeline=False
        # and always takes the polled path. Bulk (read/write_mem_block) still
        # pipelines -- its autoincrement chaining keeps the bus fed.
        if self.pipeline_window >= 4 and getattr(
                self.dmi.transport, "single_sba_pipeline", True):
            res = self.dmi.xfer_many([
                (SBCS, OP_WRITE, sbcs),
                (SBADDRESS0, OP_WRITE, addr),   # readonaddr=1 -> triggers the read
                (SBDATA0, OP_READ),             # normally after the fetch completed
                (SBCS, OP_READ),                # -> sbbusy / sberror / sbbusyerror
            ])
            data, cs = res[2][1], res[3][1]
            if not self._sba_settle(addr, cs, redo_on_busy=True):
                return data
        # Polled: same 4 ops when the bus keeps up -- the SBCS read that checks
        # sberror also confirms sbbusy=0 before SBDATA0 is read.
        self.dmi.write(SBCS, sbcs)
        self.dmi.write(SBADDRESS0, addr)
        self._sba_settle(addr)
        return self.dmi.read(SBDATA0)

    def sba_write32(self, addr: int, data: int) -> None:
        """Write one 32-bit word ``data`` to ``addr`` via System Bus Access.

        Pipelines the four frames (SBCS setup, address, data-that-triggers-the-
        write, error check) into ONE DMI batch when the FIFO allows -- GDB plants
        and restores software breakpoints with single-word writes on every step,
        so this pays link latency once instead of ~5 times. If the trailing SBCS
        read still shows ``sbbusy`` (the bus write is in flight), SBCS is polled
        until idle so a late ``sberror`` is reported here, not on the next access.
        A write dropped by ``sbbusyerror`` never reached the bus, so it is redone
        (polled) without risk of a double write."""
        sbcs = (SBACCESS_32 & 0x7) << SBCS_SBACCESS_SHIFT
        if self.pipeline_window >= 4 and getattr(
                self.dmi.transport, "single_sba_pipeline", True):
            res = self.dmi.xfer_many([
                (SBCS, OP_WRITE, sbcs),
                (SBADDRESS0, OP_WRITE, addr),
                (SBDATA0, OP_WRITE, data),      # sbdata0 write -> triggers the bus write
                (SBCS, OP_READ),                # -> sbbusy / sberror / sbbusyerror
            ])
            if not self._sba_settle(addr, res[3][1], redo_on_busy=True):
                return
        self._sbcs_write(access=SBACCESS_32)
        self.dmi.write(SBADDRESS0, addr)
        self.dmi.write(SBDATA0, data)
        self._sba_settle(addr)

    def read_mem_block(self, addr: int, nwords: int, progress=None) -> list:
        """Read ``nwords`` 32-bit words starting at ``addr`` (word-aligned).

        Uses ``sbautoincrement`` + ``sbreadondata`` chaining so the whole block
        is 1 address write + N data reads -- far fewer DMI ops than N single
        reads. The chain is stopped before the last read so no word past the
        block is fetched.

        The SBDATA0 reads are streamed in batches of ``pipeline_window`` requests
        via :meth:`Dmi.xfer_many`, so on a real USB-serial link the ~16 ms read
        latency is paid once per batch instead of once per word. The window is
        sized (at connect) to the DTM RX-FIFO depth so it can never overrun.

        ``progress``, if given, is called ``progress(done_words, nwords)`` after
        each batch (and once at completion) so a caller can drive a progress bar
        for the whole block from within this single op.

        No per-word ``sbbusy`` poll: over a serial link each fetch normally
        completes before the next frame arrives. ``sberror``/``sbbusyerror``
        latch (and stop the chain), so one end-of-block check catches any fault.
        ``sberror`` raises. ``sbbusyerror`` -- a read that hit a still-busy
        engine (slow slave, data port busy with the running hart) and returned
        stale data -- clears the latch and re-reads the whole block in a polled
        mode from ``addr`` (the address rewrite restarts autoincrement, so this is
        exact; ``progress`` then restarts from 0).
        """
        if nwords <= 0:
            if progress:
                progress(0, 0)
            return []
        if nwords == 1:
            out = [self.sba_read32(addr)]
            if progress:
                progress(1, 1)
            return out

        self._sbcs_write(readonaddr=1, readondata=1, autoincr=1, access=SBACCESS_32)
        self.dmi.write(SBADDRESS0, addr)  # fetch word0

        # Reads 1..N-1 chain-fetch the next word; pipeline them in window-sized
        # batches. The Nth (last) read must not fetch past the block, so it is
        # preceded by a stop-chain SBCS write and issued on its own.
        out = []
        window = max(1, self.pipeline_window)
        remaining = nwords - 1
        i = 0
        while i < remaining:
            batch = min(window, remaining - i)
            resps = self.dmi.xfer_many([(SBDATA0, OP_READ)] * batch)
            out.extend(rdata for (_st, rdata) in resps)
            i += batch
            if progress:
                progress(len(out), nwords)
        # Stop chaining so the final sbdata0 read fetches nothing further.
        self._sbcs_write(readonaddr=0, readondata=0, autoincr=1, access=SBACCESS_32)
        out.append(self.dmi.read(SBDATA0))
        # sticky error latches cover the whole block
        if self._sba_settle(addr, redo_on_busy=True):
            return self._read_mem_block_polled(addr, nwords, progress)
        if progress:
            progress(nwords, nwords)
        return out

    def _read_mem_block_polled(self, addr: int, nwords: int, progress=None) -> list:
        """Slow, exact block read: wait ``sbbusy=0`` before every SBDATA0 read
        (2 DMI ops per word). Used only after the fast path hit ``sbbusyerror``;
        the engine is idle and the latches clear on entry."""
        self._sbcs_write(readonaddr=1, readondata=1, autoincr=1, access=SBACCESS_32)
        self.dmi.write(SBADDRESS0, addr)                 # fetch word0
        out = []
        for i in range(nwords):
            self._sba_settle(addr)                       # word i fetched (or raise)
            if i == nwords - 1:                          # don't fetch past the block
                self._sbcs_write(readonaddr=0, readondata=0, autoincr=1,
                                 access=SBACCESS_32)
            out.append(self.dmi.read(SBDATA0))           # word i; chains fetch i+1
            if progress:
                progress(len(out), nwords)
        return out

    def write_mem_block(self, addr: int, words, progress=None) -> None:
        """Write a sequence of 32-bit ``words`` starting at ``addr``.

        Uses ``sbautoincrement`` so it is 1 address write + N data writes, with a
        single end-of-block check rather than a per-word ``sbbusy`` poll +
        ``sberror`` read. The SBDATA0 writes are streamed in batches of
        ``pipeline_window`` via :meth:`Dmi.xfer_many`, defeating the per-word USB
        read latency on a real link (the window is sized to the DTM RX-FIFO depth
        so it can never overrun). ``sberror`` raises; ``sbbusyerror`` (a write
        that hit a still-busy engine was dropped, as is every later one) redoes
        the block in a polled mode from ``addr`` -- rewriting the words that did
        land with the same values; see :meth:`read_mem_block`.

        ``progress``, if given, is called ``progress(done_words, total_words)``
        after each batch (and once at completion).
        """
        words = [w & 0xFFFFFFFF for w in words]
        n = len(words)
        if not words:
            if progress:
                progress(0, 0)
            return
        self._sbcs_write(autoincr=1, access=SBACCESS_32)
        self.dmi.write(SBADDRESS0, addr)
        window = max(1, self.pipeline_window)
        done = 0
        for i in range(0, n, window):
            batch = words[i:i + window]
            self.dmi.xfer_many([(SBDATA0, OP_WRITE, w) for w in batch])
            done += len(batch)
            if progress:
                progress(done, n)
        # sticky error latches cover the whole block (waits out the last write)
        if self._sba_settle(addr, redo_on_busy=True):
            self._write_mem_block_polled(addr, words, progress)

    def _write_mem_block_polled(self, addr: int, words, progress=None) -> None:
        """Slow, exact block write: wait ``sbbusy=0`` after every SBDATA0 write
        (2 DMI ops per word). Used only after the fast path hit ``sbbusyerror``."""
        self._sbcs_write(autoincr=1, access=SBACCESS_32)
        self.dmi.write(SBADDRESS0, addr)
        n = len(words)
        for i, w in enumerate(words):
            self.dmi.write(SBDATA0, w)
            self._sba_settle(addr)                       # wait + check (or raise)
            if progress:
                progress(i + 1, n)

    def __repr__(self) -> str:
        return f"DebugModule(dmi={self.dmi!r}, timeout={self.timeout})"
