# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.gui.controller
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Worker-thread owner of the debug link.

The GUI must never touch the serial link on the UI thread: a halt, a memory
read, or a multi-second firmware load would freeze the window. Instead a single
:class:`DebugController` owns the :class:`~arvern_debug.target.Target` and lives
on its own ``QThread`` (moved there by :class:`~arvern_debug.gui.mainwindow.MainWindow`).

The contract is signals in both directions:

* the UI invokes the ``do_*`` slots (queued across the thread boundary), so the
  actual work runs on the worker thread;
* the controller reports back only through the signals below -- state changes,
  register/memory data, load progress, and errors -- which the UI connects to.

Every operation is wrapped so a failure surfaces as an ``error`` signal and
never kills the worker thread.
"""

from __future__ import annotations

import codecs
import logging

from PySide6.QtCore import QObject, Signal, Slot

from .. import session
from ..dm import C_EBREAK_BYTES, EBREAK_BYTES, MCONTROL6_HIT0, REGNO_DCSR, REGNO_DPC
from ..errors import ArvernDebugError
from ..rtt import RttSession
from ..target import Target

_log = logging.getLogger("arvern_debug.gui")

#: Sentinel port value that opens the in-process mock DTM instead of a serial
#: link -- lets the whole GUI be driven with no hardware.
MOCK_PORT = "mock"


class DebugController(QObject):
    """Owns the :class:`Target` and runs all debug I/O on its worker thread."""

    # -- outbound signals (worker -> UI) --------------------------------------
    connected = Signal(dict)               # Target.info() on successful connect
    disconnected = Signal()
    hart_state = Signal(bool)              # True = halted, False = running
    registers = Signal(dict)               # {'x0'..'x31': int, 'pc': int}
    memory = Signal(object, bytes)         # addr, data -- addr is object (see below)
    code = Signal(object, bytes)           # addr, bytes for the disassembly view
    # NOTE: addresses travel as `object` not `int` -- a Qt `int` is 32-bit signed,
    # so a 0x80000000+ address (FPGA data region) would wrap negative in transit.
    csrs = Signal(object)                  # {csr_addr: value | None} -- int keys, so object not dict
    loaded = Signal(str)                   # path of a just-loaded image (for source view)
    load_progress = Signal(int, int, str)  # done, total, phase ("write"/"verify")
    coreinfo = Signal(object)              # {misa, mvendorid, ..., triggers, dm_version}
    breakpoints = Signal(object)           # current set() of code-breakpoint addresses
    watchpoints = Signal(object)           # current set() of data-watchpoint addresses
    wp_values = Signal(object)             # {addr: int value | None} -- live watch poll
    rtt_text = Signal(str)                 # decoded text drained from RTT up-channel 0
    rtt_status = Signal(object)            # {"summary", "up", "down"} on attach, None on detach
    halt_cause = Signal(object)            # {"cause": <dcsr.cause 1-5>, "pc": <dpc>} on each halt
    status_polled = Signal()               # ack for every do_poll_status, success or not
    variables = Signal(object, bool)       # {addr: value|None}, is_poll -- ELF-variable values
    busy = Signal(bool)                    # brackets every long operation
    error = Signal(str)                    # human-readable failure text
    log = Signal(str)                      # informational line for the log pane

    break_baud = 300                       # UART auto-baud break baud (9/break_baud s)

    def __init__(self) -> None:
        super().__init__()
        self._target: Target | None = None
        # Code breakpoints: addr -> ("hw", trigger_idx) | ("sw", original_bytes).
        self._breakpoints: dict = {}
        self._watchpoints: dict = {}   # ENABLED: data addr -> (trigger idx, access)
        # DISABLED watchpoints keep their config but hold no trigger slot:
        # addr -> (tdata1, tdata2, access).
        self._disabled_watchpoints: dict = {}
        # Per-entry extras, keyed by the same addr. Separate dicts rather than
        # widening the tuples above, which are unpacked in a dozen places.
        self._wp_size: dict = {}       # addr -> byte width, for rendering the value
        self._wp_live: dict = {}       # addr -> poll this one over SBA (no trigger)
        self._temp_bps: set = set()    # run-to-cursor breakpoints (auto-clear on hit)
        self._trigger_count = 0        # implemented HW triggers (from coreinfo)
        self._rtt = None               # RttSession once attached
        # RTT arrives as arbitrary byte chunks, so a UTF-8 sequence can straddle
        # two polls. An incremental decoder holds the partial sequence instead of
        # emitting a replacement char for each half.
        self._rtt_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        # Last hart state pushed to the UI. The status poll reports a halt only on
        # a running->halted edge: re-reporting would re-read hit0 (already cleared)
        # and replace the exact watchpoint message with a vague one.
        self._reported_halted: bool | None = None
        # A reset clears dcsr.ebreakm. After a reset that leaves the hart running
        # it cannot be re-armed (CSR access is halt-only), so that is done on the
        # next halt instead -- else an injected ebreak traps into the firmware.
        self._need_rearm = False

    @property
    def connected_ok(self) -> bool:
        return self._target is not None

    # -- internal helpers ------------------------------------------------------
    def _guard(self, what: str, fn, needs_target: bool = True,
               background: bool = False) -> None:
        """Run ``fn`` with busy bracketing and uniform error reporting.

        Keeps the worker alive on any exception: an ``ArvernDebugError`` is
        reported verbatim, anything else as an unexpected error.

        ``background`` suppresses the busy bracketing, for work the user did not
        ask for and should not see. A repeating poll would otherwise disable and
        re-enable every button on each tick -- at 2 Hz that reads as the whole
        toolbar flickering. Errors still propagate: the UI stops polling on the
        first one, so this cannot become a silent failure.
        """
        if needs_target and self._target is None:
            if not background:
                self.error.emit(f"{what}: not connected")
            return
        if not background:
            self.busy.emit(True)
        try:
            fn()
        except ArvernDebugError as exc:
            self.error.emit(f"{what}: {exc}")
            _log.debug("%s failed", what, exc_info=True)
        except Exception as exc:  # noqa: BLE001 - the worker must survive
            self.error.emit(f"{what}: unexpected error: {exc}")
            # Unexpected means we do not know what it was, so the traceback IS
            # the diagnosis. Log it rather than discarding it -- with the Debug
            # log enabled it lands in the GUI's own pane.
            _log.error("%s: unexpected error", what, exc_info=True)
        finally:
            if not background:
                self.busy.emit(False)

    def _emit_state(self) -> None:
        """Push hart run/halt state (and registers, if halted) to the UI."""
        if self._target is None:
            return
        halted = self._target.is_halted()
        if halted and self._need_rearm:
            self._rearm_debug()
        self._reported_halted = halted
        self.hart_state.emit(halted)
        if halted:
            self.registers.emit(self._target.registers())
            self._emit_halt_cause()

    def _rearm_debug(self) -> None:
        """Re-establish what a reset clears (hart must be halted): dcsr.ebreakm so
        a software-breakpoint ebreak enters Debug Mode, plus the sticky havereset."""
        self._target.dm.enable_ebreak_debug()
        self._target.dm.ack_havereset()
        self._need_rearm = False

    def _reset_link_state(self) -> None:
        """Forget everything tied to the current link (bookkeeping only, no I/O)."""
        self._breakpoints = {}
        self._temp_bps = set()
        self._watchpoints = {}
        self._disabled_watchpoints = {}
        self._wp_size = {}
        self._wp_live = {}
        self._trigger_count = 0
        self._rtt = None               # the block address dies with the link
        self._reported_halted = None
        self._need_rearm = False

    def _emit_halt_cause(self) -> None:
        """Report *why* the hart is halted: dcsr.cause + the halted pc (dpc), plus
        the exact watchpoint that fired when it can be pinned down.

        On a trigger halt (cause=2) each active watchpoint's mcontrol6 ``hit0``
        (tdata1[22]) is read: the one set names the *exact* watchpoint even with
        several armed. ``hit0`` is cleared as it is read so a stale hit from a
        prior halt cannot misattribute the next one. (HW execute breakpoints are
        identified by pc and are re-armed on resume, which clears their hit0.)
        """
        try:
            dcsr = self._target.read_csr(REGNO_DCSR)
            pc = self._target.pc()
            cause = (dcsr >> 6) & 0x7
            wp_addr = None
            if cause == 2 and self._watchpoints:
                for addr, (idx, _acc) in list(self._watchpoints.items()):
                    if self._target.dm.check_and_clear_trigger_hit0(idx):
                        wp_addr = addr
        except ArvernDebugError:
            return
        self.halt_cause.emit({"cause": cause, "pc": pc, "wp_addr": wp_addr})

    # -- connection ------------------------------------------------------------
    @Slot(str, int, str, int, str, str, int)
    def do_connect(self, port: str, baud: int, transport: str = "uart",
                   i2c_addr: int = 0x30, i2c_speed: str = "400k",
                   adapter: str = "auto", jtag_freq: int = 1_000_000) -> None:
        """Open the link. ``adapter`` is the host bridge for ``transport``
        (UART: ``auto``/``generic``/``usb-iss``; I2C: ``usb-iss``/``ft232h``)."""
        if self._target is not None:
            # A second Connect (e.g. a double-click) must not leak the first
            # port: drop the old link first, best-effort.
            self.log.emit("connect: closing the previous link first")
            old, self._target = self._target, None
            self._reset_link_state()
            try:
                old.close()
            except Exception:  # noqa: BLE001 - the old link may already be dead
                _log.debug("closing the previous link failed", exc_info=True)

        def run():
            if port == MOCK_PORT:
                self._target = Target.open_mock()
                self.log.emit("connected to in-process mock DTM")
            elif transport == "i2c":
                i2c_adapter = adapter if adapter in ("usb-iss", "ft232h") else "usb-iss"
                self._target = Target.open_i2c(port, target_addr=i2c_addr,
                                               adapter=i2c_adapter, speed=i2c_speed,
                                               log=self.log.emit)
                where = "FT232H" if i2c_adapter == "ft232h" else f"USB-ISS on {port}"
                self.log.emit(f"connected: I2C ({where}), "
                              f"target 0x{i2c_addr:02x} @ {i2c_speed}Hz")
            elif transport == "jtag":
                # JTAG is libusb MPSSE: an ftdi:// URL in the port, else the
                # first FT232H.
                self._target = Target.open_jtag(url=port or None, frequency=jtag_freq,
                                                log=self.log.emit)
                self.log.emit(f"connected: JTAG (FT232H) @ {jtag_freq/1e6:g} MHz TCK")
            else:
                self._target = Target.open_uart(port, baud=baud,
                                                break_baud=self.break_baud,
                                                adapter=adapter, log=self.log.emit)
                desc = "UART via USB-ISS" if adapter == "usb-iss" else "UART"
                self.log.emit(f"connected: {desc} on {port} @ {baud} baud")
            self._need_rearm = True    # dcsr.ebreakm is unknown on a fresh link
            try:
                info = self._target.info()
            except BaseException:
                # The port opened but the DM does not answer: close it rather
                # than keep a half-open link while the UI reports a failure.
                t, self._target = self._target, None
                try:
                    t.close()
                except Exception:  # noqa: BLE001
                    pass
                raise
            self.connected.emit(info)
            self._emit_state()
        self._guard("connect", run, needs_target=False)

    @Slot()
    def do_disconnect(self) -> None:
        """Drop the link. Always completes, even on a dead/unplugged adapter:
        link exceptions are swallowed and ``disconnected`` is always emitted, so
        the UI is never left stuck "connected"."""
        try:
            # Un-patch software breakpoints before dropping the link
            # (best-effort: only while halted, and skipped on a dead link).
            if self._target is not None:
                try:
                    if self._target.is_halted():
                        self._restore_sw_breakpoints()
                except Exception:  # noqa: BLE001 - e.g. a serial error on unplug
                    _log.debug("disconnect: breakpoint restore skipped", exc_info=True)
            self._reset_link_state()
            self.rtt_status.emit(None)
            if self._target is not None:
                t, self._target = self._target, None
                try:
                    t.close()
                except Exception as exc:  # noqa: BLE001
                    self.log.emit(f"disconnect: closing the link failed: {exc}")
                    _log.debug("close failed", exc_info=True)
                self.log.emit("disconnected")
        finally:
            self._target = None
            self.disconnected.emit()

    # -- run control -----------------------------------------------------------
    @Slot()
    def do_halt(self) -> None:
        def run():
            self._target.halt()
            self.log.emit("halted")
            self._emit_state()
        self._guard("halt", run)

    def _step_off_trigger(self) -> bool:
        """Single-step past an instruction that would immediately re-fire a
        trigger, with the offending trigger(s) momentarily disabled.

        Two cases re-fire forever on a plain resume:
        * an execute **breakpoint** AT the pc (a HW trigger fires on the
          instruction at its address; it even outranks single-step in aRVern's
          debug-entry priority), and
        * a data **watchpoint**: it fires *before* the load/store completes, so
          ``dpc`` stays on the accessing instruction and resuming re-does the
          access -> re-fire.

        Returns True if a step was performed.
        """
        pc = self._target.pc()
        entry = self._breakpoints.get(pc)
        if entry is not None:
            kind, payload = entry
            if kind == "hw":
                session.step_off_exec_trigger(self._target, payload, pc)
            else:  # sw: restore the real instruction, step, re-inject the ebreak
                self._target.write_mem(pc, payload)
                try:
                    self._target.step()
                finally:
                    self._breakpoints[pc] = ("sw", self._inject_ebreak(pc))
            return True
        # Data watchpoint: this halt is a trigger (cause=2) that is not a code
        # breakpoint -> the pc is the accessing load/store. Step past it with the
        # watchpoints disabled, then restored. Skip a non-trigger (manual) halt.
        try:
            is_wp_halt = self._watchpoints and session.halted_cause(self._target) == 2
        except ArvernDebugError:
            is_wp_halt = False
        if is_wp_halt:
            session.step_off_watchpoints(
                self._target, [idx for _a, (idx, _acc) in self._watchpoints.items()])
            return True
        return False

    @Slot()
    def do_resume(self) -> None:
        def run():
            if not self._target.is_halted():
                self.log.emit("already running")
                return                 # step-off below reads dcsr -- halt-only
            self._step_off_trigger()   # else the pc's trigger re-fires at once
            self._target.resume()
            self.log.emit("resumed")
            self._emit_state()
        self._guard("resume", run)

    @Slot()
    def do_step(self) -> None:
        def run():
            if not self._step_off_trigger():   # this already single-stepped
                self._target.step()
            self.log.emit("stepped")
            self._emit_state()
        self._guard("step", run)

    @Slot()
    def do_reset(self, halt_on_reset: bool = False) -> None:
        def run():
            self._restore_sw_breakpoints()  # un-patch code (reset preserves memory)
            if halt_on_reset:
                self._target.dm.reset_halt()    # arm resethaltreq -> halt at reset vector
                self._rearm_debug()             # the reset cleared dcsr.ebreakm
                self.log.emit("reset (halted at reset vector)")
            else:
                self._target.dm.clr_resethaltreq()  # ensure a plain reset runs
                self._target.reset()
                self._target.dm.ack_havereset()
                self._need_rearm = True         # ebreakm: re-armed on the next halt
                self.log.emit("reset (running)")
            self._forget_breakpoints()      # ndmreset wipes the trigger CSRs
            self._emit_state()
        self._guard("reset", run)

    def _forget_breakpoints(self) -> None:
        """Drop breakpoint/watchpoint bookkeeping (triggers were wiped/overwritten)."""
        if self._breakpoints or self._temp_bps or self._watchpoints \
                or self._disabled_watchpoints:
            self._breakpoints = {}
            self._temp_bps = set()
            self._watchpoints = {}
            self._disabled_watchpoints = {}
            self._wp_size = {}
            self._wp_live = {}
            self.breakpoints.emit(set())
            self.watchpoints.emit({})

    # -- registers -------------------------------------------------------------
    @Slot()
    def do_read_regs(self) -> None:
        self._guard("read registers",
                    lambda: self.registers.emit(self._target.registers()))

    @Slot(int, object)
    def do_write_reg(self, n: int, value: int) -> None:
        def run():
            self._target.write_reg(n, value)
            self.log.emit(f"x{n} = 0x{value:08x}")
            self.registers.emit(self._target.registers())
        self._guard(f"write x{n}", run)

    @Slot(object)
    def do_write_pc(self, value: int) -> None:
        """Set the pc by writing dpc -- the hart resumes/steps from here."""
        def run():
            self._target.write_csr(REGNO_DPC, value & 0xFFFFFFFF)
            self.log.emit(f"pc (dpc) = 0x{value & 0xFFFFFFFF:08x}")
            self.registers.emit(self._target.registers())   # refresh view + code highlight
        self._guard("write pc", run)

    # -- memory ----------------------------------------------------------------
    @Slot(object, int)
    def do_read_mem(self, addr: int, length: int) -> None:
        def run():
            data = self._target.read_mem(addr, length)
            self.memory.emit(addr, data)
            self.log.emit(f"read {length} B @ 0x{addr:08x}")
        self._guard("read memory", run)

    @Slot(object, bytes)
    def do_write_mem(self, addr: int, data: bytes) -> None:
        def run():
            self._target.write_mem(addr, data)
            self.log.emit(f"wrote {len(data)} B @ 0x{addr:08x}")
        self._guard("write memory", run)

    @Slot(list)
    def do_read_csrs(self, addrs: list) -> None:
        """Read each CSR in ``addrs``; unreadable ones map to ``None``.

        A CSR that traps under abstract access (unimplemented / unsupported)
        clears its cmderr inside the DM read path, so one failure never aborts
        the sweep -- the browser just shows it as unavailable.
        """
        def run():
            out = {}
            for a in addrs:
                try:
                    out[a] = self._target.read_csr(a)
                except ArvernDebugError:
                    out[a] = None
            got = sum(v is not None for v in out.values())
            self.csrs.emit(out)
            self.log.emit(f"read {got}/{len(addrs)} CSRs")
        self._guard("read CSRs", run)

    @Slot(int, object)
    def do_write_csr(self, addr: int, value: int) -> None:
        """Write one CSR, then read it back: WARL fields show what the core kept."""
        def run():
            self._target.write_csr(addr, value & 0xFFFFFFFF)
            back = self._target.read_csr(addr)
            self.csrs.emit({addr: back})
            self.log.emit(f"CSR 0x{addr:03x} <- 0x{value & 0xFFFFFFFF:08x}, "
                          f"reads 0x{back:08x}")
        self._guard("write CSR", run)

    @Slot(object, bool)
    def do_read_vars(self, items: list, poll: bool = False) -> None:
        """Read each ELF variable's value; unreadable ones map to ``None``.

        ``items`` is a list of ``(addr, size)``. Each read is capped at 8 bytes
        so an aggregate (array/struct) never turns "Read values" into a multi-KB
        UART sweep -- the caller renders those by size, not as a scalar. A single
        unmapped address falls to ``None`` instead of aborting the sweep.
        """
        def run():
            out = {}
            for addr, size in items:
                n = min(size, 8)
                if n <= 0:
                    out[addr] = None
                    continue
                try:
                    out[addr] = int.from_bytes(self._target.read_mem(addr, n), "little")
                except ArvernDebugError:
                    out[addr] = None
            got = sum(v is not None for v in out.values())
            self.variables.emit(out, poll)
            if not poll:
                # A live poll fires several times a second; logging it would
                # bury every other message in the window.
                self.log.emit(f"read {got}/{len(items)} variables")
        self._guard("read variables", run)

    @Slot(object, int)
    def do_read_code(self, addr: int, length: int) -> None:
        # Feeds the disassembly view; kept quiet (no log line) since the UI
        # re-reads the code window on every halt/step.
        self._guard("read code",
                    lambda: self.code.emit(addr, self._target.read_mem(addr, length)))

    # -- firmware load ---------------------------------------------------------
    @Slot(str, object, bool, bool)
    def do_load(self, path: str, addr: int, verify: bool, run_after: bool) -> None:
        """Load ``path`` (ELF or raw binary) over SBA, streaming progress.

        The hart is halted first (SBA is only serviced while halted). ELF images
        are placed at their segment addresses; a raw binary is written at ``addr``.
        The type is sniffed from the ELF magic, matching the CLI/loader.
        """
        def run():
            def prog(done, total, phase):
                self.load_progress.emit(done, total, phase)

            # The RTT control block lives in .bss, which this load is about to
            # overwrite -- and a different image can put it somewhere else
            # entirely. Any cached geometry is stale from here on.
            if self._rtt is not None:
                self._rtt = None
                self.rtt_status.emit(None)
                self.log.emit("RTT: detached for load (re-attach once running)")

            if not self._target.is_halted():
                self._target.halt()
                self._reported_halted = True
                self.hart_state.emit(True)
                self.log.emit("halted for load")
            # Un-patch software breakpoints first: the reset below drops their
            # bookkeeping, and an ebreak outside the new image would survive it.
            self._restore_sw_breakpoints()

            with open(path, "rb") as fh:
                is_elf = fh.read(4) == b"\x7fELF"
            entry = None
            if is_elf:
                image = self._target.load_elf(path, verify=verify, progress=prog)
                entry = image.entry
                self.log.emit(f"loaded ELF {path}  (entry 0x{entry:08x})")
            else:
                with open(path, "rb") as fh:
                    data = fh.read()
                self._target.load_binary(addr, data, verify=verify, progress=prog)
                self.log.emit(f"loaded {len(data)} B @ 0x{addr:08x}")

            self.loaded.emit(path)  # UI builds the DWARF source map from it
            # A load always resets the hart so the new image starts from the top;
            # "run after load" additionally lets it go. An ELF starts at its entry
            # point, as in arvern-loader: the reset vector may lead elsewhere (a
            # RAM-linked image on a board that resets into a boot ROM).
            if entry is not None:
                self._target.reset_halt()
                self._rearm_debug()              # the reset cleared dcsr.ebreakm
                self._target.write_csr(REGNO_DPC, entry)
                if run_after:
                    self._target.resume()
                    self.log.emit(f"reset -- running from the entry point 0x{entry:08x}")
                else:
                    self.log.emit(f"reset -- halted at the entry point 0x{entry:08x}")
            elif run_after:
                self._target.dm.clr_resethaltreq()   # ensure the reset runs
                self._target.reset()
                self._target.dm.ack_havereset()
                self._need_rearm = True          # ebreakm: re-armed on the next halt
                self.log.emit("reset -- running from the reset vector")
            else:
                self._target.reset_halt()
                self._rearm_debug()              # the reset cleared dcsr.ebreakm
                self.log.emit("reset -- halted at the reset vector")
            self._forget_breakpoints()   # the reset wiped any trigger CSRs
            self._emit_state()
        self._guard("load", run)

    # -- core identification ---------------------------------------------------
    @Slot()
    def do_read_coreinfo(self) -> None:
        """Read the ID/config CSRs and probe the Sdtrig trigger count (halted)."""
        def run():
            info = {}
            for name, addr in (("misa", 0x301), ("mvendorid", 0xF11),
                               ("marchid", 0xF12), ("mimpid", 0xF13),
                               ("mhartid", 0xF14), ("marv_cfg", 0xFFF)):
                try:
                    info[name] = self._target.read_csr(addr)
                except ArvernDebugError:
                    info[name] = None
            self._trigger_count = self._target.dm.trigger_count()
            info["triggers"] = self._trigger_count
            self._target.dm.enable_ebreak_debug()   # so injected ebreaks halt
            # Clean slate: drop any triggers a prior session left armed.
            for i in range(self._trigger_count):
                self._target.dm.clear_trigger(i)
            # Only entries that held a trigger are invalid now. Live-only watch
            # rows (added from the ELF list before the first halt) hold none and
            # must survive, as must software breakpoints (ebreak patches in RAM).
            self._breakpoints = {a: e for a, e in self._breakpoints.items()
                                 if e[0] != "hw"}
            self._temp_bps &= set(self._breakpoints)
            for addr in list(self._watchpoints):
                del self._watchpoints[addr]
                self._wp_size.pop(addr, None)
                self._wp_live.pop(addr, None)
            info["dm_version"] = self._target.info()["dm_version"]
            info["idcode"] = getattr(self._target.dm.dmi.transport, "idcode", None)
            self.coreinfo.emit(info)
            self.breakpoints.emit(set(self._breakpoints))
            self._emit_watchpoints()
        self._guard("read core info", run)

    # -- hardware breakpoints (Sdtrig) -----------------------------------------
    @Slot(object)
    def do_toggle_breakpoint(self, addr: int) -> None:
        """Toggle a code breakpoint at ``addr`` (hart must be halted).

        Uses a HW Sdtrig trigger when one is free, otherwise an unlimited
        software breakpoint (an injected ``ebreak``). Transparent to the caller.
        """
        def run():
            if addr in self._breakpoints:
                self._remove_breakpoint(addr)
                self.log.emit(f"breakpoint cleared @ 0x{addr:08x}")
            else:
                self._add_breakpoint(addr)
            self.breakpoints.emit(set(self._breakpoints))
        self._guard("breakpoint", run)

    @Slot(object)
    def do_run_to(self, addr: int) -> None:
        """Run to ``addr``: arm a temporary breakpoint there, then resume."""
        def run():
            if addr not in self._breakpoints:
                self._add_breakpoint(addr, temporary=True)
                self.breakpoints.emit(set(self._breakpoints))
            self._step_off_trigger()
            self._target.resume()
            self.log.emit(f"running to 0x{addr:08x}")
            self._emit_state()
        self._guard("run to cursor", run)

    def _emit_watchpoints(self) -> None:
        """Push all watchpoints (enabled + disabled) as {addr: {access, enabled}}."""
        wps = {a: {"access": acc, "enabled": True}
               for a, (idx, acc) in self._watchpoints.items()}
        wps.update({a: {"access": acc, "enabled": False}
                    for a, (t1, t2, acc) in self._disabled_watchpoints.items()})
        free = self._free_trigger() is not None
        for a, d in wps.items():
            d["size"] = self._wp_size.get(a, 4)
            d["live"] = bool(self._wp_live.get(a))
            # A row can take a break only if it already holds a trigger, or one is
            # spare. HW breakpoints draw on the same budget, so this cannot be
            # worked out from the watchpoint list alone.
            d["can_arm"] = bool(d["enabled"] or free)
        self.watchpoints.emit(wps)

    @Slot(object, int, str)
    def do_toggle_watchpoint(self, addr: int, size: int = 1, access: str = "rw") -> None:
        """Toggle a HW data watchpoint over ``size`` bytes at ``addr``. ``access``
        is ``"r"`` (reads), ``"w"`` (writes) or ``"rw"`` (both). A multi-byte span
        is watched as one NAPOT region. Removing works on enabled or disabled ones."""
        def run():
            if addr in self._watchpoints:
                self._target.dm.clear_trigger(self._watchpoints.pop(addr)[0])
                self._wp_size.pop(addr, None); self._wp_live.pop(addr, None)
                self.log.emit(f"watchpoint cleared @ 0x{addr:08x}")
            elif addr in self._disabled_watchpoints:
                del self._disabled_watchpoints[addr]     # held no trigger
                self._wp_size.pop(addr, None); self._wp_live.pop(addr, None)
                self.log.emit(f"watchpoint cleared @ 0x{addr:08x}")
            else:
                # New rows start with break OFF and live ON: watching should
                # observe by default. Breaking consumes one of the core's few
                # triggers and stops the program on the first access, which is
                # seldom what you want the moment you add a row -- and it needs
                # no trigger to be added, so the list is never capped.
                self._disabled_watchpoints[addr] = (0, addr & 0xFFFFFFFF, access)
                self._wp_size[addr] = size
                self._wp_live[addr] = True
                self.log.emit(
                    f"watching 0x{addr:08x} (live; break off -- set it in the table)")
            self._emit_watchpoints()
        self._guard("watchpoint", run)

    @Slot(object, bool)
    def do_set_watchpoint_live(self, addr: int, on: bool) -> None:
        """Turn live polling on/off for one watchpoint entry.

        Independent of enabled/access: breaking consumes a hardware trigger,
        live update is only a periodic SBA read and consumes none. An entry can
        therefore be live while disabled, or armed while not live.
        """
        def run():
            self._wp_live[addr] = bool(on)
            self._emit_watchpoints()
        self._guard("watchpoint live", run)

    @Slot(bool, bool)
    def do_poll_watchpoints(self, quiet: bool = True, all_rows: bool = False) -> None:
        """Read the value of every live watchpoint entry. No halt: SBA arbitrates
        for the data port, so this samples a running hart without disturbing it."""
        def run():
            out = {}
            addrs = (set(self._watchpoints) | set(self._disabled_watchpoints)
                     if all_rows else
                     {a for a, on in self._wp_live.items() if on})
            for addr in addrs:
                n_bytes = min(self._wp_size.get(addr, 4) or 4, 8)
                try:
                    out[addr] = int.from_bytes(
                        self._target.read_mem(addr, n_bytes), "little")
                except ArvernDebugError:
                    out[addr] = None
            self.wp_values.emit(out)
            if not quiet:
                self.log.emit(f"read {len(out)} live watchpoint(s)")
        self._guard("poll watchpoints", run, background=not all_rows)

    @Slot(object, str)
    def do_set_watchpoint_mode(self, addr: int, mode: str) -> None:
        """Set a row's break mode in one step: ``"off"`` / ``"r"`` / ``"w"`` / ``"rw"``.

        Done here rather than as an enable-then-set-access pair from the UI, so a
        transition is atomic on the worker thread and cannot be interleaved with
        a live poll or leave a trigger claimed after a failed second step.
        """
        def run():
            enabled = addr in self._watchpoints
            if mode == "off":
                if enabled:
                    idx, acc = self._watchpoints.pop(addr)
                    t1 = self._target.dm.read_trigger_tdata1(idx) & ~MCONTROL6_HIT0
                    t2 = self._target.dm.read_trigger_tdata2(idx)
                    self._target.dm.clear_trigger(idx)          # give the trigger back
                    self._disabled_watchpoints[addr] = (t1, t2, acc)
                    self.log.emit(f"break off @ 0x{addr:08x} (trigger {idx} freed)")
            elif enabled:
                idx = self._watchpoints[addr][0]
                self._target.dm.set_trigger_access(idx, mode)
                self._watchpoints[addr] = (idx, mode)
                self.log.emit(f"break @ 0x{addr:08x} -> [{mode}]")
            elif addr in self._disabled_watchpoints:
                idx = self._free_trigger()
                if idx is None:
                    self.error.emit(
                        f"no free trigger for a break @ 0x{addr:08x} "
                        f"(all {self._trigger_count} in use) -- live update needs none")
                    self._emit_watchpoints()                    # revert the combo
                    return
                size = self._wp_size.get(addr, 4)
                self._target.dm.set_access_watchpoint(idx, addr, size, mode)
                self._watchpoints[addr] = (idx, mode)
                del self._disabled_watchpoints[addr]
                self.log.emit(f"break @ 0x{addr:08x} [{mode}] (HW trigger {idx})")
            else:
                return
            self._emit_watchpoints()
        self._guard("watchpoint mode", run)

    # -- breakpoint helpers ----------------------------------------------------
    def _free_trigger(self):
        """Lowest unused Sdtrig index (shared by HW breakpoints + watchpoints)."""
        used = {i for k, i in self._breakpoints.values() if k == "hw"}
        used |= {v[0] for v in self._watchpoints.values()}
        return session.free_trigger(self._trigger_count, used)

    def _add_breakpoint(self, addr: int, temporary: bool = False) -> None:
        idx = self._free_trigger()
        if idx is not None:
            self._target.dm.set_exec_trigger(idx, addr)
            self._breakpoints[addr] = ("hw", idx)
            self.log.emit(f"breakpoint set @ 0x{addr:08x} (HW trigger {idx})")
        else:
            self._breakpoints[addr] = ("sw", self._inject_ebreak(addr))
            self.log.emit(f"breakpoint set @ 0x{addr:08x} (software ebreak)")
        if temporary:
            self._temp_bps.add(addr)

    def _remove_breakpoint(self, addr: int) -> None:
        kind, payload = self._breakpoints.pop(addr)
        if kind == "hw":
            self._target.dm.clear_trigger(payload)
        else:
            self._target.write_mem(addr, payload)   # restore original bytes
        self._temp_bps.discard(addr)

    def _inject_ebreak(self, addr: int) -> bytes:
        """Overwrite the instruction at ``addr`` with (c.)ebreak; return the original."""
        orig = self._target.read_mem(addr, 4)
        if (orig[0] & 0x3) != 0x3:                  # 16-bit compressed instruction
            self._target.write_mem(addr, C_EBREAK_BYTES)
            return orig[:2]
        self._target.write_mem(addr, EBREAK_BYTES)  # 32-bit instruction
        return orig[:4]

    def _restore_sw_breakpoints(self) -> None:
        """Un-patch every software breakpoint (write the original bytes back)."""
        for addr, (kind, payload) in list(self._breakpoints.items()):
            if kind == "sw":
                try:
                    self._target.write_mem(addr, payload)
                except ArvernDebugError:
                    pass

    @Slot()
    def do_poll_status(self) -> None:
        """Cheap running->halted check: if the hart has halted (e.g. hit a
        breakpoint), report the new state + registers. Driven by a UI timer.

        Always answers with ``status_polled`` (the UI's in-flight ack), and runs
        under the guard so ANY failure -- including a raw serial exception from an
        unplugged adapter -- arrives as a ``"status poll: ..."`` error. A halt is
        reported once, on the running->halted edge: a repeat would re-read the
        (already cleared) trigger hit bits and lose which watchpoint fired."""
        def run():
            if not self._target.is_halted() or self._reported_halted:
                return
            # auto-clear a run-to-cursor temp breakpoint we've now reached
            if self._temp_bps:
                pc = self._target.pc()
                if pc in self._breakpoints and pc in self._temp_bps:
                    self._remove_breakpoint(pc)
                    self.breakpoints.emit(set(self._breakpoints))
            self._emit_state()   # hart_state + registers + halt_cause
        try:
            self._guard("status poll", run, background=True)
        finally:
            self.status_polled.emit()

    # -- RTT terminal ----------------------------------------------------------
    # All of this runs against a *running* hart: SBA arbitrates for the data AHB
    # port, so the terminal never halts the core to read its own console output.
    @Slot(object)
    def do_rtt_attach(self, addr) -> None:
        """Find and validate the control block. ``addr`` may be None (scan)."""
        def run():
            self._rtt = RttSession.attach(self._target, addr=addr,
                                          log=self.log.emit)
            self._rtt_decoder.reset()
            self.log.emit(self._rtt.summary())
            self.rtt_status.emit({
                "summary": self._rtt.summary(),
                "cb": self._rtt.cb,
                "up": len(self._rtt.up),
                "down": len(self._rtt.down),
                "can_send": bool(self._rtt.down),
            })
        self._guard("RTT attach", run)

    @Slot()
    def do_rtt_detach(self) -> None:
        self._rtt = None
        self.rtt_status.emit(None)
        self.log.emit("RTT: detached")

    @Slot()
    def do_rtt_poll(self) -> None:
        """Drain the up-channel. Background: this ticks several times a second
        and must not bracket every button with busy state."""
        if self._rtt is None:
            return

        def run():
            data = self._rtt.read()
            # Always emit, even empty: the view uses this as the ack that clears
            # its in-flight flag. Emitting only on data would wedge the poll the
            # first time the target had nothing to say.
            self.rtt_text.emit(self._rtt_decoder.decode(data) if data else "")
        self._guard("RTT poll", run, background=True)

    @Slot(str)
    def do_rtt_send(self, text: str) -> None:
        """Push a line to down-channel 0.

        Nothing in the aRVern example firmware consumes the down-channel yet, so
        a successful send only means the bytes reached the ring and WrOff moved.
        """
        if self._rtt is None:
            self.error.emit("RTT send: not attached")
            return

        def run():
            data = text.encode("utf-8")
            n = self._rtt.write(data)
            if n < len(data):
                self.log.emit(
                    f"RTT: sent {n}/{len(data)} bytes -- the down-buffer is "
                    "full; the target is not draining it")
            else:
                self.log.emit(f"RTT: sent {n} byte(s)")
        self._guard("RTT send", run)
