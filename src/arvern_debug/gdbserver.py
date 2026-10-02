# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.gdbserver
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""GDB Remote Serial Protocol (RSP) server for the aRVern core.

Bridges a GDB client (``target remote :3333``) -- and thus any GDB-based IDE
(VS Code/CLion/Eclipse) -- to the aRVern debug link over UART, I2C or JTAG,
reusing the :class:`~arvern_debug.target.Target` / DM stack.

The protocol core (:class:`GdbStub`) is Qt-free and headless. ``arvern-gdbserver``
with no arguments (or ``--gui``) wraps it in a small control GUI; ``--cli``, any
other argument, or a host without PySide6 runs it headless.

v1 scope (all-stop, single hart): read/write registers + memory, continue/step,
HW execute breakpoints (Z1) and data watchpoints (Z2/3/4), Ctrl-C interrupt,
target description. Software breakpoints are left to GDB (it patches memory via
``M`` packets); ``vCont`` is intentionally not advertised (GDB falls back to
``c``/``s``, which is all a single-threaded all-stop target needs).
"""

from __future__ import annotations

import argparse
import logging
import select
import socket
import sys
import threading
import time

from . import __version__, session
from .csr import CSRS
from .dm import REGNO_DCSR, REGNO_DPC, STEP_STOPPED_ON_WFI, WFI_ENCODING
from .errors import ArvernDebugError, DmError, SbaError
from .ports import resolve_link
from .rtt import RttSession
from .target import ADAPTERS, Target

# dcsr.stopcount (bit 10): freeze mcycle/minstret while in Debug Mode so halt/step
# time doesn't skew the counters during a debug session.
DCSR_STOPCOUNT = 1 << 10

DEFAULT_PORT = 3333
# SEGGER's own RTT port. Two conventions exist: 19021 is what J-Link uses
# (JLinkGDBServer's -rtttelnetport, and where JLinkRTTClient connects with no
# arguments), while 9090 is the port OpenOCD's manual happens to use in its
# `rtt server start` example. 19021 wins here: it is RTT-specific rather than a
# generic port fought over by Prometheus/Cockpit, and it means SEGGER's own
# JLinkRTTClient talks to this server directly, unconfigured.
# Only a default for the field/flag -- RTT is off unless asked for.
DEFAULT_RTT_PORT = 19021

# GDB RISC-V register order (single source for target.xml AND g/G): x0..x31, pc.
_ABI = (
    "zero", "ra", "sp", "gp", "tp", "t0", "t1", "t2",
    "fp", "s1", "a0", "a1", "a2", "a3", "a4", "a5",
    "a6", "a7", "s2", "s3", "s4", "s5", "s6", "s7",
    "s8", "s9", "s10", "s11", "t3", "t4", "t5", "t6",
)
_GDB_REGS = [f"x{i}" for i in range(32)] + ["pc"]   # index == GDB regnum

# CSRs exposed to GDB as a separate feature, regnums starting right after pc (32).
# Reusing the GUI's CSR catalogue keeps a single source of truth. GDB fetches
# these individually via `p`/`P` (they are NOT part of the `g` block), so a stop
# never pays for reading every CSR -- only the ones the user/IDE looks at.
_CSR_REGNO_BASE = len(_GDB_REGS)                    # 33
_CSR_REGS = [(_CSR_REGNO_BASE + i, addr, name)
             for i, (addr, name) in enumerate(CSRS)]
_CSR_BY_REGNO = {regno: addr for regno, addr, _name in _CSR_REGS}
# One virtual register after the CSRs: the current privilege (M/S/U) from dcsr.prv.
_PRIV_REGNO = _CSR_REGNO_BASE + len(_CSR_REGS)


def _gdb_crc32(data: bytes, crc: int = 0xFFFFFFFF) -> int:
    """GDB's ``qCRC`` CRC-32 (poly 0x04c11db7, MSB-first, init 0xffffffff, no
    reflection, no final xor) -- must match byte-for-byte or ``compare-sections``
    reports a false mismatch."""
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 \
                else (crc << 1) & 0xFFFFFFFF
    return crc & 0xFFFFFFFF


def _target_xml() -> str:
    cpu = "".join(
        f'    <reg name="{_ABI[i]}" bitsize="32" regnum="{i}"/>\n'
        for i in range(32)
    )
    cpu += '    <reg name="pc" bitsize="32" type="code_ptr" regnum="32"/>\n'
    csr = "".join(
        f'    <reg name="{name}" bitsize="32" regnum="{regno}" group="csr"/>\n'
        for regno, _addr, name in _CSR_REGS
    )
    return (
        '<?xml version="1.0"?>\n'
        '<!DOCTYPE target SYSTEM "gdb-target.dtd">\n'
        '<target version="1.0">\n'
        '  <architecture>riscv:rv32</architecture>\n'
        '  <feature name="org.gnu.gdb.riscv.cpu">\n'
        f"{cpu}"
        '  </feature>\n'
        '  <feature name="org.gnu.gdb.riscv.csr">\n'
        f"{csr}"
        '  </feature>\n'
        '  <feature name="org.gnu.gdb.riscv.virtual">\n'
        f'    <reg name="priv" bitsize="32" regnum="{_PRIV_REGNO}"/>\n'
        '  </feature>\n'
        '</target>\n'
    )


def _u32le_hex(value: int) -> str:
    """32-bit value as byte-swapped little-endian hex (GDB register wire form)."""
    return (value & 0xFFFFFFFF).to_bytes(4, "little").hex()


def _binary_unescape(payload: str) -> bytes:
    """Decode an RSP binary payload (X/vFlashWrite): 0x7d ('}') escapes the next
    byte as (byte XOR 0x20). Chars arrive as a latin-1 string (byte-per-char)."""
    out = bytearray()
    esc = False
    for ch in payload:
        b = ord(ch) & 0xFF
        if esc:
            out.append(b ^ 0x20)
            esc = False
        elif b == 0x7D:
            esc = True
        else:
            out.append(b)
    return bytes(out)


class GdbStub:
    """Stateless-ish RSP command handler over a :class:`Target` (all-stop, 1 hart).

    ``dispatch(packet)`` maps one RSP packet to its response payload (or ``None``
    when the packet has no reply). The transport/framing lives in
    :class:`RspConnection`; keeping the two apart makes the handlers unit-testable
    by feeding packet strings against the in-process mock.
    """

    def __init__(self, target: Target, log=lambda _m: None):
        self._t = target
        self._log = log
        self._error_messages = False  # set when the client advertises error-message+
        self._hw_bp: dict = {}    # addr -> trigger idx (Z1 execute breakpoints)
        self._wp: dict = {}       # addr -> trigger idx (Z2/3/4 data watchpoints)
        self._wp_access: dict = {}  # addr -> 'w'|'r'|'rw' (for the T05 watch field)
        # Attach: halt FIRST (abstract CSR access needs a halted hart), then make
        # an injected ebreak (GDB's SW breakpoints) enter Debug Mode rather than
        # trap into the firmware, and probe the trigger count.
        target.halt()
        self._trigs = target.dm.trigger_count()
        self._arm_debug()

    def _arm_debug(self) -> None:
        """(Re)establish the debug config that a hart reset clears. Must run with
        the hart halted. Called on attach AND after every ``monitor reset``: an
        ``ndmreset`` resets the hart's CSRs, clearing ``dcsr.ebreakm`` -- so
        without re-arming, GDB's software breakpoints (an ``ebreak``) would trap
        into the firmware instead of entering Debug Mode, and the hart would keep
        running (the breakpoint 'works' on the board but GDB never sees a stop)."""
        self._t.dm.enable_ebreak_debug()   # ebreak{m,s,u} -> ebreak enters Debug Mode
        self._t.dm.ack_havereset()         # clear sticky havereset for a clean dmstatus
        # Freeze mcycle/minstret while halted so halt/step time doesn't skew them.
        dcsr = self._t.read_csr(REGNO_DCSR)
        self._t.write_csr(REGNO_DCSR, dcsr | DCSR_STOPCOUNT)

    # -- helpers --------------------------------------------------------------
    def _used_triggers(self) -> set:
        return set(self._hw_bp.values()) | set(self._wp.values())

    def _err(self, text: str, code: int = 1) -> str:
        """Error reply. Uses the textual ``E.<msg>`` form when the client
        advertised ``error-message+`` (so the message shows in the GDB/IDE
        console); otherwise the bare ``E NN`` numeric form."""
        if self._error_messages:
            return "E." + text.replace("\n", " ")
        return f"E{code & 0xFF:02x}"

    def _valid_regno(self, n: int) -> bool:
        return n < len(_GDB_REGS) or n in _CSR_BY_REGNO or n == _PRIV_REGNO

    def _stop_reply(self) -> str:
        """SIGTRAP stop reply, enriched to ``T05`` with the stop reason when we can
        name it: an ebreak becomes ``swbreak``; a fired trigger becomes
        ``hwbreak`` / ``watch`` / ``rwatch`` / ``awatch`` (with the data address),
        so GDB/CLion attribute the stop to the exact breakpoint or watchpoint
        instead of showing a bare 'paused'. Falls back to ``S05`` when the cause
        isn't a breakpoint/trigger or can't be read."""
        try:
            cause = session.halted_cause(self._t)     # dcsr.cause[8:6]
        except DmError:
            return "S05"
        if cause == 1:                                # ebreak -> GDB SW breakpoint
            return "T05swbreak:;"
        if cause == 2:                                # trigger fired -> name it
            field = self._fired_trigger_field()
            if field:
                return "T05" + field
        return "S05"

    def _interrupt_reply(self) -> str:
        """Stop reply for a user interrupt (Ctrl-C / Pause): SIGINT (2), not
        SIGTRAP. Reporting SIGTRAP here makes GDB read a pause during a range-step
        as an in-range single-step trap and RE-ISSUE the range-step (resuming the
        core) -- so pausing a WFI-resumed core 'bounces' (halts ~1 s, auto-resumes).
        A real signal (SIGINT) ends the step/continue and stops for the user."""
        return "S02"

    def _fired_trigger_field(self) -> str:
        """Probe hit0 on each armed trigger to identify the one that fired and
        return its T05 field ('hwbreak:;' or 'watch:ADDR;' / 'rwatch:' / 'awatch:').
        Returns '' if none is identifiable (e.g. hit bits unavailable)."""
        for _addr, idx in self._hw_bp.items():
            if self._t.dm.check_and_clear_trigger_hit0(idx):
                return "hwbreak:;"
        for addr, idx in self._wp.items():
            if self._t.dm.check_and_clear_trigger_hit0(idx):
                key = {"w": "watch", "r": "rwatch", "rw": "awatch"}[
                    self._wp_access.get(addr, "w")]
                return f"{key}:{addr:x};"
        return ""

    def _step_off(self) -> None:
        """Advance past a trigger the hart is currently sitting on so a resume/step
        makes progress (execute breakpoint at pc, or a data-watchpoint access)."""
        pc = self._t.pc()
        if pc in self._hw_bp:
            session.step_off_exec_trigger(self._t, self._hw_bp[pc], pc)
        elif self._wp and session.halted_cause(self._t) == 2:
            session.step_off_watchpoints(self._t, list(self._wp.values()))

    # -- packet dispatch ------------------------------------------------------
    def dispatch(self, pkt: str, interruptible=None, disconnected=None):
        """Handle one packet; return the response payload string (``""`` = empty/
        unsupported), or ``None`` for packets that manage their own reply."""
        if not pkt:
            return ""
        c = pkt[0]

        if pkt == "?":
            return self._stop_reply()
        if c == "g":
            return "".join(_u32le_hex(v) for v in self._read_regs())
        if c == "G":
            return self._write_regs(pkt[1:])
        if c == "p":
            n = int(pkt[1:], 16)
            if self._valid_regno(n):
                return _u32le_hex(self._read_reg(n))
            return "E01"
        if c == "P":
            reg, _, val = pkt[1:].partition("=")
            n = int(reg, 16)
            if self._valid_regno(n):
                self._write_reg(n, int.from_bytes(bytes.fromhex(val), "little"))
                return "OK"
            return "E01"
        if c == "m":
            addr, length = (int(x, 16) for x in pkt[1:].split(","))
            # A faulting/unmapped address must return "E NN", NOT drop the session:
            # GDB probes memory speculatively (frame unwinding, x/, stack scans) and
            # expects a graceful error. The SBA error is W1C-cleared before it's
            # raised, so the link stays healthy for the next op.
            try:
                return self._t.read_mem(addr, length).hex()
            except SbaError as exc:
                return self._err(str(exc), 0x14)
        if c == "M":
            loc, data = pkt[1:].split(":")
            addr, _length = (int(x, 16) for x in loc.split(","))
            try:
                self._t.write_mem(addr, bytes.fromhex(data))
            except SbaError as exc:
                return self._err(str(exc), 0x14)
            return "OK"
        if c == "X":
            # Binary memory write -- half the bytes of hex 'M', so GDB `load` is
            # ~2x faster over UART. 'X addr,0:' (empty) is GDB's capability probe;
            # answering OK makes GDB use X instead of falling back to M.
            loc, _, data = pkt[1:].partition(":")
            addr, length = (int(x, 16) for x in loc.split(","))
            if length == 0:
                return "OK"
            try:
                self._t.write_mem(addr, _binary_unescape(data))
            except SbaError as exc:
                return self._err(str(exc), 0x14)
            return "OK"
        if c == "c":
            return self._continue(interruptible, disconnected)
        if c == "C":                     # continue with signal -> ignore the signal
            return self._continue(interruptible, disconnected)
        if c == "s":
            return self._step_and_reply()
        if c == "S":                     # step with signal -> ignore the signal
            return self._step_and_reply()
        if pkt == "vCont?":
            return "vCont;c;C;s;S;r;t"
        if pkt.startswith("vCont;"):
            return self._vcont(pkt, interruptible, disconnected)
        if c in "Zz":
            return self._breakpoint(pkt)
        if pkt.startswith("qRcmd,"):
            return self._monitor(pkt[len("qRcmd,"):])
        if pkt.startswith("qCRC:"):
            return self._qcrc(pkt[len("qCRC:"):])
        if pkt.startswith("qSupported"):
            self._error_messages = "error-message+" in pkt
            return ("PacketSize=4000;qXfer:features:read+;hwbreak+;swbreak+"
                    ";vContSupported+")
        if pkt.startswith("qXfer:features:read:target.xml:"):
            return self._qxfer(_target_xml(), pkt.rsplit(":", 1)[1])
        if pkt.startswith("qAttached"):
            return "1"
        if pkt == "qC":
            return "QC1"
        if pkt == "qfThreadInfo":
            return "m1"
        if pkt == "qsThreadInfo":
            return "l"
        if pkt.startswith("qThreadExtraInfo,"):
            status = "halted" if self._t.is_halted() else "running"
            return status.encode().hex()
        if pkt.startswith("qOffsets"):
            return "Text=0;Data=0;Bss=0"
        if pkt.startswith("qSymbol"):
            return "OK"
        if c == "H":
            return "OK"
        if pkt == "vMustReplyEmpty":
            return ""
        if c in "Dk":                    # detach / kill
            return "OK"
        return ""                        # unknown -> unsupported

    # -- registers ------------------------------------------------------------
    def _read_regs(self):
        regs = self._t.registers()
        return [regs[k] for k in _GDB_REGS]

    def _write_regs(self, hexstr: str) -> str:
        for i, k in enumerate(_GDB_REGS):
            word = hexstr[i * 8:(i + 1) * 8]
            if len(word) == 8:
                self._write_reg(i, int.from_bytes(bytes.fromhex(word), "little"))
        return "OK"

    def _read_reg(self, n: int) -> int:
        if n == _PRIV_REGNO:
            return self._t.read_csr(REGNO_DCSR) & 0x3    # dcsr.prv (M/S/U)
        if n in _CSR_BY_REGNO:
            return self._t.read_csr(_CSR_BY_REGNO[n])
        return self._t.pc() if _GDB_REGS[n] == "pc" else self._t.read_reg(n)

    def _write_reg(self, n: int, value: int) -> None:
        if n == _PRIV_REGNO:
            dcsr = self._t.read_csr(REGNO_DCSR)
            self._t.write_csr(REGNO_DCSR, (dcsr & ~0x3) | (value & 0x3))
        elif n in _CSR_BY_REGNO:
            self._t.write_csr(_CSR_BY_REGNO[n], value)
        elif _GDB_REGS[n] == "pc":
            self._t.write_csr(REGNO_DPC, value)
        else:
            self._t.write_reg(n, value)

    # -- run control ----------------------------------------------------------
    def _ensure_halted(self) -> None:
        """Guarantee the hart is halted before an abstract-access op. All-stop:
        the hart must be halted between run-control ops. If something left it
        running (an external reset, a stray resume), halt it so the following
        abstract reads (pc/registers) can't hit cmderr=4 'hart not halted'.
        ``is_halted()`` is a dmstatus read, safe on a running hart."""
        if not self._t.is_halted():
            self._t.halt()

    def _continue(self, interruptible, disconnected=None):
        # Locked as one unit: _step_off is a multi-operation sequence and must
        # not be interleaved with an RTT drain.
        with self._t.lock:
            self._ensure_halted()        # step-off below reads pc (abstract access)
            self._step_off()             # advance past the trigger we're sitting on
            self._t.resume()
        while True:
            # Lock ONLY around each poll, never across the sleep -- that gap is
            # what lets the RTT terminal read the hart while it runs.
            with self._t.lock:
                if self._t.is_halted():
                    return self._stop_reply()
            if interruptible is not None and interruptible():
                with self._t.lock:
                    self._t.halt()
                    return self._interrupt_reply()   # SIGINT: a user pause, not a trap
            if disconnected is not None and disconnected():
                # GDB vanished while the hart was running. Without this the loop
                # never ends: the hart has no reason to halt and a closed socket
                # reads the same as "no Ctrl-C". serve_connection would never
                # return, and since the listener serves ONE client at a time,
                # every later session would hang -- which is what "CLion cannot
                # start a new debug session" looks like from the outside.
                # The hart is left running; the next attach halts it.
                self._log("GDB disconnected while running")
                return None
            time.sleep(0.01)

    def _step_and_reply(self) -> str:
        """A step and its stop reply, atomically -- both are multi-op sequences
        and these packets are dispatched outside the caller's lock."""
        with self._t.lock:
            self._single_step()
            return self._stop_reply()

    def _single_step(self) -> None:
        self._ensure_halted()            # pc() below is an abstract read
        pc = self._t.pc()
        if pc in self._hw_bp:
            session.step_off_exec_trigger(self._t, self._hw_bp[pc], pc)
        elif self._wp and session.halted_cause(self._t) == 2:
            session.step_off_watchpoints(self._t, list(self._wp.values()))
        else:
            self._t.step()

    def _vcont(self, pkt: str, interruptible, disconnected=None):
        """Handle a ``vCont`` action. All-stop, single hart: apply the first
        action (GDB lists thread-specific actions first, the default last; for
        one hart the first applies to it)."""
        action = pkt.split(";")[1].split(":")[0]      # strip any :thread-id
        a = action[0]
        if a in ("c", "C"):
            return self._continue(interruptible, disconnected)
        if a in ("s", "S"):
            return self._step_and_reply()
        if a == "r":                                  # range step: r<start>,<end>
            start, end = (int(x, 16) for x in action[1:].split(","))
            return self._range_step(start, end, interruptible)
        return self._stop_reply()                     # 't' (stop) / anything else

    def _range_step(self, start: int, end: int, interruptible) -> str:
        """Single-step while ``start <= pc < end``, locally -- so a source-level
        next/step over a multi-instruction line doesn't cost a GDB round trip per
        instruction. Stops early on any non-step halt (breakpoint / trigger /
        ebreak) or a Ctrl-C.

        The first step honours step-off (we may be sitting on a trigger); the
        rest run through the DM's armed fast loop, which sets ``dcsr.step`` once
        for the whole run instead of per instruction -- the big win over a
        high-latency serial link.

        Sitting on a WFI is special: stepping it is a NOP that lands back in the
        same wait-loop, which lives entirely inside the range -- with interrupts
        masked during a step it can never exit, so plain range-stepping spins
        forever. Instead we *resume*: the pending IRQ vectors out of the range to
        its handler (typically a breakpoint), completing the step where the user
        expects rather than hanging.

        The whole body is also guarded so a step that times out re-halting still
        sends a stop reply (never a silent hang).

        Locked as a unit: unlike `continue` this is bounded work, and the DM's
        armed fast-step loop must not be interleaved with an RTT drain."""
        with self._t.lock:
            return self._range_step_locked(start, end, interruptible)

    def _range_step_locked(self, start: int, end: int, interruptible) -> str:
        try:
            if self._is_wfi(self._t.pc()):           # already on a WFI -> run, don't spin
                return self._continue(interruptible, disconnected)
            self._single_step()                      # first insn: honour step-off
            if session.halted_cause(self._t) != 4 or not (start <= self._t.pc() < end):
                return self._stop_reply()
            if interruptible is not None and interruptible():
                return self._interrupt_reply()
            cause = self._t.dm.step_range(lambda pc: start <= pc < end,
                                          interrupted=interruptible, is_wfi=self._is_wfi)
            if cause == STEP_STOPPED_ON_WFI:         # reached a WFI mid-range -> run to next trap
                return self._continue(interruptible, disconnected)
        except DmError as exc:
            self._log(f"range-step recovered from step timeout: {exc}")
            try:
                self._t.dm.halt()                    # best-effort regain control
            except DmError:
                pass                                 # _stop_reply may still raise -> serve_connection replies E
        return self._stop_reply()

    def _is_wfi(self, pc: int) -> bool:
        """True if the instruction at ``pc`` is ``wfi``. Read via the data bus
        (alignment-safe); a bus fault just means 'not a wfi' -- never fatal."""
        try:
            return int.from_bytes(self._t.read_mem(pc, 4), "little") == WFI_ENCODING
        except (DmError, SbaError):
            return False

    def _qcrc(self, spec: str) -> str:
        """``qCRC:addr,length`` -> ``C<crc32>`` for GDB's ``compare-sections``
        (verify a load without transferring memory back)."""
        addr, length = (int(x, 16) for x in spec.split(","))
        try:
            data = self._t.read_mem(addr, length)
        except SbaError as exc:
            return self._err(str(exc), 0x14)
        return "C%08x" % _gdb_crc32(data)

    # -- breakpoints / watchpoints -------------------------------------------
    def _breakpoint(self, pkt: str) -> str:
        set_it = pkt[0] == "Z"
        kind, rest = pkt[1], pkt[2:]
        fields = rest.split(",")         # ["", addr, kind/length]
        addr = int(fields[1], 16)
        length = int(fields[2], 16) if len(fields) > 2 and fields[2] else 1
        if kind == "0":                  # SW breakpoint -> let GDB patch memory
            return ""
        if kind == "1":                  # HW execute breakpoint
            return self._toggle_hw_bp(addr, set_it)
        if kind in "234":                # 2=write, 3=read, 4=access watchpoint
            access = {"2": "w", "3": "r", "4": "rw"}[kind]
            # GDB's length field is the watched span in bytes; map a multi-byte
            # span onto a NAPOT range trigger so the whole variable is covered
            # (a single-byte trigger would miss accesses past the first byte).
            return self._toggle_wp(addr, access, set_it, size=length)
        return ""

    def _toggle_hw_bp(self, addr: int, set_it: bool) -> str:
        if set_it:
            if addr in self._hw_bp:
                return "OK"
            idx = session.free_trigger(self._trigs, self._used_triggers())
            if idx is None:
                return self._err(f"no free hardware trigger (all {self._trigs} in "
                                 "use)", 1)
            self._t.dm.set_exec_trigger(idx, addr)
            self._hw_bp[addr] = idx
        elif addr in self._hw_bp:
            self._t.dm.clear_trigger(self._hw_bp.pop(addr))
        return "OK"

    def _toggle_wp(self, addr: int, access: str, set_it: bool, size: int = 1) -> str:
        if set_it:
            if addr in self._wp:
                return "OK"
            idx = session.free_trigger(self._trigs, self._used_triggers())
            if idx is None:
                return self._err(f"no free hardware trigger (all {self._trigs} in "
                                 "use)", 1)
            self._t.dm.set_access_watchpoint(idx, addr, size=size, access=access)
            self._wp[addr] = idx
            self._wp_access[addr] = access
        elif addr in self._wp:
            self._t.dm.clear_trigger(self._wp.pop(addr))
            self._wp_access.pop(addr, None)
        return "OK"

    # -- monitor (qRcmd) ------------------------------------------------------
    def _monitor(self, hexcmd: str) -> str:
        """Handle ``monitor <cmd>`` (GDB ``qRcmd``, the command hex-encoded).

        Supports the reset/halt controls the DM exposes -- notably a way out of
        the ndmreset-held / WFI-hung states. Unknown commands return '' so GDB
        prints its own 'not supported'.
        """
        try:
            cmd = bytes.fromhex(hexcmd).decode("latin-1").strip().lower()
        except ValueError:
            return "E01"
        if cmd.startswith("reset"):
            # ALL reset variants leave the hart halted at the reset vector. This
            # is an all-stop debugger: a running hart desyncs GDB (it assumes the
            # hart is halted, so its next abstract read hits cmderr=4). To run
            # after reset, continue. "reset run" is intentionally treated the same.
            self._t.reset_halt()
            self._arm_debug()            # reset cleared dcsr -> re-arm ebreak/stopcount
            self._log("monitor: reset (halted at reset vector)")
        elif cmd == "halt":
            self._t.halt()
            self._log("monitor: halt")
        else:
            return ""                    # unknown -> GDB reports unsupported
        return "OK"

    @staticmethod
    def _qxfer(doc: str, spec: str) -> str:
        off, length = (int(x, 16) for x in spec.split(","))
        chunk = doc.encode()[off:off + length]
        prefix = "l" if off + length >= len(doc.encode()) else "m"
        return prefix + chunk.decode("latin-1")


