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

It is intentionally faithful where the host code depends on semantics (halt/run
state, abstract cmderr gating on "hart not halted", SBA autoincrement + readondata
chaining, W1C error clears) and intentionally simplified elsewhere (sbbusy is
always 0 -- accesses are instantaneous; single hart).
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


class MockDm:
    """In-memory Debug Module model with a DMI-over-serial byte frontend."""

    def __init__(self, mem=None, rx_fifo_depth=0, trigger_count=0, misa=0):
        # Sdtrig trigger model (for the core-info probe): tselect is WARL-clamped
        # to [0, trigger_count-1] and tinfo advertises mcontrol6 for live triggers.
        # tdata1/tdata2 are stored PER trigger (indexed by tselect) so a debugger
        # can tell triggers apart -- e.g. read a per-trigger hit0 (tdata1[22]).
        self.trigger_count = trigger_count
        self._tselect = 0
        self._tdata1 = [0] * max(1, trigger_count)
        self._tdata2 = [0] * max(1, trigger_count)
        self._misa = misa & 0xFFFFFFFF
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
        self.csr = {0x7B0: 0, 0x7B1: 0}  # dcsr, dpc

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

    # -- DMI register read -----------------------------------------------------
    def read_reg(self, addr):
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
        val |= 32 << 5                      # sbasize = 32
        val |= 0x7                          # sbaccess8/16/32 supported
        return val

    def _read_sbdata0(self):
        result = self.sbdata0 & MASK32
        if self.sb_readondata and self.sberror == 0:
            if not self.halted:
                self.sberror = 7  # SBA only serviced while halted (§6)
            else:
                # return current value, then fetch the next word
                self.sbdata0 = self._mem_read(self.sbaddress0)
                if self.sb_autoincr:
                    self.sbaddress0 = (self.sbaddress0 + self._sb_size()) & MASK32
        return result

    # -- DMI register write ----------------------------------------------------
    def write_reg(self, addr, data):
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

    def _write_dmcontrol(self, data):
        prev_reset = self._in_reset
        self.dmactive = data & 1
        self.ndmreset = (data >> 1) & 1
        if data & (1 << 3):   # setresethaltreq
            self.resethaltreq = True
        if data & (1 << 2):   # clrresethaltreq wins
            self.resethaltreq = False
        # ndmreset edge -> hold then release the (non-DM) system
        if self.ndmreset:
            self._in_reset = True
        elif prev_reset and not self.ndmreset:
            self._in_reset = False
            self.havereset = True
            self.halted = bool(self.resethaltreq)
            if self.halted:
                self._set_dcsr_cause(5)      # reset-halt (dcsr.cause=5)
        haltreq = (data >> 31) & 1
        resumereq = (data >> 30) & 1
        if haltreq and self.dmactive and not self._in_reset:
            self.halted = True
            self.resumeack = False           # a new halt clears the prior resume ack
            self._set_dcsr_cause(3)          # haltreq
        elif resumereq and not haltreq and not self._in_reset:
            self.resumeack = True            # hart acknowledges the resume
            # dcsr.step set -> execute one instruction and re-halt (dcsr.cause=4).
            # The mock has no execution engine, so a stepped resume simply stays
            # halted, which is what a debugger's step() polls for.
            if self.csr.get(0x7B0, 0) & (1 << 2):
                self.halted = True
                self._set_dcsr_cause(4)      # single-step
            else:
                self.halted = False
        if data & (1 << 28):  # ackhavereset
            self.havereset = False
        if not self.dmactive:  # soft reset holds DM state
            self.cmderr = 0
            self.sberror = 0
            self.sbbusyerror = 0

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
            if self._misa & (1 << 4) and idx >= 16:   # RV32E: x16..x31 absent
                self.cmderr = 3
            elif write:
                if idx != 0:
                    self.gpr[idx] = self.data0 & MASK32
            else:
                self.data0 = 0 if idx == 0 else (self.gpr[idx] & MASK32)
        elif regno in (0xC01, 0xC81):  # time/timeh: unsupported via abstract
            self.cmderr = 2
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
            elif not write:
                self.data0 = 0
        elif regno == 0x7A4:  # tinfo (RO): advertise mcontrol6 for a live trigger
            self.data0 = 0x40 if self._tselect < self.trigger_count else 0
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

    def _write_sbaddress0(self, data):
        self.sbaddress0 = data & MASK32  # sbaddress0 is R/W regardless of halt
        if self.sb_readonaddr and self.sberror == 0:
            if not self.halted:
                self.sberror = 7  # SBA only serviced while halted (§6)
                return
            self.sbdata0 = self._mem_read(self.sbaddress0)
            if self.sb_autoincr:
                self.sbaddress0 = (self.sbaddress0 + self._sb_size()) & MASK32

    def _write_sbdata0(self, data):
        if self.sberror:
            return
        if not self.halted:
            self.sberror = 7  # SBA only serviced while halted (§6)
            return
        self._mem_write(self.sbaddress0, data)
        if self.sb_autoincr:
            self.sbaddress0 = (self.sbaddress0 + self._sb_size()) & MASK32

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
