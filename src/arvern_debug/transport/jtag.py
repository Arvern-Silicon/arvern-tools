# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.transport.jtag
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""JTAG transport for the aRVern standard RISC-V JTAG DTM (``arv_dtm_jtag``).

Drives the 4-wire TAP via an FTDI MPSSE (pyftdi ``JtagEngine``) -- e.g. an Adafruit
FT232H. The DTM is a stock RISC-V Debug Spec 1.0 JTAG DTM, so this is the standard
DMI-over-JTAG scan protocol (see ``arvern-ips/arv_dtm/doc/arv_dtm_jtag.md``):

* IR (5 bits): IDCODE=0x01, DTMCS=0x10, DMI=0x11, BYPASS=0x1f.
* dtmcs (32b): version[3:0]=1, abits[9:4]=7, dmistat[11:10], idle[14:12],
  dmireset=bit16 (W1), dmihardreset=bit17 (W1).
* dmi (41b, LSB-first): op[1:0], data[33:2], address[40:34]. op request 1=read /
  2=write / 0=nop; response 0=success / 2=failed / 3=busy.

**DMI op protocol.** A read/write is *launched* at Update-DR (op != nop); its
result is captured on a *later* scan. So one op = a launch scan, ``idle``
Run-Test/Idle cycles, then a NOP *collect* scan that captures ``{data, op}``.

**Busy recovery is the correctness invariant.** If the collect reports BUSY the
sticky error has already latched and further ops are *dropped* until recovery:
``dtmcs.dmireset`` (clears sticky, leaves the outstanding txn intact) then
RE-COLLECT with a NOP -- **never re-launch** (a launch while busy latches sticky
again = livelock). The loop is bounded and raises rather than spins. Correctness
rests on this loop, not on idle-cycle precision (idle only lowers the busy rate).

This bridges the aRVern byte-frame ``transact(request, resp_len)`` contract to
native scans by decoding the 7-byte request and encoding a 5-byte response, so the
DM layer above is unchanged. ``DTMSTS`` (0x7F) is a serial-DTM-only register (no RX
FIFO on JTAG) -- reads are intercepted here and return 0, so pipeline discovery
settles on window 1 (un-pipelined) without a spurious DMI-bus access.