# -- RSP transport / framing --------------------------------------------------
def _checksum(data: bytes) -> int:
    return sum(data) & 0xFF


def _trace_printable(s: str) -> str:
    """Escape non-printable bytes as ``\\xNN`` so binary payloads (the ``X``
    write packet's raw bytes, an interrupt) read cleanly instead of drawing
    control-char squares in the log."""
    return "".join(ch if 0x20 <= ord(ch) < 0x7F else f"\\x{ord(ch) & 0xFF:02x}"
                   for ch in s)


def _trace_line(direction: str, payload: str, limit: int = 200) -> str:
    """Format one RSP packet for the wire trace. ``rx`` = from GDB, ``tx`` = to
    GDB. Long payloads (memory dumps, target.xml) are truncated for readability;
    non-printable bytes are escaped so binary writes don't garble the log."""
    arrow = "<==" if direction == "rx" else "==>"
    truncated = len(payload) > limit
    body = _trace_printable(payload[:limit])
    if truncated:
        body += f"…(+{len(payload) - limit}B)"
    return f"{arrow} {body}"


class RspConnection:
    """Frames RSP packets over a connected socket: ``$<data>#<cs>`` with ``+/-``
    acks and the out-of-band ``0x03`` (Ctrl-C) interrupt. When ``trace`` is set,
    each packet in/out is passed to it as a formatted one-line string."""

    def __init__(self, sock, trace=None):
        self.sock = sock
        self._buf = b""
        self.peer_closed = False      # GDB went away (orderly close or reset)
        self._trace = trace
        self._trace_last = None       # monotonic time of the previous traced line

    def _emit_trace(self, line: str) -> None:
        """Emit a trace line prefixed with the elapsed time since the previous
        one, so it's obvious where time goes: a big ``+Nms`` on a ``==>`` reply is
        server/DMI/UART service time; a big gap before a ``<==`` is GDB think
        time."""
        if not self._trace:
            return
        now = time.monotonic()
        delta = "" if self._trace_last is None \
            else f"+{(now - self._trace_last) * 1000:6.1f}ms "
        self._trace_last = now
        self._trace(f"{delta}{line}")

    def _recv(self) -> bytes:
        if not self._buf:
            self._buf = self.sock.recv(4096)
        b, self._buf = self._buf[:1], self._buf[1:]
        return b

    def recv_packet(self):
        """Return ('packet', payload) | ('interrupt', None) | (None, None) on close."""
        while True:
            b = self._recv()
            if not b:
                return (None, None)
            if b == b"\x03":
                self._emit_trace(_trace_line("rx", "\\x03 (Ctrl-C interrupt)"))
                return ("interrupt", None)
            if b == b"$":
                break
        data = b""
        while True:
            b = self._recv()
            if not b:
                return (None, None)
            if b == b"#":
                break
            data += b
        cs = self._recv() + self._recv()          # 2 hex checksum digits
        got = int(cs, 16) if cs else -1
        self.sock.sendall(b"+" if got == _checksum(data) else b"-")
        payload = data.decode("latin-1")
        self._emit_trace(_trace_line("rx", payload))
        return ("packet", payload)

    def send_packet(self, payload: str) -> None:
        self._emit_trace(_trace_line("tx", payload))
        data = payload.encode("latin-1")
        frame = b"$" + data + b"#" + f"{_checksum(data):02x}".encode()
        self.sock.sendall(frame)

    def peek_interrupt(self) -> bool:
        """Non-blocking check for a pending Ctrl-C (0x03) from GDB.

        Also latches ``peer_closed``. recv() returning b"" means an orderly
        close, which is NOT the same as "nothing to read" -- conflating the two
        let a resumed target spin forever after GDB vanished (see _continue).
        """
        self.sock.setblocking(False)
        try:
            chunk = self.sock.recv(64)
            if chunk == b"":
                self.peer_closed = True
                return False
        except (BlockingIOError, InterruptedError):
            chunk = b""
        except OSError:
            self.peer_closed = True
            return False
        finally:
            try:
                self.sock.setblocking(True)
            except OSError:
                self.peer_closed = True
        if not chunk:
            return False
        self._buf += chunk.replace(b"\x03", b"")   # keep any non-interrupt bytes
        return b"\x03" in chunk


