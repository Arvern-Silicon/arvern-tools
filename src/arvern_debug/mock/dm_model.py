# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.mock.dm_model
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""A pure-Python model of the aRVern Debug Module + a DMI-over-serial frontend.

This is the software analog of the RTL block-level bench's ``dmi_slave_model.v``:
a fake DTM that answers the exact ``[0x55][addr][data][op]`` / ``[status][data]``
wire protocol, backed by a toy DM register model (dmcontrol/dmstatus, abstract
Access-Register with a GPR/CSR file, and System Bus Access over a dict-backed
memory). It lets the whole core lib + CLI be regression-tested headless, with no
serial port and no hardware.

It is intentionally faithful where the host code depends on semantics, matching
``arv_debug_dm.v`` / ``arv_debug_sba.v``: halt/run state; the resume handshake
(resumereq clears resumeack, is ignored unless halted, haltreq in the same write
wins); resethaltreq (clr wins, survives the ndmreset it acts on, not readable,
soft-reset by dmactive); dmactive (fields written in the access that raises it
are discarded); abstract cmderr gating on "hart not halted"; SBA on a halted OR
running hart, autoincrement + readondata chaining, sbbusyerror/sberror gating
and W1C clears. It is simplified elsewhere (single hart, no execution engine,
abstractcs.busy never set -- as on the RTL, where it is never observable).

Timing is instantaneous by default. Opt-in knobs model a slower target:

* ``resume_latency=N`` -- a resume takes effect only on the (N+1)-th dmstatus
  read after the resumereq write (hart still halted, resumeack=0 meanwhile);
  a stepped resume then re-halts with cause=4 and bumps :attr:`steps`.
* ``sb_busy_ops=N`` -- an accepted SBA access keeps ``sbbusy=1`` for the next N
  DMI transactions and only then completes (read data lands in sbdata0,
  autoincrement applies). An sbaddress0 write, sbdata0 write or sbdata0 read
  while busy sets ``sbbusyerror`` and is dropped, as on the RTL.