Wiring is a pyftdi URL (libusb), not a COM port. Hardware-validated on an Adafruit
FT232H against the DE0-Nano-SoC FPGA build; re-check with ``diagnostics/jtag_diag.py``.
"""

from __future__ import annotations

import logging
import os

from ..errors import ArvernDebugError, DmiError, SyncError, TransportError
from .base import Transport

_log = logging.getLogger("arvern_debug.jtag")


# Number of DMI ops to pipeline per USB round-trip when batching is enabled.
# (JTAG has no RX FIFO, so this is purely a host-side stacking chunk, not a
# device limit.) Exposed to the DM as ``pipeline_window`` so its batched
# register/memory paths engage.
JTAG_BATCH_WINDOW = 16

# Ops per stacked sub-burst. Each scan is ~30-40 MPSSE command bytes; keep a
# chunk's stacked commands comfortably under pyftdi's 512-byte auto-flush
# (JtagController.FTDI_PIPE_LEN) so the deferred reads never desync.
#
# This used to bound how much TDO data piled up undrained inside the FT232H while
# the burst kept writing -- too large and the device stopped accepting writes,
# so write_data blocked until it raised "UsbError: [Errno 60] Operation timed
# out" mid-burst. _dmi_burst now drains each capture as it is produced, so there
# is no accumulation to bound and this is purely a throughput knob: measured
# 2.81s (chunk 4) / 2.55s (8) / 2.43s (16) per 4 KiB load, all verified. 16
# matches the pipeline window, i.e. no sub-chunking at all.
# Override with ARVERN_JTAG_BURST_CHUNK.
_BURST_CHUNK = int(os.environ.get("ARVERN_JTAG_BURST_CHUNK", "16"))

# IR opcodes (5-bit)
IR_IDCODE, IR_DTMCS, IR_DMI, IR_BYPASS = 0x01, 0x10, 0x11, 0x1F
IR_LEN = 5

DMI_ABITS = 7
DMI_DR_LEN = DMI_ABITS + 34          # 41: op[1:0] + data[33:2] + address[40:34]

OP_NOP, OP_READ, OP_WRITE, OP_HARDRESET = 0, 1, 2, 3
RESP_SUCCESS, RESP_FAILED, RESP_BUSY = 0, 2, 3

DTMCS_DMIRESET = 1 << 16
DTMCS_DMIHARDRESET = 1 << 17

DTMSTS_ADDR = 0x7F                   # serial-DTM-only; intercepted (no RX FIFO on JTAG)
DEFAULT_URL = "ftdi://ftdi:232h/1"   # first FT232H


class JtagTransport(Transport):
    """DMI-over-JTAG transport via an FTDI MPSSE (pyftdi)."""

    kind = "jtag"

    # Batching *bulk* SBA (read/write_mem_block, autoincrement-chained) over JTAG
    # works -- fetches complete within the scan spacing. Two batched DM paths do
    # NOT, because they assume the serial "held response" contract JTAG can't honour
    # (a scan captures immediately, not after the op completes):
    #   abstract_pipeline    -- the COMMAND-write/DATA0-read register pipeline; over
    #                           JTAG the abstract command outruns it -> sticky failed.
    #   single_sba_pipeline  -- the single-word SBA 4-op batch (sbcs/addr/data/sbcs);
    #                           over JTAG the sbdata trigger races the bus -> wedged.
    # Both fall back to the proven per-op paths in the DM (read_gprs / sba_*).
    #
    # SBA block writes are NOT in that list. They looked like they belonged --
    # a mid-load status=2 on 0x3c -- but that was wreckage from a USB write
    # timeout inside _dmi_burst, not a DMI-level race. With the burst draining
    # each capture as it is produced, block writes batch safely: 24/24 loads
    # verified across CLI and GUI at 1-30 MHz TCK.
    abstract_pipeline = False
    single_sba_pipeline = False

    def __init__(self, url=DEFAULT_URL, frequency=1_000_000, timeout=1.0,
                 idle=None, busy_retries=None, pipeline=None):
        self.url = url or DEFAULT_URL
        self.frequency = float(frequency)
        self.timeout = float(timeout)
        self._idle_override = idle
        # Env-tunable so a "stuck busy" can be probed without an edit: if a
        # higher count clears it, sbbusy is slow (widen the budget); if not,
        # it is stuck and no amount of retrying helps.
        if busy_retries is None:
            busy_retries = os.environ.get("ARVERN_JTAG_BUSY_RETRIES", "8")
        self.busy_retries = int(busy_retries)
        self._jtag = None
        self._bits = None            # BitSequence class (set in open)
        self._ir = None              # currently-selected IR (avoid redundant IR scans)
        self.idle_cycles = 3 if idle is None else int(idle)
        self.idcode = None
        self.dtmcs = None
        # Pipelined batching: stack N DMI scans into one USB round-trip instead of
        # one round-trip per op (~10x on top of the latency-timer fix). ON by
        # default -- a big, validated win for BULK transfers (arvern-loader:
        # 33s -> 177ms, verified). Disable with ARVERN_JTAG_PIPELINE=0 (or
        # pipeline=False). The DM's batched register/single-word-SBA paths assume
        # the serial "held response" contract JTAG can't honour, so those fall back
        # to per-op (see abstract_pipeline / single_sba_pipeline); and the
        # interactive gdbserver forces pipeline=False in open_jtag, since its
        # arbitrary access can't safely batch. Bulk sequential access is safe.
        if pipeline is None:
            pipeline = os.environ.get("ARVERN_JTAG_PIPELINE", "1") != "0"
        self.batch_window = JTAG_BATCH_WINDOW if pipeline else 0

    # -- lifecycle -------------------------------------------------------------
    def open(self) -> None:
        if self._jtag is not None:
            return
        try:
            from pyftdi.jtag import JtagEngine
            from pyftdi.bits import BitSequence
        except ImportError as exc:
            raise TransportError(
                "JTAG needs pyftdi -- install the 'ftdi' extra "
                "(pip install '.[ftdi]' in the arvern-tools checkout)") from exc
        self._bits = BitSequence
        eng = JtagEngine(frequency=self.frequency)
        try:
            eng.configure(self.url)
        except Exception as exc:
            raise TransportError(
                f"could not open JTAG on {self.url!r}: {exc} "
                "(check the URL, libusb access, and that no other process holds "
                "the device)") from exc
        # pyftdi opens MPSSE with a 16ms FTDI latency timer by default, which caps
        # our request/response DMI scans at ~16ms per USB round-trip (a ~16x
        # slowdown vs OpenOCD, which uses 1ms). Drop it to the 1ms minimum -- the
        # same trick the UART fast path uses. Best-effort; backend permitting.
        try:
            eng.controller.ftdi.set_latency_timer(1)
        except Exception:  # noqa: BLE001
            _log.debug("could not lower the FTDI latency timer on the JTAG link")
        self._jtag = eng
        eng.reset()                  # Test-Logic-Reset
        self._ir = None

    def close(self) -> None:
        if self._jtag is not None:
            try:
                self._jtag.close()
            finally:
                self._jtag = None

    # -- low-level scans -------------------------------------------------------
    def _set_ir(self, ir: int) -> None:
        if self._ir != ir:
            self._jtag.write_ir(self._bits(ir, length=IR_LEN))
            self._ir = ir

    def _read_reg(self, ir: int, length: int) -> int:
        self._set_ir(ir)
        return int(self._jtag.read_dr(length))

    def _dmi_scan(self, addr: int, op: int, data: int) -> int:
        """Shift one 41-bit dmi DR (IR must already be DMI); return the captured
        (i.e. *previous* op's) value as an int."""
        val = (op & 0x3) | ((data & 0xFFFFFFFF) << 2) | ((addr & 0x7F) << 34)
        # shift_and_update_register() asserts the TAP is ALREADY in a shift state
        # -- unlike read_dr/write_dr it does not self-navigate. Coming in, the SM
        # sits in update_ir (after an IR write) or update_dr (after a prior scan),
        # so step it into shift_dr first, else pyftdi raises "Invalid state: ...".
        self._jtag.change_state("shift_dr")
        cap = self._jtag.shift_and_update_register(self._bits(val, length=DMI_DR_LEN))
        return int(cap)

    def _idle(self, n: int) -> None:
        """Clock ``n`` Run-Test/Idle cycles (the dtmcs.idle CDC-settling hint)."""
        if n > 0:
            self._jtag.go_idle()
            # pyftdi's write_tms accepts only 1..7 bits per call, so chunk it.
            # All bits are 0 -> the TAP just stays in Run-Test/Idle.
            while n > 0:
                chunk = 7 if n > 7 else n
                self._jtag.write_tms(self._bits(0, length=chunk))
                n -= chunk

    def _dtmcs_strobe(self, value: int) -> None:
        """Write ``value`` to dtmcs (dmireset/dmihardreset are W1 strobes)."""
        self._set_ir(IR_DTMCS)
        self._jtag.write_dr(self._bits(value, length=32))

    def _dmi_collect(self):
        """NOP scan: captures the outstanding op's ``{data, op}`` (launches nothing)."""
        self._set_ir(IR_DMI)
        cap = self._dmi_scan(0, OP_NOP, 0)
        return cap & 0x3, (cap >> 2) & 0xFFFFFFFF

    def _dmi_op(self, addr: int, op: int, data: int):
        """One DMI read/write: launch, idle, collect, with bounded busy recovery."""
        self._set_ir(IR_DMI)
        self._dmi_scan(addr, op, data)              # launch (captured prev discarded)
        self._idle(self.idle_cycles)
        status, rdata = self._dmi_collect()
        if status == RESP_BUSY:
            return self._recover_busy(addr, op)
        if status == RESP_FAILED:
            # A failed op is as sticky as busy: every later op would be dropped
            # (and report failed) until a dmireset. Clear it here so one DM-level
            # error doesn't wedge the session; the status still goes up.
            self._dtmcs_strobe(DTMCS_DMIRESET)
        return status, rdata

    def _recover_busy(self, addr: int, op: int):
        """Collect the outstanding op's result after a busy capture.

        Sticky busy is latched and the op that was in flight is still running.
        Clear sticky WITHOUT disturbing it (dmireset) and RE-COLLECT with a NOP --
        re-launching here would latch secondary-busy and livelock. Bounded: on
        exhaustion the DTM is hard-reset (forgets the outstanding txn and the
        sticky error) before raising, so the NEXT op can't collect this op's
        stale result as its own. A "failed behind busy" result is cleared with a
        second dmireset and returned as status 2.
        """
        tries = 0
        while True:
            tries += 1
            if tries > self.busy_retries:
                self._hard_reset_quiet()
                raise TransportError(
                    f"DMI op={op} @ 0x{addr:02x} stuck busy after {tries - 1} "
                    f"dmiresets (idle={self.idle_cycles}) -- CDC not settling / "
                    "TCK too fast?")
            self._dtmcs_strobe(DTMCS_DMIRESET)
            self._idle(self.idle_cycles + tries)    # escalate settling each retry
            status, rdata = self._dmi_collect()
            if status == RESP_BUSY:
                continue
            if status == RESP_FAILED:
                self._dtmcs_strobe(DTMCS_DMIRESET)
            return status, rdata

    def _hard_reset_quiet(self) -> None:
        """Best-effort dmihardreset + IR re-select (used before raising)."""
        self._ir = None
        try:
            self._dtmcs_strobe(DTMCS_DMIHARDRESET)
        except Exception:                          # noqa: BLE001
            self._ir = None
            _log.debug("dmihardreset failed", exc_info=True)

    # -- session ---------------------------------------------------------------
    def connect(self) -> None:
        self.open()
        try:
            self._connect()
        except ArvernDebugError:
            raise
        except Exception as exc:                     # pyftdi UsbError/JtagError, ...
            self._ir = None
            raise TransportError(f"JTAG I/O error on {self.url}: {exc}") from exc

    def _connect(self) -> None:
        self._jtag.reset()
        self._ir = None
        # IDCODE = "is the scan chain alive", not "is it the expected value"
        # (IDCODE is parameterizable). Fail fast only on stuck/dead/bit-order.
        self.idcode = self._read_reg(IR_IDCODE, 32)
        if self.idcode in (0x00000000, 0xFFFFFFFF) or not (self.idcode & 1):
            raise SyncError(
                f"JTAG IDCODE=0x{self.idcode:08x} on {self.url} -- scan chain dead, "
                "bit-order wrong, or no device (TDO stuck? check TCK/TMS/TDI/TDO "
                "wiring, TRST, and DEBUG_EN=1)")
        self.dtmcs = self._read_reg(IR_DTMCS, 32)
        version = self.dtmcs & 0xF
        abits = (self.dtmcs >> 4) & 0x3F
        idle_hint = (self.dtmcs >> 12) & 0x7
        if version != 1:
            _log.warning("dtmcs.version=%d (expected 1)", version)
        if abits != DMI_ABITS:
            # The dmi DR length (41) is built from abits=7; scanning a different
            # length would shift garbage into address/op and launch random ops.
            raise SyncError(
                f"JTAG dtmcs.abits={abits} on {self.url} (dtmcs=0x{self.dtmcs:08x}); "
                f"this tool supports abits={DMI_ABITS} only -- wrong device on the "
                "scan chain, or a multi-TAP chain?")
        if self._idle_override is None:
            self.idle_cycles = idle_hint
        self._dtmcs_strobe(DTMCS_DMIRESET)          # clear any stale sticky error
        self._set_ir(IR_DMI)
        _log.debug("JTAG up: IDCODE=0x%08x dtmcs=0x%08x idle=%d",
                   self.idcode, self.dtmcs, self.idle_cycles)

    # -- transaction (byte-frame <-> native DMI scan) --------------------------
    def transact(self, request: bytes, response_len: int) -> bytes:
        if self._jtag is None:
            raise TransportError("transact() before connect()/open()")
        addr = request[1] & 0x7F
        data = (request[2] << 24) | (request[3] << 16) | (request[4] << 8) | request[5]
        op = request[6] & 0x3
        if op == OP_HARDRESET:                       # dmi.py hardreset() issues op=3
            try:                                     # NOT a dmi-DR op=3 (that's 'busy')
                self._dtmcs_strobe(DTMCS_DMIHARDRESET)
            except Exception as exc:                 # noqa: BLE001
                self._ir = None
                raise TransportError(f"JTAG I/O error on {self.url}: {exc}") from exc
            status, rdata = RESP_SUCCESS, 0
        elif addr == DTMSTS_ADDR and op == OP_READ:
            status, rdata = RESP_SUCCESS, 0          # no RX FIFO on JTAG; keep off the bus
        elif op == OP_NOP:
            status, rdata = RESP_SUCCESS, 0
        else:
            try:
                status, rdata = self._dmi_op(addr, op, data)
            except ArvernDebugError:
                raise
            except Exception as exc:                 # pyftdi UsbError/JtagError, ...
                self.recover_link(hard=True)
                raise TransportError(f"JTAG I/O error on {self.url}: {exc}") from exc
        return bytes([status & 0x3,
                      (rdata >> 24) & 0xFF, (rdata >> 16) & 0xFF,
                      (rdata >> 8) & 0xFF, rdata & 0xFF])

    # -- pipelined batch (opt-in) ---------------------------------------------
    def transact_many(self, requests, response_len: int):
        """Pipeline a batch of DMI ops into ~one USB round-trip.

        Uses the per-op loop when batching is off, the batch is trivial, or it
        contains a non-read/write frame (decided before anything is launched).

        Once the burst has started, NO op is ever re-launched: SBA block transfers
        chain on ``sbautoincrement``, so replaying an op that already executed
        writes/reads the wrong address. On a busy capture of op ``i`` the results
        of ops ``0..i-1`` are kept, op ``i``'s result is re-collected (dmireset +
        NOP), and the burst continues from op ``i+1`` -- the ops after ``i`` were
        dropped by the DTM's sticky busy, so they never ran.

        Raises:
            DmiError: an op returned failed (status 2). The sticky error is
                cleared first; the ops after it were dropped and are NOT retried.
            TransportError: a busy op never cleared, or the USB/MPSSE I/O failed
                mid-burst. The link is resynced first; nothing is replayed, so the
                caller must treat the transfer as incomplete.
        """
        if self._jtag is None:
            raise TransportError("transact_many() before connect()/open()")
        if self.batch_window < 2 or len(requests) < 2:
            return super().transact_many(requests, response_len)
        ops = []
        for r in requests:
            addr = r[1] & 0x7F
            data = (r[2] << 24) | (r[3] << 16) | (r[4] << 8) | r[5]
            op = r[6] & 0x3
            if op not in (OP_READ, OP_WRITE):      # nop/hardreset/DTMSTS: don't pipeline
                return super().transact_many(requests, response_len)
            ops.append((addr, op, data))
        results = []
        try:
            while len(results) < len(ops):
                i = len(results)
                # Sub-chunk so the stacked MPSSE commands stay well under pyftdi's
                # 512-byte auto-flush (FTDI_PIPE_LEN).
                done, fault = self._dmi_burst(ops[i:i + _BURST_CHUNK])
                results.extend(done)
                if fault is None:
                    continue
                addr, op, _ = ops[len(results)]
                if fault == RESP_BUSY:
                    # Op is still outstanding; later launches were dropped.
                    status, rdata = self._recover_busy(addr, op)
                else:                              # RESP_FAILED: sticky -> clear it
                    self._dtmcs_strobe(DTMCS_DMIRESET)
                    status, rdata = RESP_FAILED, 0
                if status == RESP_FAILED:
                    raise DmiError(
                        f"DMI batch op on 0x{addr:02x} (op={op}) failed (status=2) "
                        f"after {len(results)} of {len(ops)} ops; link resynced, "
                        "remaining ops not issued -- retry the operation",
                        addr=addr, op=op, status=RESP_FAILED)
                results.append((status, rdata))
        except ArvernDebugError:
            raise
        except Exception as exc:                   # USB/MPSSE hiccup mid-burst
            _log.debug("JTAG burst failed", exc_info=True)
            self.recover_link(hard=True)
            raise TransportError(
                f"JTAG I/O error mid-batch on {self.url} after {len(results)} of "
                f"{len(ops)} ops: {exc}; link resynced, transfer incomplete") from exc
        return [bytes([st & 0x3, (d >> 24) & 0xFF, (d >> 16) & 0xFF,
                       (d >> 8) & 0xFF, d & 0xFF]) for (st, d) in results]

    def recover_link(self, hard: bool = False) -> None:
        """Re-sync the link. A mid-batch USB timeout leaves stale read data
        queued in the FTDI; purge it, force an IR re-select, and clear any DMI
        sticky error. ``hard`` uses dmihardreset instead of dmireset, which also
        forgets an outstanding transaction -- used after an I/O error, where it
        is unknown whether an op is still in flight (its result would otherwise
        be collected as the next op's)."""
        try:
            self._jtag.controller.ftdi.purge_buffers()
        except Exception:                          # noqa: BLE001
            pass
        self._ir = None
        try:
            self._dtmcs_strobe(DTMCS_DMIHARDRESET if hard else DTMCS_DMIRESET)
        except Exception:                          # noqa: BLE001
            self._ir = None

    def _dmi_burst(self, ops):
        """Shift DMI DR scans back-to-back, draining each capture as it is
        produced, and stop at the first non-success capture.

        Each JTAG DR scan captures the *previous* op's result, so op ``i``'s
        result is carried out by scan ``i+1`` (a trailing NOP collects the last).
        The DR shift + Exit1/Update sequencing mirrors pyftdi's own
        ``shift_and_update_register`` (write_with_read + a 2-bit TMS read, then
        BitSequence-append the held last bit) so the captured value is bit-for-bit
        identical to the non-batched path.

        Returns ``(done, fault)``: ``done`` is ``[(status, rdata), ...]`` for the
        leading ops that succeeded; ``fault`` is ``None`` if all did, else the
        status (busy/failed) captured for op ``len(done)``. On a fault, op
        ``len(done)`` was launched (and for busy is still outstanding) while every
        later op was dropped: the scan that captured the fault latched the sticky
        error before its own Update-DR, so its launch was dropped, and no further
        scans are shifted.
        """
        eng = self._jtag
        ctrl = eng.controller
        sm = eng.state_machine
        self._set_ir(IR_DMI)
        seq = list(ops) + [(0, OP_NOP, 0)]         # trailing NOP collects op[-1]
        two = self._bits(0b11, length=2)
        done = []
        for j, (addr, op, data) in enumerate(seq):
            val = (op & 0x3) | ((data & 0xFFFFFFFF) << 2) | ((addr & 0x7F) << 34)
            eng.change_state("shift_dr")
            main = ctrl.write_with_read(self._bits(val, length=DMI_DR_LEN),
                                        use_last=True)
            eng.write_tms(two, should_read=True)   # shift_dr -> exit1 -> update, reading TDO
            sm.handle_events(two)
            # Drain THIS op's capture now, instead of deferring every capture to
            # the end of the chunk. Deferring let TDO data pile up undrained in
            # the FT232H while writes kept coming, and once the device stopped
            # accepting them the host's write_data blocked until it raised
            # `UsbError: [Errno 60] Operation timed out` mid-burst. Costs nothing
            # in JTAG traffic: pyftdi's write_tms(should_read=True) already forces
            # a USB round trip per op. It also lets us stop at the first fault.
            bs = ctrl.read_from_buffer(main)
            last = ctrl.read_from_buffer(2)
            bs.append(self._bits(last.tobyte() & 0x1, length=1))
            cap = int(bs)
            if j > 0:                              # scan j carries op j-1's result
                status = cap & 0x3
                if status != RESP_SUCCESS:
                    return done, status
                done.append((status, (cap >> 2) & 0xFFFFFFFF))
            self._idle(self.idle_cycles)           # RTI settle
        return done, None

    def __repr__(self) -> str:
        return f"JtagTransport(url={self.url!r}, freq={self.frequency:.0f})"