def _is_resume_packet(pkt: str) -> bool:
    """True for packets that BLOCK until the hart stops.

    These must not be serviced holding ``target.lock``: `_continue` waits in a
    poll loop for as long as the program runs, and holding the lock across that
    would shut the RTT poller out for the entire execution -- i.e. exactly when
    reading a running hart is the point. They lock internally instead, per
    discrete DM step.
    """
    return pkt[:1] in ("c", "C", "s", "S") or pkt.startswith("vCont;")


def serve_connection(sock, target: Target, log=print, trace=None) -> None:
    conn = RspConnection(sock, trace=trace)
    stub = GdbStub(target, log=log)
    log("GDB connected")
    while True:
        kind, payload = conn.recv_packet()
        if kind is None:
            break
        # A DM error (halt timeout / hart unavailable / abstract-access fault)
        # must NOT tear down the TCP session: report it to GDB as an error reply
        # and stay connected so the user can retry or reset. Only a lost link
        # (TransportError, not caught here) ends the session.
        try:
            # One GDB packet is the indivisible unit. Servicing it can span many
            # DM operations -- and GdbStub reaches into target.dm directly in a
            # dozen places -- so an RTT poll landing between two of them could
            # corrupt the SBA state machine (sbaddress0, autoincrement) mid
            # sequence. Held here, the RTT thread can only ever run between
            # packets. Uncontended when no RTT server is running, and re-entrant
            # so nested Target calls are fine.
            if kind == "interrupt":
                with target.lock:
                    target.halt()
                    conn.send_packet(stub._interrupt_reply())
                continue
            if _is_resume_packet(payload):
                # Unlocked: these block for the duration of the run and do their
                # own per-step locking.
                resp = stub.dispatch(payload,
                                     interruptible=conn.peek_interrupt,
                                     disconnected=lambda: conn.peer_closed)
            else:
                with target.lock:
                    resp = stub.dispatch(payload,
                                         interruptible=conn.peek_interrupt,
                                         disconnected=lambda: conn.peer_closed)
        except DmError as exc:
            log(f"DM error handling {kind!r}: {exc}")
            conn.send_packet(stub._err(str(exc)))       # surfaces in the GDB console
            continue
        if conn.peer_closed:
            break                       # GDB went away mid-packet; stop serving
        if resp is not None:
            conn.send_packet(resp)
        if payload[:1] in ("D", "k"):
            break
    log("GDB disconnected")