* ``sb_error_addrs`` -- word addresses whose bus access fails (sberror=2).
"""

from __future__ import annotations

# DMI register addresses (mirror dm.py)
DATA0 = 0x04
DMCONTROL = 0x10
DMSTATUS = 0x11
HARTINFO = 0x12
ABSTRACTCS = 0x16
COMMAND = 0x17
ABSTRACTAUTO = 0x18
HALTSUM0 = 0x40
SBCS = 0x38
SBADDRESS0 = 0x39
SBDATA0 = 0x3C
DTMSTS = 0x7F  # DTM-local status (RX-FIFO depth + sticky overrun); never hits the DM

OP_NOP, OP_READ, OP_WRITE, OP_HARDRESET = 0, 1, 2, 3
ST_OK, ST_FAILED = 0, 2

MASK32 = 0xFFFFFFFF



_DCSR_RESET = 0x600   # dcsr reset value: stopcount=stoptime=1 (core 1.1.0)

class MockDm:
    """In-memory Debug Module model with a DMI-over-serial byte frontend."""

    def __init__(self, mem=None, rx_fifo_depth=0, trigger_count=0, misa=0,
                 rv32e=None, tinfo=True, tdata1_type_warl=True,
                 resume_latency=0, sb_busy_ops=0, sb_error_addrs=None,
                 trigger_csrs=True):
        # Sdtrig trigger model (for the core-info probe): tselect is WARL-clamped
        # to [0, trigger_count-1] and tinfo advertises mcontrol6 for live triggers.
        # tdata1/tdata2 are stored PER trigger (indexed by tselect) so a debugger
        # can tell triggers apart -- e.g. read a per-trigger hit0 (tdata1[22]).
        # tinfo=False models a core without tinfo (access -> cmderr=2);
        # tdata1_type_warl (default, the aRVern RTL behaviour) makes tdata1.type
        # read 6 for every live trigger even when disarmed; False reads back the
        # raw value written (a core whose type field is writable).
        # trigger_csrs=False models a core built without triggers, as the aRVern RTL
        # does with DM_TRIGGER_NR=0: the CSRs 0x7A0-0x7A5 are absent (cmderr=3).
        self.trigger_count = trigger_count
        self._trigger_csrs = bool(trigger_csrs)
        self._tselect = 0
        self._tdata1 = [0] * max(1, trigger_count)
        self._tdata2 = [0] * max(1, trigger_count)
        self._tinfo = bool(tinfo)
        self._tdata1_type_warl = bool(tdata1_type_warl)
        # misa=None -> misa not implemented (abstract access -> cmderr=2).
        # rv32e (default: misa.E) decides whether x16..x31 exist, independently
        # of what misa reports (misa may legally read 0).
        self._misa = None if misa is None else misa & 0xFFFFFFFF
        self._rv32e = bool((self._misa or 0) & (1 << 4)) if rv32e is None else bool(rv32e)
        # opt-in timing knobs (see module docstring)
        self.resume_latency = int(resume_latency)
        self._resume_pending = None   # dmstatus reads left before a resume lands
        self.steps = 0                # stepped resumes that executed (re-halted cause=4)
        self.sb_busy_ops = int(sb_busy_ops)
        self.sb_error_addrs = {a & ~0x3 for a in (sb_error_addrs or ())}
        self._op = 0                  # DMI transaction counter (SBA busy timing)
        self._sb_busy_until = -1      # sbbusy=1 while _op <= this
        self._sb_done = None          # completion of the in-flight SBA access
        # DTM-local state (not part of the DM). rx_fifo_depth is advertised in
        # DTMSTS[15:8] so the host can size its request-pipelining window; the
        # default 0 models a DTM without the RX FIFO (host falls back to window
        # 1 = non-pipelined). Set >0 to exercise the batched xfer_many path.
        self.rx_fifo_depth = rx_fifo_depth & 0xFF
        self.rx_overrun = 0

        # architectural state
        self.dmactive = 0
        self.ndmreset = 0
        self._in_reset = False
        self.resethaltreq = False
        self.halted = False
        self.resumeack = False  # set when the hart acknowledges a resume request
        self.havereset = True  # power-on sets havereset
        self.data0 = 0
        self._autoexec = 0    # abstractauto.autoexecdata0 (bit 0)
        self._last_cmd = 0    # last Access-Register command (for autoexec replay)
        self.cmderr = 0
        self.gpr = [0] * 32
        self.csr = {0x7B0: _DCSR_RESET, 0x7B1: 0}  # dcsr (stopcount/stoptime reset 1), dpc

        # SBA state
        self.sb_readonaddr = 0
        self.sb_readondata = 0
        self.sb_autoincr = 0
        self.sb_access = 2  # reset value = 32-bit
        self.sbaddress0 = 0
        self.sbdata0 = 0
        self.sberror = 0
        self.sbbusyerror = 0

        # backing memory: word-address -> 32-bit value
        self.mem = dict(mem) if mem else {}

    # -- memory helpers --------------------------------------------------------
    def _mem_read(self, addr):
        return self.mem.get(addr & ~0x3, 0) & MASK32

    def _mem_write(self, addr, value):
        self.mem[addr & ~0x3] = value & MASK32

    def _sb_size(self):
        return 1 << self.sb_access  # 32-bit access=2 -> 4 bytes

    # -- opt-in timing ---------------------------------------------------------
    def _tick(self):
        """One DMI transaction elapses: complete an SBA access whose busy window
        has run out (before this transaction observes the engine)."""
        self._op += 1
        if self._sb_done is not None and self._op > self._sb_busy_until:
            done, self._sb_done = self._sb_done, None
            done()

    def _sb_busy(self):
        return self._sb_done is not None and self._op <= self._sb_busy_until

    def _sb_no_err(self):
        return self.sberror == 0 and not self.sbbusyerror

    def _sb_start(self, write, data=0):
        """Accept a bus access at sbaddress0 (address frozen for the transfer;
        autoincrement and read data land at completion, as in arv_debug_sba.v)."""
        a = self.sbaddress0

        def done():
            if (a & ~0x3) in self.sb_error_addrs:
                self.sberror = 2             # AHB HRESP error -> sberror=2 (no incr)
                return
            if write:
                self._mem_write(a, data)
            else:
                self.sbdata0 = self._mem_read(a)
            if self.sb_autoincr:
                self.sbaddress0 = (a + self._sb_size()) & MASK32

        if self.sb_busy_ops <= 0:
            done()
        else:
            self._sb_busy_until = self._op + self.sb_busy_ops
            self._sb_done = done

    def _do_resume(self):
        """The hart leaves Debug Mode: resumeack sets; with dcsr.step it executes
        one instruction (no engine here) and re-halts with cause=4."""
        self._resume_pending = None
        self.resumeack = True
        if self.csr.get(0x7B0, 0) & (1 << 2):
            self.halted = True
            self.steps += 1
            self._set_dcsr_cause(4)          # single-step
        else:
            self.halted = False

    # -- DMI register read -----------------------------------------------------
    def read_reg(self, addr):
        self._tick()
        if addr == DMSTATUS and self._resume_pending is not None:
            if self._resume_pending > 0:
                self._resume_pending -= 1    # resume not landed yet: still halted
            else:
                self._do_resume()
        if addr == DMSTATUS:
            val = 0x3  # version = 3 (Debug Spec 1.0)
            val |= 1 << 5  # hasresethaltreq
            val |= 1 << 7  # authenticated
            if self._in_reset:
                val |= (1 << 12) | (1 << 13)  # any/allunavail
            elif self.halted:
                val |= (1 << 8) | (1 << 9)   # any/allhalted
            else:
                val |= (1 << 10) | (1 << 11)  # any/allrunning
            if self.resumeack:
                val |= (1 << 16) | (1 << 17)  # any/allresumeack
            if self.havereset:
                val |= (1 << 18) | (1 << 19)  # any/allhavereset
            return val
        if addr == DMCONTROL:
            return (self.ndmreset << 1) | (self.dmactive & 1)  # only these read back
        if addr == ABSTRACTCS:
            return (1) | (self.cmderr << 8)  # datacount=1, busy=0
        if addr == HARTINFO:
            return 0
        if addr == HALTSUM0:
            return 1 if self.halted else 0
        if addr == COMMAND:
            return 0  # WARZ
        if addr == ABSTRACTAUTO:
            return self._autoexec & 1        # autoexecdata0; upper bits WARL-0
        if addr == DATA0:
            val = self.data0 & MASK32        # pre-replay value is what this read returns
            if self._autoexec:
                self._exec_command(self._last_cmd)   # re-run last cmd -> loads next data0
            return val
        if addr == SBCS:
            return self._read_sbcs()
        if addr == SBADDRESS0:
            return self.sbaddress0 & MASK32
        if addr == SBDATA0:
            return self._read_sbdata0()
        if addr == DTMSTS:  # DTM-local: {depth[15:8], overrun[0]}
            return (self.rx_fifo_depth << 8) | (self.rx_overrun & 1)
        return 0

    def _read_sbcs(self):
        val = 1 << 29                       # sbversion = 1
        val |= self.sb_readonaddr << 20
        val |= (self.sb_access & 0x7) << 17
        val |= self.sb_autoincr << 16
        val |= self.sb_readondata << 15
        val |= (self.sberror & 0x7) << 12
        val |= self.sbbusyerror << 22
        val |= (1 << 21) if self._sb_busy() else 0   # sbbusy
        val |= 32 << 5                      # sbasize = 32
        val |= 0x7                          # sbaccess8/16/32 supported
        return val

    def _read_sbdata0(self):
        # SBA arbitrates for the data port: serviced on a halted OR running hart.
        result = self.sbdata0 & MASK32
        if self._sb_busy():
            self.sbbusyerror = 1             # read while busy: stale data, no new access
            return result
        if self.sb_readondata and self._sb_no_err():
            self._sb_start(write=False)      # return current value, fetch the next word
        return result

    # -- DMI register write ----------------------------------------------------
    def write_reg(self, addr, data):
        self._tick()
        data &= MASK32
        if addr == DMCONTROL:
            self._write_dmcontrol(data)
        elif addr == DATA0:
            self.data0 = data
            if self._autoexec:
                self._exec_command(self._last_cmd)   # data0 access re-runs last cmd
        elif addr == ABSTRACTAUTO:
            self._autoexec = data & 1                # only autoexecdata0 (bit 0)
        elif addr == ABSTRACTCS:
            if (data >> 8) & 0x7:  # W1C cmderr
                self.cmderr = 0
        elif addr == COMMAND:
            self._last_cmd = data                    # remembered for autoexec replay
            self._exec_command(data)
        elif addr == SBCS:
            self._write_sbcs(data)
        elif addr == SBADDRESS0:
            self._write_sbaddress0(data)
        elif addr == SBDATA0:
            self._write_sbdata0(data)
        elif addr == DTMSTS:
            if data & 1:  # W1C the sticky RX-FIFO overrun flag
                self.rx_overrun = 0
        # everything else: dropped (WARL / RO)

    def _set_dcsr_cause(self, cause):
        """Model dcsr.cause[8:6] on a halt so the host can read the halt reason."""
        self.csr[0x7B0] = (self.csr.get(0x7B0, 0) & ~(0x7 << 6)) | ((cause & 0x7) << 6)

    def _release_reset(self):
        """ndmreset deasserted: the hart comes out of reset, halting at the reset
        vector (cause=5) iff resethaltreq is armed. resethaltreq itself lives in
        the DM and survives this reset."""
        self._in_reset = False
        # The hart reset (ndmreset) resets dcsr like any other hart CSR, so the
        # ebreak{m,s,u} / step bits a debugger set are lost (arv_csr_debug.v,
        # hresetn_i). Debuggers must re-arm them after every reset.
        self.csr[0x7B0] = _DCSR_RESET
        self.havereset = True
        self.resumeack = False
        self._resume_pending = None
        self.halted = bool(self.resethaltreq)
        if self.halted:
            self._set_dcsr_cause(5)          # reset-halt (dcsr.cause=5)

    def _dm_soft_reset(self):
        """dmactive=0: DM/SBA state held at reset (arv_debug_dm.v sinit)."""
        self.ndmreset = 0
        if self._in_reset:
            self._release_reset()            # ndmreset_q cleared -> hart released
        self.resethaltreq = False
        self.resumeack = False
        self._resume_pending = None
        self.cmderr = 0
        self._autoexec = 0
        self.sb_readonaddr = self.sb_readondata = self.sb_autoincr = 0
        self.sb_access = 2
        self.sbaddress0 = self.sbdata0 = 0
        self.sberror = 0
        self.sbbusyerror = 0

    def _write_dmcontrol(self, data):
        was_active = self.dmactive
        self.dmactive = data & 1
        if not self.dmactive:
            self._dm_soft_reset()
            return
        if not was_active:
            # Fields written in the access that raises dmactive are flushed by
            # the still-asserted sinit: the debugger must set dmactive alone first.
            return
        prev_reset = self._in_reset
        self.ndmreset = (data >> 1) & 1
        if data & (1 << 2):   # clrresethaltreq wins if both written
            self.resethaltreq = False
        elif data & (1 << 3):  # setresethaltreq
            self.resethaltreq = True
        # ndmreset level -> hold then release the (non-DM) system
        if self.ndmreset:
            self._in_reset = True
            self._resume_pending = None
        elif prev_reset:
            self._release_reset()
        haltreq = (data >> 31) & 1
        resumereq = (data >> 30) & 1
        if haltreq and not self._in_reset:
            if self._resume_pending is not None:
                self._do_resume()            # the latched resume lands, then halts
            self.halted = True
            self._set_dcsr_cause(3)          # haltreq
        elif resumereq and not haltreq:
            # A resumereq write clears resumeack whether or not the hart is
            # halted; the resume itself only happens from a halted hart.
            self.resumeack = False
            self._resume_pending = None
            if self.halted and not self._in_reset:
                if self.resume_latency > 0:
                    self._resume_pending = self.resume_latency
                else:
                    self._do_resume()
        if data & (1 << 28):  # ackhavereset
            self.havereset = False

    def _exec_command(self, data):
        if self.cmderr:
            return  # no new command while cmderr != 0
        cmdtype = (data >> 24) & 0xFF
        aarsize = (data >> 20) & 0x7
        postincr = (data >> 19) & 1
        postexec = (data >> 18) & 1
        transfer = (data >> 17) & 1
        write = (data >> 16) & 1
        regno = data & 0xFFFF
        if not self.halted:
            self.cmderr = 4  # halt/resume
            return
        if cmdtype != 0 or aarsize != 2 or postexec:   # aarpostincrement IS supported
            self.cmderr = 2  # not supported
            return
        if not transfer:
            return  # legal no-op
        if 0x1000 <= regno <= 0x101F:
            idx = regno - 0x1000
            if self._rv32e and idx >= 16:             # RV32E: x16..x31 absent
                self.cmderr = 3
            elif write:
                if idx != 0:
                    self.gpr[idx] = self.data0 & MASK32
            else:
                self.data0 = 0 if idx == 0 else (self.gpr[idx] & MASK32)
        elif regno in (0xC01, 0xC81):  # time/timeh: unsupported via abstract
            self.cmderr = 2
        elif 0x7A0 <= regno <= 0x7A5 and not self._trigger_csrs:
            self.cmderr = 3                             # illegal instruction
        elif regno == 0x7A0:  # tselect (WARL: clamp to the available triggers)
            if write:
                self._tselect = min(self.data0, self.trigger_count - 1) if self.trigger_count else 0
            else:
                self.data0 = self._tselect
        elif regno in (0x7A1, 0x7A2):  # tdata1 / tdata2: per-trigger (by tselect)
            store = self._tdata1 if regno == 0x7A1 else self._tdata2
            if self._tselect < self.trigger_count:
                if write:
                    store[self._tselect] = self.data0 & MASK32
                else:
                    self.data0 = store[self._tselect] & MASK32
                    if regno == 0x7A1 and self._tdata1_type_warl:
                        self.data0 = (self.data0 & 0x0FFFFFFF) | (6 << 28)  # type reads 6
            elif not write:
                self.data0 = 0
        elif regno == 0x7A4:  # tinfo (RO): advertise mcontrol6 for a live trigger
            if not self._tinfo:
                self.cmderr = 2                         # core without tinfo
            elif not write:
                self.data0 = 0x40 if self._tselect < self.trigger_count else 0
        elif regno == 0x301 and self._misa is None:     # misa not implemented
            self.cmderr = 2
        elif regno == 0x301 and not write:  # misa reports the configured ISA (WARL)
            self.data0 = self._misa
        elif regno <= 0x0FFF or regno in (0x7B0, 0x7B1):
            if write:
                self.csr[regno] = self.data0 & MASK32
            else:
                self.data0 = self.csr.get(regno, 0) & MASK32
        else:
            self.cmderr = 2
        # aarpostincrement: after a SUCCESSFUL transfer, advance the stored
        # command's regno so the next autoexec replay targets regno+1.
        if postincr and self.cmderr == 0:
            self._last_cmd = (self._last_cmd & ~0xFFFF) | ((regno + 1) & 0xFFFF)

    def _write_sbcs(self, data):
        self.sb_readonaddr = (data >> 20) & 1
        self.sb_access = (data >> 17) & 0x7
        self.sb_autoincr = (data >> 16) & 1
        self.sb_readondata = (data >> 15) & 1
        if (data >> 12) & 0x7:   # W1C sberror
            self.sberror = 0
        if data & (1 << 22):     # W1C sbbusyerror
            self.sbbusyerror = 0

    # SBA arbitrates for the core's data port, so every access below is serviced
    # with the hart halted OR running (arv_debug_sba.v: run state is not part of
    # can_start). A trigger while busy sets sbbusyerror and is dropped; no new
    # access starts while sberror or sbbusyerror is set.
    def _write_sbaddress0(self, data):
        if self._sb_busy():
            self.sbbusyerror = 1             # dropped: address not updated
            return
        self.sbaddress0 = data & MASK32
        if self.sb_readonaddr and self._sb_no_err():
            self._sb_start(write=False)

    def _write_sbdata0(self, data):
        if self._sb_busy():
            self.sbbusyerror = 1             # dropped: no bus write
            return
        self.sbdata0 = data & MASK32
        if self._sb_no_err():
            self._sb_start(write=True, data=data)

    # -- DMI-over-serial frame frontend ---------------------------------------
    def transact(self, request: bytes) -> bytes:
        """Decode a 7-byte request frame, return the 5-byte response frame."""
        if len(request) != 7 or request[0] != 0x55:
            # Mirror the interpreter re-syncing: a malformed frame -> failed.
            return bytes([ST_FAILED, 0, 0, 0, 0])
        addr = request[1] & 0x7F
        data = (request[2] << 24) | (request[3] << 16) | (request[4] << 8) | request[5]
        op = request[6] & 0x3

        status, rdata = ST_OK, 0
        if op == OP_READ:
            rdata = self.read_reg(addr)
        elif op == OP_WRITE:
            self.write_reg(addr, data)
        elif op == OP_HARDRESET:
            pass  # link-level reset; no DM state change modelled
        # op == NOP -> nothing

        return bytes(
            [
                status & 0x3,
                (rdata >> 24) & 0xFF,
                (rdata >> 16) & 0xFF,
                (rdata >> 8) & 0xFF,
                rdata & 0xFF,
            ]
        )