class RttServer:
    """Serves SEGGER RTT channel 0 over TCP, alongside the RSP server.

    Fills the gap OpenOCD leaves for RISC-V: while the GDB server owns the debug
    adapter, nothing else can reach the board, so during an IDE session there is
    otherwise no way to see the firmware's printf. Connect with ``nc localhost
    19021`` (or SEGGER's ``JLinkRTTClient``), as to OpenOCD's ``rtt server``.

    Reads go over SBA, which arbitrates for the data AHB port, so the terminal
    works whether the hart is running or halted at a breakpoint. Every access is
    taken under ``target.lock`` so it can only interleave *between* GDB packets,
    never inside one.
    """

    #: How often to drain the ring while a client is attached.
    #:
    #: The interval sets the sustained throughput before text is lost: channel 0
    #: is NO_BLOCK_SKIP, so if the ring fills between polls the TARGET discards
    #: the overflow and no host-side fix can recover it. The ceiling is simply
    #: buffer / interval -- with the examples' 512-byte up-buffer:
    #:
    #:     50 ms  -> ~10 KB/s      100 ms -> ~5 KB/s      250 ms -> ~2 KB/s
    #:
    #: 100 ms is the default because ~5 KB/s is roughly 50 log lines a second --
    #: far beyond an interrupt-driven demo -- while halving the idle cost. That
    #: cost is not free on a slow link: an idle poll is two word reads, cheap
    #: over 15 MHz JTAG but milliseconds over UART, and each one takes
    #: target.lock and so competes with GDB.
    POLL_S = 0.1
    #: How often to retry attaching. The control block is created at runtime by
    #: SEGGER_RTT_Init(), so before the firmware runs there is nothing to find.
    ATTACH_RETRY_S = 1.0

    def __init__(self, target: Target, host="localhost", port=DEFAULT_RTT_PORT,
                 cb_addr=None, log=print, poll_s=None):
        self.target, self.host, self.port, self.log = target, host, port, log
        self._cb_addr = cb_addr
        if poll_s:
            self.POLL_S = poll_s
        self._srv = None
        self._running = False
        self._clients = []
        self._session = None
        self._thread = None
        self._warned = False        # log an attach failure once, not every retry

    # -- lifecycle ------------------------------------------------------------
    def start(self) -> None:
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((self.host, self.port))
        self._srv.listen(4)
        self._running = True
        self._thread = threading.Thread(target=self._run, name="rtt-server",
                                        daemon=True)
        self._thread.start()
        self.log(f"RTT: channel 0 on {self.host}:{self.port} "
                 f"(nc {self.host} {self.port})")

    def stop(self) -> None:
        self._running = False
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
            self._srv = None
        for c in self._clients:
            try:
                c.close()
            except OSError:
                pass
        self._clients = []
        # Join before the caller closes the transport, or the poller wakes to a
        # dead link and raises inside a thread nobody is watching.
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    # -- the poll loop --------------------------------------------------------
    def _run(self) -> None:
        while self._running:
            try:
                self._accept_pending()
                if not self._clients:
                    # Draining is DESTRUCTIVE: it advances RdOff and the bytes
                    # are gone. Polling with nobody listening would empty the
                    # ring into nothing, so a terminal connecting later would
                    # show silence and look broken. Idle until someone attaches;
                    # they then get whatever the ring still holds.
                    time.sleep(self.POLL_S)
                    continue
                if self._session is None and not self._attach():
                    time.sleep(self.ATTACH_RETRY_S)
                    continue
                with self.target.lock:
                    data = self._session.read()
                if data:
                    self._broadcast(data)
                self.poll_down()
                time.sleep(self.POLL_S)
            except (ArvernDebugError, OSError) as exc:
                # A link error here must not kill the RSP session; drop the RTT
                # session and re-attach when the link comes back.
                self.log(f"RTT: {exc}")
                self._session = None
                time.sleep(self.ATTACH_RETRY_S)

    def _attach(self) -> bool:
        try:
            with self.target.lock:
                self._session = RttSession.attach(self.target,
                                                  addr=self._cb_addr)
            self.log(f"RTT: attached at 0x{self._session.cb:08x} "
                     f"({len(self._session.up)} up, {len(self._session.down)} down)")
            self._warned = False
            return True
        except ArvernDebugError as exc:
            if not self._warned:
                # Once only: this fails on every retry until the firmware runs,
                # and a per-second repeat would bury the RSP log.
                self.log(f"RTT: not ready ({exc}); retrying while a client is "
                         f"connected")
                self._warned = True
            self._session = None
            return False

    # -- clients --------------------------------------------------------------
    def _accept_pending(self) -> None:
        """Accept whoever is waiting, without blocking.

        select() rather than toggling O_NONBLOCK: client sockets are left
        BLOCKING on purpose so sendall() is reliable. On a non-blocking socket
        sendall() may raise BlockingIOError after sending only part of the
        buffer, which silently truncates the terminal output and -- because the
        error is indistinguishable from a dead peer -- drops the client too.
        """
        if self._srv is None:
            return
        while True:
            try:
                ready, _, _ = select.select([self._srv], [], [], 0)
            except (OSError, ValueError):
                return
            if not ready:
                return
            try:
                sock, addr = self._srv.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            self._clients.append(sock)
            self.log(f"RTT: client {addr[0]}:{addr[1]}")

    def _broadcast(self, data: bytes) -> None:
        # Sockets are blocking here, so sendall() either delivers everything or
        # raises for a genuinely dead peer -- no partial writes to lose.
        for sock in list(self._clients):
            try:
                sock.sendall(data)
            except OSError:
                self._drop(sock)

    def poll_down(self) -> None:
        """Forward anything a client typed into the RTT down-channel.

        Logged, not silent: when a keystroke produces no reaction the only
        question that matters is whether the host forwarded it, and a quiet
        write makes host-side and target-side failures look identical.
        """
        if self._session is None or not self._session.down:
            return
        if not self._clients:
            return
        try:
            readable, _, _ = select.select(self._clients, [], [], 0)
        except (OSError, ValueError):
            return
        for sock in readable:
            try:
                chunk = sock.recv(256)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                self._drop(sock)
                continue
            if not chunk:
                self._drop(sock)             # recv() == b"" means peer closed
                continue
            with self.target.lock:
                n = self._session.write(chunk)
            self.log(f"RTT: -> {chunk!r} ({n}/{len(chunk)} bytes)")
            if n < len(chunk):
                # The ring holds size-1 bytes. If it is full the firmware is not
                # calling SEGGER_RTT_GetKey -- most often because the hart is
                # sitting at a GDB breakpoint, so its main loop never runs.
                self.log("RTT: down-buffer full -- the target is not reading it "
                         "(is the hart halted at a breakpoint?)")

    def _drop(self, sock) -> None:
        if sock in self._clients:
            self._clients.remove(sock)
        try:
            sock.close()
        except OSError:
            pass
        self.log("RTT: client disconnected")


class GdbServer:
    """A stoppable RSP listener (accepts one GDB client at a time). ``stop()``
    closes the listen socket so a blocked ``accept()`` unwinds cleanly -- lets a
    GUI Start/Stop it on a worker thread."""

    def __init__(self, target: Target, host: str = "localhost",
                 port: int = DEFAULT_PORT, log=print, trace=None):
        self.target, self.host, self.port, self.log = target, host, port, log
        self.trace = trace           # optional RSP wire trace (rx/tx per packet)
        self._srv = None
        self._running = False

    def serve_forever(self) -> None:
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((self.host, self.port))
        self._srv.listen(1)
        self._running = True
        self.log(f"arvern-gdbserver {__version__} listening on "
                 f"{self.host}:{self.port}  (GDB:  target remote "
                 f"{self.host}:{self.port})")
        try:
            while self._running:
                try:
                    sock, addr = self._srv.accept()
                except OSError:
                    break                     # listen socket closed by stop()
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.log(f"connection from {addr[0]}:{addr[1]}")
                try:
                    serve_connection(sock, self.target, log=self.log,
                                     trace=self.trace)
                except (ArvernDebugError, OSError) as exc:
                    self.log(f"session ended: {exc}")
                finally:
                    sock.close()
        finally:
            self._srv.close()
            self._srv = None
            self.log("stopped")

    def stop(self) -> None:
        self._running = False
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass


def serve(target: Target, host: str = "localhost", port: int = DEFAULT_PORT,
          log=print, trace=None) -> None:
    """Accept GDB connections forever (one at a time) and service them."""
    GdbServer(target, host=host, port=port, log=log, trace=trace).serve_forever()


# -- entry point (CLI by default, --gui launches the control panel) -----------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="arvern-gdbserver",
        description="GDB RSP server bridging GDB/IDEs to the aRVern core over the "
                    "arv_dtm debug link (UART, I2C or JTAG).")
    p.add_argument("--version", action="version",
                   version=f"arvern-gdbserver {__version__}")
    p.add_argument("--gui", action="store_true",
                   help="launch the mini control GUI (the default when no "
                        "arguments are given)")
    p.add_argument("--cli", action="store_true",
                   help="force the headless CLI server (never open the GUI)")
    p.add_argument("--trace", action="store_true",
                   help="print the RSP packet traffic between GDB and the server")
    p.add_argument("--slow", action="store_true",
                   help="disable FTDI fast mode (use the standard VCP driver)")
    # GUI-relevant options default to None so the GUI can tell "not passed" from
    # an explicit value and NOT clobber the user's saved settings with a default
    # on every launch. The concrete fallbacks (below) are applied only on the
    # headless path; the GUI restores from QSettings instead.
    p.add_argument("--listen", default=None, metavar="HOST:PORT",
                   help=f"GDB listen address (default localhost:{DEFAULT_PORT})")
    p.add_argument("--transport", default=None, metavar="LINK",
                   help="DTM link: uart (default), i2c (USB-ISS/FT232H), or jtag (FT232H)")
    # Off by default: it costs a thread and a listening socket, and only helps
    # firmware built against SEGGER RTT. DEFAULT_RTT_PORT (19021) is SEGGER's own.
    p.add_argument("--rtt-port", type=int, default=0, dest="rtt_port",
                   metavar="PORT",
                   help=f"also serve SEGGER RTT channel 0 on PORT (e.g. "
                        f"{DEFAULT_RTT_PORT}; "
                        "0 = off). Lets a terminal read firmware printf while "
                        "GDB holds the adapter")
    p.add_argument("--rtt-poll", type=float, default=100.0, dest="rtt_poll",
                   metavar="MS",
                   help="RTT poll interval in ms (default 100). The up-buffer is "
                        "NO_BLOCK_SKIP, so polling slower than the firmware "
                        "prints loses text")
    p.add_argument("--rtt-addr", type=lambda s: int(s, 0), default=None,
                   dest="rtt_addr", metavar="ADDR",
                   help="RTT control-block address; default scans SRAM for it "
                        "(the server has no ELF to take _SEGGER_RTT from)")
    p.add_argument("--adapter", default=None, choices=ADAPTERS,
                   help="host USB bridge: auto (detect, default), generic (any "
                        "USB-serial), usb-iss, or ft232h -- must fit --transport")
    p.add_argument("--i2c-addr", type=lambda s: int(s, 0), default=None, dest="i2c_addr",
                   metavar="ADDR", help="I2C target address for --transport i2c "
                                        "(7-bit, default 0x30)")
    p.add_argument("--i2c-speed", default=None, dest="i2c_speed",
                   choices=("100k", "400k", "1000k"),
                   help="I2C SCL bus speed for --transport i2c (default 400k)")
    p.add_argument("--jtag-freq", type=float, default=None, dest="jtag_freq",
                   metavar="HZ", help="TCK frequency in Hz for --transport jtag "
                                      "(default 1000000 = 1 MHz)")
    p.add_argument("-p", "--port", default=None, dest="serial_port",
                   help="serial device; omit/'auto' to auto-detect the sole USB port")
    p.add_argument("-b", "--baud", type=int, default=None, help="host baud (default 115200)")
    p.add_argument("-t", "--timeout", type=float, default=1.0, help="per-op timeout (s)")
    p.add_argument("--break-baud", type=int, default=300, dest="break_baud",
                   help="baud for the auto-baud break re-arm frame (default 300)")
    p.add_argument("-v", "--verbose", action="count", default=0,
                   help="-v info, -vv debug (raw frames on UART links)")
    return p


def _gui_available() -> bool:
    """True if PySide6 (the ``[gui]`` extra) can be imported."""
    import importlib.util
    try:
        return importlib.util.find_spec("PySide6") is not None
    except (ImportError, ValueError):
        return False


_GUI_HINT = ("the gdbserver GUI needs PySide6 -- install the GUI extra from the "
             "arvern-tools checkout:  pip install '.[gui]'")


def main(argv=None) -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    args = build_parser().parse_args(argv)
    level = (logging.WARNING, logging.INFO, logging.DEBUG)[min(args.verbose, 2)]
    logging.basicConfig(level=level, format="%(name)s: %(message)s")
    # No arguments at all -> open the GUI; --gui forces it, --cli forces headless.
    # Without PySide6 an explicit --gui is an error; a bare launch runs headless.
    want_gui = args.gui or (not raw and not args.cli)
    if want_gui and not _gui_available():
        if args.gui:
            print(f"error: {_GUI_HINT}", file=sys.stderr)
            return 1
        print(f"note: {_GUI_HINT}; starting the headless server (--cli)",
              file=sys.stderr)
        want_gui = False
    if want_gui:
        from .gui.gdbpanel import run_gui
        return run_gui(args)

    print(f"arvern-gdbserver {__version__}", file=sys.stderr)
    # Apply the headless fallbacks for options left unset (None) by the parser.
    listen = args.listen or f"localhost:{DEFAULT_PORT}"
    transport = args.transport or "uart"
    baud = args.baud if args.baud is not None else 115200
    i2c_addr = args.i2c_addr if args.i2c_addr is not None else 0x30
    i2c_speed = args.i2c_speed or "400k"
    jtag_freq = args.jtag_freq if args.jtag_freq is not None else 1_000_000
    adapter = args.adapter or "auto"
    host, _, port = listen.partition(":")
    _elog = lambda m: print(m, file=sys.stderr)
    try:
        serial_port, adapter, detected = resolve_link(transport, args.serial_port,
                                                      adapter)
        if detected:
            print(f"auto-detected port: {serial_port}", file=sys.stderr)
        target = Target.open_link(transport, port=serial_port,
                                  baud=baud, timeout=args.timeout,
                                  break_baud=args.break_baud,
                                  fast=("off" if args.slow else "auto"),
                                  i2c_addr=i2c_addr, i2c_speed=i2c_speed,
                                  jtag_freq=jtag_freq,
                                  # JTAG pipelining is safe only for controlled bulk
                                  # transfers (the loader); the gdbserver's arbitrary
                                  # interactive access must use the per-op path.
                                  jtag_pipeline=False,
                                  adapter=adapter, log=_elog)
    except ArvernDebugError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    trace = (lambda line: print(f"  {line}", file=sys.stderr)) if args.trace else None
    rtt = None
    if args.rtt_port:
        rtt = RttServer(target, host=host or "localhost", port=args.rtt_port,
                        cb_addr=args.rtt_addr, log=_elog,
                        poll_s=max(args.rtt_poll, 1.0) / 1000.0)
        rtt.start()
    try:
        serve(target, host=host or "localhost", port=int(port or DEFAULT_PORT),
              log=lambda m: print(m, file=sys.stderr), trace=trace)
    except KeyboardInterrupt:
        print("\nshutting down", file=sys.stderr)
    finally:
        # Stop the RTT poller BEFORE closing the link, or it wakes to a dead
        # transport and raises inside a thread nobody is watching.
        if rtt is not None:
            rtt.stop()
        target.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
