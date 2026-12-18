# SPDX-License-Identifier: BSD-3-Clause
"""GUI controller tests against the in-process mock DTM (no display, no hardware).

Exercises the worker-side logic (:class:`DebugController`) directly: signals are
connected in the test thread, so emissions are synchronous and observable without
an event loop. Skips cleanly where PySide6 is not installed (the ``[gui]`` extra).
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from arvern_debug.gui.controller import DebugController  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolate_gui_settings():
    """The GUIs persist link config via QSettings; clear it around each test so
    defaults are deterministic and don't depend on a developer's saved state."""
    from PySide6.QtCore import QSettings
    for app in ("minidebug", "gdbserver"):
        QSettings("aRVern", app).clear()
    yield
    for app in ("minidebug", "gdbserver"):
        QSettings("aRVern", app).clear()


def _record(controller):
    """Attach collectors to every controller signal; return the event list."""
    events = []
    controller.connected.connect(lambda info: events.append(("connected", info)))
    controller.disconnected.connect(lambda: events.append(("disconnected", None)))
    controller.hart_state.connect(lambda h: events.append(("hart", h)))
    controller.registers.connect(lambda r: events.append(("regs", r)))
    controller.memory.connect(lambda a, d: events.append(("memory", (a, d))))
    controller.variables.connect(lambda v: events.append(("variables", v)))
    controller.halt_cause.connect(lambda c: events.append(("halt_cause", c)))
    controller.error.connect(lambda m: events.append(("error", m)))
    return events


def test_connect_halt_and_write_register(qapp):
    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)
    c.do_halt()
    c.do_write_reg(5, 0xCAFEF00D)

    assert any(k == "connected" and v["dm_version"] == 3 for k, v in ev)
    assert ("hart", True) in ev
    regs = [v for k, v in ev if k == "regs"][-1]
    assert regs["x5"] == 0xCAFEF00D
    assert not any(k == "error" for k, v in ev)


def test_connect_uart_adapter_routes_to_open_uart(qapp, monkeypatch):
    # The "UART (USB-ISS)" picker selection reaches the controller as
    # adapter="usb-iss" and must be forwarded to Target.open_uart(adapter=...).
    from arvern_debug.gui import controller as ctrl_mod
    from arvern_debug.target import Target
    seen = {}

    def fake_open_uart(port, baud=115200, adapter="auto", log=None, **kw):
        seen["adapter"] = adapter
        return Target.open_mock()          # a real mock so the connect flow completes

    monkeypatch.setattr(ctrl_mod.Target, "open_uart", staticmethod(fake_open_uart))
    c = DebugController()
    ev = _record(c)
    c.do_connect("/dev/fake", 115200, transport="uart", adapter="usb-iss")
    assert seen["adapter"] == "usb-iss"
    assert any(k == "connected" for k, v in ev)
    assert not any(k == "error" for k, v in ev)


def test_actions_require_connection(qapp):
    c = DebugController()
    ev = _record(c)
    c.do_halt()  # never connected
    assert [k for k, v in ev] == ["error"]
    assert "not connected" in ev[0][1]


def test_disconnect_clears_target(qapp):
    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)
    assert c.connected_ok
    c.do_disconnect()
    assert not c.connected_ok
    assert ("disconnected", None) in ev


def test_read_registers_only_when_halted(qapp):
    # A running hart cannot serve abstract register reads -> surfaces as an error,
    # not a crash; the worker stays alive.
    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)          # mock powers on running
    ev.clear()
    c.do_read_regs()
    assert any(k == "error" for k, v in ev)


def test_memory_write_read_roundtrip(qapp):
    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)
    c.do_halt()
    ev.clear()
    payload = bytes([0xDE, 0xAD, 0xBE, 0xEF, 0x55])
    c.do_write_mem(0x20000000, payload)
    c.do_read_mem(0x20000000, len(payload))
    mem = [v for k, v in ev if k == "memory"][-1]
    assert mem == (0x20000000, payload)
    assert not any(k == "error" for k, v in ev)


def test_read_vars_decodes_and_caps(qapp):
    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)
    c.do_halt()
    c.do_write_mem(0x20000000, bytes([0x11, 0x22, 0x33, 0x44]))   # LE scalar
    c.do_write_mem(0x20000010, bytes(range(16)))                  # 16-byte aggregate
    ev.clear()

    # a scalar (size 4), an aggregate (size 16 -> capped at 8B), and a size-0 symbol
    c.do_read_vars([(0x20000000, 4), (0x20000010, 16), (0x20000020, 0)])
    out = [v for k, v in ev if k == "variables"][-1]
    assert out[0x20000000] == 0x44332211                    # little-endian decode
    assert out[0x20000010] == 0x0706050403020100            # only first 8 bytes read
    assert out[0x20000020] is None                          # nothing to read
    assert not any(k == "error" for k, v in ev)             # never aborts the sweep


def test_halt_cause_emitted_on_halt(qapp):
    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)
    c.do_halt()
    hc = [v for k, v in ev if k == "halt_cause"]
    assert hc and hc[-1]["cause"] == 3          # haltreq (mock models dcsr.cause)
    assert "pc" in hc[-1]


def test_halt_cause_hit0_identifies_exact_watchpoint(qapp):
    from arvern_debug.dm import MCONTROL6_HIT0
    from arvern_debug.mock import MockDm
    from arvern_debug.target import Target

    t = Target.open_mock(MockDm(trigger_count=2))      # a mock WITH triggers
    t.halt()
    c = DebugController()
    c._target = t
    c._trigger_count = 2
    ev = _record(c)
    c.do_toggle_watchpoint(0x20000040, 1)              # row (break off)
    c.do_set_watchpoint_mode(0x20000040, "rw")         # -> one trigger
    c.do_toggle_watchpoint(0x20000080, 1)              # row (break off)
    c.do_set_watchpoint_mode(0x20000080, "rw")         # -> the other trigger
    idx = c._watchpoints[0x20000080][0]                 # value is (idx, access)

    # simulate THAT watchpoint firing: set its hit0 and dcsr.cause=2 (trigger)
    dm = t.dm
    dm.write_csr(0x7A0, idx)
    dm.write_csr(0x7A1, dm.read_csr(0x7A1) | MCONTROL6_HIT0)
    dm.write_csr(0x7B0, (dm.read_csr(0x7B0) & ~(0x7 << 6)) | (2 << 6))

    ev.clear()
    c._emit_halt_cause()
    hc = [v for k, v in ev if k == "halt_cause"][-1]
    assert hc["cause"] == 2
    assert hc["wp_addr"] == 0x20000080                 # exact one, not the other
    # hit0 was cleared as it was read (so a stale hit can't mislead next time)
    assert dm.check_and_clear_trigger_hit0(idx) is False


def test_halt_cause_wp_addr_names_exact_watchpoint(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win._on_watchpoints({0x1000, 0x2000})          # two armed
        win._on_halt_cause({"cause": 2, "pc": 0x50, "wp_addr": 0x2000})
        assert "watchpoint 0x00002000" in win.halt_reason_lbl.text()
        # the exact fired row is highlighted (not the other)
        rows = {win.wp_table.item(r, 0).data(0x0100): r
                for r in range(win.wp_table.rowCount())}
        hit = win.wp_table.item(rows[0x2000], 0)
        assert hit.background().style() != 0
    finally:
        win.close()


def test_reset_halt_on_reset_flag(qapp):
    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)
    c.do_reset(True)                    # halt-on-reset
    assert ("hart", True) in ev
    hc = [v for k, v in ev if k == "halt_cause"]
    assert hc and hc[-1]["cause"] == 5   # reset-halt
    ev.clear()
    c.do_reset(False)                   # plain reset -> running
    assert ("hart", False) in ev
    assert not any(k == "error" for k, v in ev)


def test_reset_button_passes_halt_on_reset(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        got = []
        win.sig_reset.connect(lambda h: got.append(h))
        win.halt_on_reset_cb.setChecked(True)
        win._on_reset_clicked()
        win.halt_on_reset_cb.setChecked(False)
        win._on_reset_clicked()
        assert got == [True, False]
    finally:
        win.close()


def test_load_binary_streams_progress_and_verifies(qapp, tmp_path):
    c = DebugController()
    ev = _record(c)
    prog = []
    c.load_progress.connect(lambda d, t, p: prog.append((d, t, p)))
    c.do_connect("mock", 0)          # running; do_load must auto-halt for SBA
    ev.clear()
    payload = bytes((i * 7) & 0xFF for i in range(128))
    fw = tmp_path / "fw.bin"
    fw.write_bytes(payload)

    c.do_load(str(fw), 0x20000000, True, False)

    assert not any(k == "error" for k, v in ev)
    phases = {p for _, _, p in prog}
    assert "write" in phases and "verify" in phases
    assert prog[-1][0] == prog[-1][1]  # progress reaches 100%
    c.do_read_mem(0x20000000, len(payload))
    assert [v for k, v in ev if k == "memory"][-1][1] == payload


def test_read_csrs_tolerates_unsupported(qapp):
    c = DebugController()
    got = {}
    errs = []
    c.csrs.connect(lambda d: got.update(d))
    c.error.connect(lambda m: errs.append(m))
    c.do_connect("mock", 0)
    c.do_halt()
    # 0xC01 (time) is unsupported via abstract access on the mock -> cmderr; the
    # sweep must return None for it AND keep going (cmderr cleared) for 0x342.
    c.do_read_csrs([0x300, 0xC01, 0x342])
    assert got[0x300] == 0          # readable
    assert got[0xC01] is None       # unsupported -> None, not a crash
    assert got[0x342] == 0          # read still works after the failure
    assert not errs                 # per-CSR failures don't surface as errors


def _lay_rtt_block(t, cb=0x80000000, up_ptr=0x80000100, up_size=64,
                   down_ptr=0x80000200, down_size=32):
    """Write a control block into the mock's SRAM, as SEGGER_RTT_Init would."""
    t.write_mem(cb, b"SEGGER RTT".ljust(16, b"\0"))
    t.write_word(cb + 0x10, 1)                 # MaxNumUpBuffers
    t.write_word(cb + 0x14, 1)                 # MaxNumDownBuffers
    for slot, (ptr, size) in enumerate([(up_ptr, up_size), (down_ptr, down_size)]):
        desc = cb + 0x18 + slot * 24
        t.write_word(desc + 0, 0)              # sName
        t.write_word(desc + 4, ptr)
        t.write_word(desc + 8, size)
        t.write_word(desc + 12, 0)             # WrOff
        t.write_word(desc + 16, 0)             # RdOff
        t.write_word(desc + 20, 0)             # Flags
    return cb


def test_rtt_attach_reports_geometry_and_drains_the_up_buffer(qapp):
    c = DebugController()
    status, text = [], []
    c.rtt_status.connect(status.append)
    c.rtt_text.connect(text.append)
    c.do_connect("mock", 0)
    c.do_halt()
    _lay_rtt_block(c._target)
    c.do_resume()                    # RTT's whole point: SBA on a RUNNING hart

    c.do_rtt_attach(0x80000000)
    assert status[-1]["cb"] == 0x80000000
    assert status[-1]["up"] == 1 and status[-1]["can_send"] is True

    # target writes "hi\n" into the up-buffer and advances WrOff
    c._target.write_mem(0x80000100, b"hi\n")
    c._target.write_word(0x80000000 + 0x18 + 12, 3)
    c.do_rtt_poll()
    assert text[-1] == "hi\n"


def test_rtt_poll_always_acks_even_when_idle(qapp):
    """An empty emission is the view's in-flight ack; without it the timer wedges."""
    c = DebugController()
    text = []
    c.rtt_text.connect(text.append)
    c.do_connect("mock", 0)
    c.do_halt()
    _lay_rtt_block(c._target)
    c.do_rtt_attach(0x80000000)
    c.do_rtt_poll()
    assert text == [""]


def test_rtt_send_reaches_the_down_buffer(qapp):
    c = DebugController()
    c.do_connect("mock", 0)
    c.do_halt()
    _lay_rtt_block(c._target)
    c.do_rtt_attach(0x80000000)
    c.do_rtt_send("go\n")
    assert c._target.read_mem(0x80000200, 3) == b"go\n"
    assert c._target.read_word(0x80000000 + 0x18 + 24 + 12) == 3   # down WrOff


def test_rtt_detaches_on_load_because_bss_is_overwritten(qapp, tmp_path):
    """The control block lives in .bss; a load invalidates the cached geometry."""
    c = DebugController()
    status = []
    c.do_connect("mock", 0)
    c.do_halt()
    _lay_rtt_block(c._target)
    c.do_rtt_attach(0x80000000)
    c.rtt_status.connect(status.append)
    img = tmp_path / "x.bin"
    img.write_bytes(b"\x00" * 16)
    c.do_load(str(img), 0x20000000, False, False)
    assert status[-1] is None
    assert c._rtt is None


def test_rtt_detaches_on_disconnect(qapp):
    c = DebugController()
    status = []
    c.do_connect("mock", 0)
    c.do_halt()
    _lay_rtt_block(c._target)
    c.do_rtt_attach(0x80000000)
    c.rtt_status.connect(status.append)
    c.do_disconnect()
    assert status[-1] is None
    assert c._rtt is None


def test_rtt_attach_on_uninitialised_block_explains_why(qapp):
    """Loaded-but-not-run is the common mistake; the message must say so."""
    c = DebugController()
    errs = []
    c.error.connect(errs.append)
    c.do_connect("mock", 0)
    c.do_halt()
    c.do_rtt_attach(0x80000000)          # nothing laid down: all zeros
    assert errs and "no RTT signature" in errs[-1]


def test_coreinfo_copy_text_is_complete_and_plain(qapp):
    """The Copy button's payload must be pasteable and self-contained."""
    from arvern_debug.gui.mainwindow import MainWindow, _coreinfo_text

    info = {"misa": 0x40140016, "mimpid": 0x00010203, "mvendorid": 0,
            "marchid": 0, "mhartid": 0, "dm_version": 3, "triggers": 2}
    win = MainWindow()
    try:
        text = _coreinfo_text(info, win._env_summary())
    finally:
        win.close()

    assert "<" not in text and "&nbsp;" not in text     # plain text, no markup
    assert "arvern-minidebug" in text                   # tool version
    assert "link:" in text                              # how they were connected
    assert "misa = 0x40140016" in text                  # RAW value, not just decoded
    assert "mimpid = 0x00010203" in text
    assert "RV32E, 16 registers" in text                # decoded fields too
    assert "2 Sdtrig trigger(s)" in text
    assert "DM version" in text


def test_coreinfo_copy_omits_a_port_for_jtag(qapp):
    """JTAG selects the FT232H by USB id -- naming a serial port would mislead,
    and the combo's display text carries device noise that pastes badly."""
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win.transport_combo.setCurrentIndex(win.transport_combo.findData("jtag"))
        line = win._env_summary()[1]
        assert "port=" not in line and "tck=" in line
        win.transport_combo.setCurrentIndex(win.transport_combo.findData("uart"))
        line = win._env_summary()[1]
        assert "port=" in line and "baud=" in line
        assert "IOUSBHostDevice" not in line            # display text, not data
    finally:
        win.close()


def test_window_does_not_grow_when_connecting(qapp):
    """Connecting must not enlarge the window.

    Regression: three widgets in the connection row changed text on connect --
    "Connect"->"Disconnect", "not connected"->"connected · DM v3", and the hart
    badge appearing from hidden. Each grew the row's minimum, so Qt enlarged the
    whole window to satisfy it, which reads as the window resizing itself every
    time you press Connect. The fix reserves each widget's widest text up front.
    """
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win.show()
        qapp.processEvents()
        baseline = win.minimumSizeHint()

        def hint():
            qapp.processEvents()
            return win.minimumSizeHint()

        win._on_connected({"dm_version": 3})
        assert hint() == baseline, "connecting grew the window"
        win._on_hart_state(True)                       # ● HALTED badge appears
        assert hint() == baseline, "the HALTED badge grew the window"
        win._on_hart_state(False)                      # ▶ RUNNING is wider still
        assert hint() == baseline, "the RUNNING badge grew the window"
        win._on_error("connect: connection failed")
        assert hint() == baseline, "the failure message grew the window"
        win._on_disconnected()
        assert hint() == baseline, "disconnecting changed the window size"
    finally:
        win.close()


def test_rtt_and_live_watchpoints_coexist(qapp):
    """The two background pollers must not corrupt each other.

    Both drive the same link from the same worker thread, and SBA is stateful
    (sbaddress0, autoincrement, readondata). If either poller left that state
    dirty, the other would read from the wrong address -- so interleave them and
    check both streams stay correct.
    """
    from arvern_debug.mock import MockDm
    from arvern_debug.target import Target

    t = Target.open_mock(MockDm(trigger_count=2))
    t.halt()
    c = DebugController()
    c._target = t
    c._trigger_count = 2
    errs, texts, vals = [], [], []
    c.error.connect(errs.append)
    c.rtt_text.connect(lambda s: texts.append(s) if s else None)
    c.wp_values.connect(vals.append)

    _lay_rtt_block(t)
    c.do_rtt_attach(0x80000000)
    t.write_word(0x20000040, 0xAABBCCDD)
    c.do_toggle_watchpoint(0x20000040, 4)
    c.do_set_watchpoint_live(0x20000040, True)

    for i in range(4):
        t.write_mem(0x80000100 + i * 4, b"ab%02d" % i)      # target prints
        t.write_word(0x80000000 + 0x18 + 12, (i + 1) * 4)   # ... advances WrOff
        c.do_rtt_poll()
        c.do_poll_watchpoints(quiet=True, all_rows=True)
        t.write_word(0x20000040, 0x11110000 + i)            # ... mutates the cell

    assert "".join(texts) == "ab00ab01ab02ab03"             # no gaps, no reorder
    seen = [v[0x20000040] for v in vals]
    assert seen == [0xAABBCCDD, 0x11110000, 0x11110001, 0x11110002]
    assert not errs


def test_rtt_tab_does_not_wedge_when_the_link_drops(qapp):
    """A dropped link must stop the RTT poll timer.

    Regression: only rtt_status(None) reset the tab. A link that dies without an
    orderly do_disconnect left the timer firing polls at a controller with no
    target -- those bail out of the guard without emitting, so the in-flight ack
    never arrives and the tab stays "attached" forever, polling a dead link.
    """
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win._on_rtt_status({"cb": 0x80000000, "up": 1, "down": 1, "can_send": True})
        assert win._rtt_timer.isActive()
        win._rtt_poll_inflight = True          # a poll was out when it dropped
        win._on_disconnected()
        assert not win._rtt_timer.isActive()
        assert win._rtt_poll_inflight is False
        assert win._rtt_attached is False
        assert win.rtt_status_lbl.text() == "not attached"
    finally:
        win.close()


def test_rtt_poll_error_stops_the_timer_rather_than_ticking_into_a_dead_link(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win._on_rtt_status({"cb": 0x80000000, "up": 1, "down": 1, "can_send": True})
        win._rtt_poll_inflight = True
        win._on_error("RTT poll: link died")
        assert not win._rtt_timer.isActive()
        assert win._rtt_poll_inflight is False
    finally:
        win.close()


def test_code_view_whole_program_highlight_and_search(qapp):
    from arvern_debug.disasm import Insn
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win._prog_insns = [
            Insn(0x20000000, 4, b"\x13\x00\x00\x00", "nop", ""),
            Insn(0x20000004, 4, b"\x33\x05\xb5\x02", "mul", "a0, a0, a1"),
            Insn(0x20000008, 2, b"\x01\x45", "c.li", "a0, 0"),
        ]
        win._rebuild_code()
        assert win.code_list.count() == 3                       # whole program listed
        assert set(win._code_rows) == {0x20000000, 0x20000004, 0x20000008}

        win._pc = 0x20000004
        win._highlight_pc()
        assert win._pc_item is win._code_rows[0x20000004]       # pc row highlighted

        win.code_search.setText("mul")
        win._on_code_search()
        assert win.code_list.currentRow() == 1                  # search jumped to it
    finally:
        win.close()


def test_load_without_dwarf_keeps_code_mode(qapp, tmp_path):
    from arvern_debug.gui.mainwindow import MainWindow
    from tests.test_elf import build_elf32

    elf = tmp_path / "nodwarf.elf"
    elf.write_bytes(build_elf32([(0x20000000, bytes(32), 32)]))
    win = MainWindow()
    try:
        win.code_asm_rb.setChecked(True)
        win._set_code_mode()
        win._on_loaded(str(elf))
        assert win._code_mode == "asm"          # no source info -> mode unchanged
    finally:
        win.close()


def test_load_with_dwarf_auto_switches_to_casm(qapp, tmp_path):
    import shutil
    import subprocess

    gcc = shutil.which("riscv-none-elf-gcc") or shutil.which("riscv64-unknown-elf-gcc")
    if gcc is None:
        pytest.skip("no RISC-V gcc available")
    src = tmp_path / "t.c"
    src.write_text("int f(int a){ return a + 1; }\n")
    elf = tmp_path / "t.elf"
    r = subprocess.run(
        [gcc, "-march=rv32imc", "-mabi=ilp32", "-g", "-O0", "-nostdlib",
         "-ffreestanding", "-Ttext=0x20000000", "-o", str(elf), str(src)],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not elf.exists():
        pytest.skip(f"gcc build failed: {r.stderr[:200]}")

    from arvern_debug.gui.mainwindow import MainWindow
    win = MainWindow()
    try:
        assert win._code_mode == "asm"          # default
        win._on_loaded(str(elf))
        assert win._code_mode == "casm"         # DWARF present -> auto-switched
        assert win.code_casm_rb.isChecked()
    finally:
        win.close()


def test_port_defaults_to_serial_when_detected(qapp, monkeypatch):
    import arvern_debug.gui.mainwindow as mw

    class _FakePort:
        device = "/dev/cu.usbserial-TEST"

    monkeypatch.setattr(mw, "list_serial_ports", lambda usb_only=True: [_FakePort()])
    monkeypatch.setattr(mw, "describe_port", lambda p: "usbserial-TEST")
    win = mw.MainWindow()
    try:
        assert win.port_combo.currentData() == "/dev/cu.usbserial-TEST"  # not the mock
    finally:
        win.close()


def test_port_defaults_to_mock_when_no_serial(qapp, monkeypatch):
    import arvern_debug.gui.mainwindow as mw
    from arvern_debug.gui.controller import MOCK_PORT

    monkeypatch.setattr(mw, "list_serial_ports", lambda usb_only=True: [])
    win = mw.MainWindow()
    try:
        assert win.port_combo.currentData() == MOCK_PORT
    finally:
        win.close()


def test_navigate_lists_breakpoints_functions_and_focus(qapp):
    from PySide6.QtCore import Qt
    from arvern_debug.disasm import Insn
    from arvern_debug.gui.mainwindow import MainWindow

    class _Syms:
        def __bool__(self): return True
        def label(self, a): return "main" if a == 0x20000000 else None
        def resolve(self, a): return "main+0x4" if a == 0x20000004 else "main"
        def functions(self): return [(0x20000000, 8, "main")]

    win = MainWindow()
    try:
        win._prog_insns = [Insn(0x20000000, 4, b"\x13\x00\x00\x00", "nop", ""),
                           Insn(0x20000004, 4, b"\x33\x05\xb5\x02", "mul", "a0, a0, a1")]
        win._symbols = _Syms()
        win._rebuild_code()
        win._refresh_nav_functions()
        assert win.nav_fn_list.count() == 1
        assert win.nav_fn_list.item(0).data(Qt.UserRole) == 0x20000000

        win._on_breakpoints({0x20000004})
        assert win.nav_bp_list.count() == 1
        assert "main+0x4" in win.nav_bp_list.item(0).text()

        # clicking a nav entry focuses the code view on that address
        win._on_nav_clicked(win.nav_bp_list.item(0))
        assert win.code_list.currentItem() is win._code_rows[0x20000004]
    finally:
        win.close()


def test_variable_picker_populate_filter_and_aim(qapp):
    """The ELF panel is a name-only picker: it answers "what exists", and hands a
    symbol to the watch list. Values/live/break belong to the watch list alone."""
    from arvern_debug.gui.mainwindow import MainWindow

    class _Vars:
        def __bool__(self): return True
        def __len__(self): return 3
        def variables(self):
            return [(0x20000000, 4, "g_counter"),
                    (0x20000010, 32, "g_buf"),
                    (0x20000030, 0, "g_marker")]
        def resolve(self, a): return None

    win = MainWindow()
    try:
        win._variables = _Vars()
        win._refresh_var_list()
        assert win.var_list.count() == 3
        assert win.var_list.item(0).text() == "g_counter"      # name only
        assert "0x20000000" in win.var_list.item(0).toolTip()  # addr lives in the tooltip

        win.var_filter.setText("buf")
        assert win.var_list.count() == 1
        assert win.var_list.item(0).text() == "g_buf"
        win.var_filter.setText("")

        # selecting aims Addr/Len, so the shared Read/Write/Watch act on the symbol
        win.var_list.setCurrentRow(0)
        assert win.mem_addr_edit.text() == "0x20000000"
        assert win.mem_len_spin.value() == 4
    finally:
        win.close()


def test_halt_cause_identifies_watchpoint_breakpoint_and_ebreak(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        # single active watchpoint -> named exactly and its row highlighted
        win._on_watchpoints({0x20000100})
        win._on_halt_cause({"cause": 2, "pc": 0x20000050})
        assert "watchpoint 0x20000100" in win.halt_reason_lbl.text()
        assert win.wp_table.item(0, 0).background().style() != 0   # highlighted

        # a trigger halt whose pc is a known breakpoint reads as a breakpoint
        win._breakpoints = {0x20000050}
        win._on_halt_cause({"cause": 2, "pc": 0x20000050})
        assert "breakpoint @ 0x20000050" in win.halt_reason_lbl.text()

        # ebreak (cause 1) not in the breakpoint set == firmware ebreak
        win._breakpoints = set()
        win._on_halt_cause({"cause": 1, "pc": 0x20000070})
        assert "firmware ebreak" in win.halt_reason_lbl.text()

        # simple causes
        win._on_halt_cause({"cause": 3, "pc": 0})
        assert "halt request" in win.halt_reason_lbl.text()
        win._on_halt_cause({"cause": 4, "pc": 0})
        assert "single-step" in win.halt_reason_lbl.text()
    finally:
        win.close()


def test_high_address_survives_signals_and_display(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        # An address with bit 31 set (FPGA data at 0x80000000+) must NOT wrap to a
        # signed-negative int through Qt signals (a Qt `int` is 32-bit signed).
        got = []
        win.sig_toggle_watchpoint.connect(lambda a, s, acc: got.append((a, s, acc)))
        win.sig_toggle_watchpoint.emit(0x80000034, 4, "rw")
        assert got == [(0x80000034, 4, "rw")]     # full unsigned value preserved
        # and it formats as 0x80000034, not the old 0x-7fffffcc
        win._on_watchpoints({0x80000034})
        assert win.wp_table.item(0, 0).text() == "0x80000034"
        # the memory hexdump address column is likewise correct at 0x80000000+
        win._on_memory(0x80000000, bytes(4))
        assert "80000000" in win.mem_view.toPlainText()
    finally:
        win.close()


def test_step_off_data_watchpoint(qapp):
    from arvern_debug.mock import MockDm
    from arvern_debug.target import Target

    t = Target.open_mock(MockDm(trigger_count=2))
    t.halt()
    c = DebugController()
    c._target = t
    c._trigger_count = 2
    c.do_toggle_watchpoint(0x20000040, 4, "w")
    c.do_set_watchpoint_mode(0x20000040, "w")          # arm it
    idx = c._watchpoints[0x20000040][0]
    armed = t.dm.read_trigger_tdata1(idx)
    assert armed != 0

    dm = t.dm
    set_cause = lambda n: dm.write_csr(0x7B0, (dm.read_csr(0x7B0) & ~(0x7 << 6)) | (n << 6))

    # a data-watchpoint halt (cause=2, pc not a code bp): step off, wp re-armed
    set_cause(2)
    assert c._step_off_trigger() is True
    assert t.dm.read_trigger_tdata1(idx) == armed          # restored (tdata2 kept)

    # a manual halt (cause=3) must NOT step-off the watchpoint
    set_cause(3)
    assert c._step_off_trigger() is False


def test_disable_and_reenable_watchpoint(qapp):
    from arvern_debug.mock import MockDm
    from arvern_debug.target import Target

    t = Target.open_mock(MockDm(trigger_count=2))
    t.halt()
    c = DebugController()
    c._target = t
    c._trigger_count = 2
    seen = []
    c.watchpoints.connect(lambda d: seen.append(d))

    c.do_toggle_watchpoint(0x20000040, 4, "w")
    c.do_set_watchpoint_mode(0x20000040, "w")          # arm it
    idx = c._watchpoints[0x20000040][0]
    armed_t1 = t.dm.read_trigger_tdata1(idx)
    armed_t2 = t.dm.read_trigger_tdata2(idx)

    # break off: entry kept but marked disabled, and the trigger is freed (tdata1=0)
    c.do_set_watchpoint_mode(0x20000040, "off")
    assert 0x20000040 not in c._watchpoints                 # no trigger held
    assert 0x20000040 in c._disabled_watchpoints
    wp = seen[-1][0x20000040]
    assert (wp["access"], wp["enabled"]) == ("w", False)
    t.dm.write_csr(0x7A0, idx)
    assert t.dm.read_csr(0x7A1) & 0x0FFFFFFF == 0            # disarmed (type WARL)
    # the freed trigger is now allocatable
    assert c._free_trigger() == idx

    # re-arm: restored to the same match config (tdata1/tdata2)
    c.do_set_watchpoint_mode(0x20000040, "w")
    assert 0x20000040 in c._watchpoints
    ridx = c._watchpoints[0x20000040][0]
    assert t.dm.read_trigger_tdata1(ridx) == armed_t1
    assert t.dm.read_trigger_tdata2(ridx) == armed_t2
    wp = seen[-1][0x20000040]
    assert (wp["access"], wp["enabled"]) == ("w", True)


def test_change_existing_watchpoint_access(qapp):
    from arvern_debug.dm import MCONTROL6_ACCESS_WP_W
    from arvern_debug.mock import MockDm
    from arvern_debug.target import Target

    t = Target.open_mock(MockDm(trigger_count=2))
    t.halt()
    c = DebugController()
    c._target = t
    c._trigger_count = 2
    seen = []
    c.watchpoints.connect(lambda d: seen.append(d))
    c.do_toggle_watchpoint(0x20000040, 1, "rw")
    c.do_set_watchpoint_mode(0x20000040, "rw")         # start read+write
    wp = seen[-1][0x20000040]
    assert (wp["access"], wp["enabled"]) == ("rw", True)

    # change it to write-only in place -> trigger reprogrammed, tdata2 preserved
    c.do_set_watchpoint_mode(0x20000040, "w")
    wp = seen[-1][0x20000040]
    assert (wp["access"], wp["enabled"]) == ("w", True)
    idx = c._watchpoints[0x20000040][0]
    t.dm.write_csr(0x7A0, idx)
    assert t.dm.read_csr(0x7A1) & 0x3 == MCONTROL6_ACCESS_WP_W & 0x3   # store-only bits
    assert t.dm.read_csr(0x7A2) == 0x20000040                          # address unchanged


def test_watch_table_columns_show_mode_and_live(qapp):
    """Break mode and live are columns, not menu entries: a row states both at a
    glance, and a disabled row still shows which access it would break on."""
    from arvern_debug.gui.mainwindow import (
        MainWindow, WP_ADDR, WP_SIZE, WP_BREAK, WP_LIVE)
    from PySide6.QtCore import Qt

    win = MainWindow()
    try:
        win._on_watchpoints({
            0x20000040: {"access": "w", "enabled": True, "size": 4, "live": True},
            0x20000080: {"access": "r", "enabled": False, "size": 1, "live": False},
        })
        assert win.wp_table.rowCount() == 2
        by_addr = {win.wp_table.item(r, WP_ADDR).data(Qt.UserRole): r
                   for r in range(win.wp_table.rowCount())}

        armed = by_addr[0x20000040]
        assert win.wp_table.cellWidget(armed, WP_BREAK).currentData() == "w"
        assert win.wp_table.item(armed, WP_LIVE).checkState() == Qt.Checked
        assert win.wp_table.item(armed, WP_SIZE).text() == "4"

        off = by_addr[0x20000080]
        assert win.wp_table.cellWidget(off, WP_BREAK).currentData() == "off"
        assert win.wp_table.item(off, WP_LIVE).checkState() == Qt.Unchecked
        assert win.wp_table.item(off, WP_SIZE).text() == "1"   # size drives value width
    finally:
        win.close()


def test_watch_value_column_fits_wide_variable(qapp):
    from arvern_debug.gui.mainwindow import MainWindow, WP_VALUE

    win = MainWindow()
    try:
        def row(size):
            return {"access": "rw", "enabled": False, "size": size, "live": True}

        t = win.wp_table
        before = t.columnWidth(WP_VALUE)
        win._on_watchpoints({0x20000040: row(4)})
        assert t.columnWidth(WP_VALUE) == before       # a word fits already
        win._on_watchpoints({0x20000040: row(4), 0x20000080: row(12)})
        need = t.fontMetrics().horizontalAdvance("0x" + "0" * 16)
        assert t.columnWidth(WP_VALUE) > need
        # a poll reads 8 bytes at most: no zeros for the 4 that were not read
        win._on_wp_values({0x20000080: 0x1122})
        assert t.item(1, WP_VALUE).text() == "0x0000000000001122"

        t.setColumnWidth(WP_VALUE, 100)                # the user's own width is kept
        win._on_watchpoints({0x20000080: row(12)})
        assert t.columnWidth(WP_VALUE) == 100

        win._on_watchpoints({0x20000100: row(16384)})  # a big array is capped
        assert t.columnWidth(WP_VALUE) < 2 * need
    finally:
        win.close()


def test_watch_table_remove_button_removes(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win._on_watchpoints({0x20000100})
        seen = []
        win.sig_toggle_watchpoint.connect(lambda a, *_: seen.append(a))
        win.wp_table.setCurrentCell(0, 0)
        win._on_wp_remove_clicked()
        assert seen == [0x20000100]      # toggling an active watchpoint removes it
    finally:
        win.close()


def test_watch_buttons_disabled_without_hw_triggers(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win._connected = True
        win._halted = True
        win._coreinfo = {"triggers": 0}          # core has no Sdtrig unit
        win._update_enabled()
        assert not win.mem_watch_btn.isEnabled()
        win._coreinfo = {"triggers": 2}
        win._update_enabled()
        assert win.mem_watch_btn.isEnabled()
    finally:
        win.close()


def test_mainwindow_preload_selects_load_tab(qapp):
    from arvern_debug.gui.mainwindow import MainWindow
    win = MainWindow(image="/tmp/fw.elf", baud=500000)
    try:
        assert win.load_file_edit.text() == "/tmp/fw.elf"
        assert win.baud_combo.currentText() == "500000"
        assert win._right_tabs.currentWidget() is win._load_tab
    finally:
        win.close()


def test_read_coreinfo_and_trigger_probe(qapp):
    from arvern_debug.mock import MockDm
    from arvern_debug.target import Target

    mock = MockDm(trigger_count=2, misa=0x40001104)   # RV32 with I, M, C
    t = Target.open_mock(mock)
    t.halt()
    c = DebugController()
    c._target = t
    got = []
    c.coreinfo.connect(lambda d: got.append(d))
    c.do_read_coreinfo()
    info = got[-1]
    assert info["misa"] == 0x40001104
    assert info["triggers"] == 2          # probe walked tselect/tinfo correctly
    assert info["dm_version"] == 3


def test_pc_first_row_and_editable(qapp):
    from arvern_debug.gui.mainwindow import MainWindow, _REG_ROWS

    assert _REG_ROWS[0] == "pc"                          # pc is the first row
    win = MainWindow()
    try:
        assert win.reg_table.item(0, 0).text() == "pc"
        win._connected = True
        win._halted = True
        win._on_registers({**{f"x{i}": 0 for i in range(32)}, "pc": 0x20000000})

        # editing the pc cell writes dpc (sig_write_pc), not a GPR
        pcs = []
        win.sig_write_pc.connect(lambda v: pcs.append(v))
        win.reg_table.item(0, 1).setText("0x20000100")
        assert pcs == [0x20000100]

        # a GPR edit still routes to sig_write_reg with the correct x-index
        regs = []
        win.sig_write_reg.connect(lambda n, v: regs.append((n, v)))
        win.reg_table.item(_REG_ROWS.index("x5"), 1).setText("0xcafef00d")
        assert regs == [(5, 0xCAFEF00D)]
    finally:
        win.close()


def test_coreinfo_hides_rv32e_upper_registers(qapp):
    from arvern_debug.gui.mainwindow import MainWindow, _coreinfo_text

    from arvern_debug.gui.mainwindow import _REG_ROWS
    row = lambda n: _REG_ROWS.index(f"x{n}")   # pc is row 0, so x<n> sits at n+1
    win = MainWindow()
    try:
        win._on_coreinfo({"misa": (1 << 30) | (1 << 4) | (1 << 2)})  # RV32E + C
        assert win.reg_table.isRowHidden(row(16)) and win.reg_table.isRowHidden(row(31))
        assert not win.reg_table.isRowHidden(row(15))
        assert not win.reg_table.isRowHidden(0)                      # pc always shown
        win._on_coreinfo({"misa": (1 << 30) | (1 << 8)})             # RV32I
        assert not win.reg_table.isRowHidden(row(16))
        assert not win.reg_table.isRowHidden(row(31))
    finally:
        win.close()
    txt = _coreinfo_text({"misa": (1 << 30) | (1 << 8), "mimpid": 0x12345678,
                          "dm_version": 3, "triggers": 2})
    assert "RV32" in txt and "0x12345678" in txt and "2 Sdtrig" in txt


def test_hexdump_word_widths():
    from arvern_debug.gui.mainwindow import _hexdump

    data = bytes.fromhex("deadbeef01020304")
    # 8-bit: byte-per-cell
    assert _hexdump(0x1000, data, 1).split("  ")[1].startswith("de ad be ef 01 02 03 04")
    # 16-bit / 32-bit: little-endian word grouping (RISC-V byte order)
    assert _hexdump(0x1000, data, 2).split("  ")[1].startswith("adde efbe 0201 0403")
    assert _hexdump(0x1000, data, 4).split("  ")[1].startswith("efbeadde 04030201")


def test_mem_width_rerenders_without_reread(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win._on_memory(0x1000, bytes.fromhex("deadbeef"))
        assert "de ad be ef" in win.mem_view.toPlainText()   # default 8-bit
        win.mem_w32_rb.setChecked(True)
        win.mem_width_group.idClicked.emit(4)                 # switch, no re-read
        assert "efbeadde" in win.mem_view.toPlainText()
    finally:
        win.close()


def test_breakpoint_hw_then_sw_fallback(qapp):
    from arvern_debug.dm import EBREAK_BYTES
    from arvern_debug.mock import MockDm
    from arvern_debug.target import Target

    t = Target.open_mock(MockDm(trigger_count=2))
    t.halt()
    t.write_mem(0x20000030, bytes.fromhex("13000000"))   # a 32-bit nop at the 3rd bp
    c = DebugController()
    c._target = t
    c._trigger_count = 2
    bps = []
    errs = []
    c.breakpoints.connect(lambda s: bps.append(set(s)))
    c.error.connect(lambda m: errs.append(m))

    c.do_toggle_breakpoint(0x20000010)   # HW trigger 0
    c.do_toggle_breakpoint(0x20000020)   # HW trigger 1
    c.do_toggle_breakpoint(0x20000030)   # no free trigger -> software ebreak
    assert not errs
    assert bps[-1] == {0x20000010, 0x20000020, 0x20000030}
    assert c._breakpoints[0x20000030][0] == "sw"
    assert t.read_mem(0x20000030, 4) == EBREAK_BYTES       # ebreak injected
    # clearing the SW breakpoint restores the original instruction
    c.do_toggle_breakpoint(0x20000030)
    assert t.read_mem(0x20000030, 4) == bytes.fromhex("13000000")
    assert 0x20000030 not in c._breakpoints


def test_watchpoint_toggle_shares_trigger_budget(qapp):
    from arvern_debug.dm import MCONTROL6_ACCESS_WP
    from arvern_debug.mock import MockDm
    from arvern_debug.target import Target

    t = Target.open_mock(MockDm(trigger_count=2))
    t.halt()
    c = DebugController()
    c._target = t
    c._trigger_count = 2
    wps = []
    c.watchpoints.connect(lambda s: wps.append(set(s)))

    c.do_toggle_watchpoint(0x80000010)        # row (break off)
    c.do_set_watchpoint_mode(0x80000010, "rw")  # trigger 0
    assert wps[-1] == {0x80000010}
    t.dm.write_csr(0x7A0, 0)
    assert t.dm.read_csr(0x7A1) == MCONTROL6_ACCESS_WP
    # the watchpoint consumed a trigger -> a 2nd breakpoint falls back to SW
    c.do_toggle_breakpoint(0x20000010)        # trigger 1
    t.write_mem(0x20000020, bytes.fromhex("13000000"))
    c.do_toggle_breakpoint(0x20000020)        # no free trigger -> SW
    assert c._breakpoints[0x20000020][0] == "sw"
    c.do_toggle_watchpoint(0x80000010)        # clear the watchpoint
    assert wps[-1] == set()


def test_run_to_cursor_arms_temp_breakpoint(qapp):
    from arvern_debug.mock import MockDm
    from arvern_debug.target import Target

    t = Target.open_mock(MockDm(trigger_count=2))
    t.halt()
    c = DebugController()
    c._target = t
    c._trigger_count = 2
    bps = []
    errs = []
    c.breakpoints.connect(lambda s: bps.append(set(s)))
    c.error.connect(lambda m: errs.append(m))

    c.do_run_to(0x20000200)
    assert bps[-1] == {0x20000200}         # temporary breakpoint armed
    assert 0x20000200 in c._temp_bps
    assert not errs


def test_resume_steps_over_breakpoint_at_pc(qapp):
    from arvern_debug.dm import MCONTROL6_EXEC_BP
    from arvern_debug.mock import MockDm
    from arvern_debug.target import Target

    t = Target.open_mock(MockDm(trigger_count=2))
    t.halt()
    t.write_csr(0x7B1, 0x20000100)          # dpc = current pc
    c = DebugController()
    c._target = t
    c._trigger_count = 2
    errs = []
    c.error.connect(lambda m: errs.append(m))
    c.do_toggle_breakpoint(0x20000100)      # breakpoint right on the pc

    # step-over disables/steps/re-enables the trigger (checked while halted)
    assert c._step_off_trigger() is True
    t.dm.write_csr(0x7A0, 0)
    assert t.dm.read_csr(0x7A1) == MCONTROL6_EXEC_BP   # left re-armed
    # a full resume from the breakpoint must not time out / error
    c.do_resume()
    assert not errs


def test_read_code_emits_bytes(qapp):
    c = DebugController()
    got = []
    c.code.connect(lambda a, d: got.append((a, d)))
    c.error.connect(lambda m: got.append(("error", m)))
    c.do_connect("mock", 0)
    c.do_halt()
    c.do_write_mem(0x20000000, bytes.fromhex("13000000"))  # a nop
    got.clear()
    c.do_read_code(0x20000000, 4)
    assert got[0][0] == 0x20000000
    assert got[0][1][:4] == bytes.fromhex("13000000")


def test_load_elf_places_segment(qapp, tmp_path):
    from tests.test_elf import build_elf32

    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)
    ev.clear()
    seg = bytes(range(64))
    elf = build_elf32([(0x20000000, seg, len(seg))])
    fw = tmp_path / "fw.elf"
    fw.write_bytes(elf)

    c.do_load(str(fw), 0, True, False)   # addr ignored for ELF

    assert not any(k == "error" for k, v in ev)
    c.do_read_mem(0x20000000, 64)
    assert [v for k, v in ev if k == "memory"][-1][1] == seg


@pytest.mark.parametrize("run_after", [False, True])
def test_load_elf_starts_at_entry_point(qapp, tmp_path, run_after):
    # A RAM-linked ELF on a board that resets into a boot ROM: the hart must be
    # left at e_entry, not at the reset vector.
    from tests.test_elf import build_elf32

    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)
    seg = bytes(range(64))
    fw = tmp_path / "fw.elf"
    fw.write_bytes(build_elf32([(0x40000000, seg, len(seg))], entry=0x40000000))

    c.do_load(str(fw), 0, True, run_after)

    assert not any(k == "error" for k, v in ev)
    assert c._target.is_halted() is not run_after
    if run_after:
        c.do_halt()
    assert c._target.pc() == 0x40000000


def test_resume_does_not_rewrite_watched_values(qapp):
    """Recolouring rows must not look like a user edit.

    QTableWidget.itemChanged fires on ANY role change -- background included --
    so highlighting (or un-highlighting) the fired watchpoint on resume once made
    every Value cell write itself back to memory. Silent, unbidden writes to
    whatever you happened to be watching.
    """
    from arvern_debug.gui.mainwindow import MainWindow, WP_VALUE
    from PySide6.QtCore import Qt

    win = MainWindow()
    try:
        win._connected = True
        win._halted = True
        writes = []
        win.sig_write_mem.connect(lambda a, d: writes.append((a, d)))
        win._on_watchpoints({
            0x20000040: {"access": "w", "enabled": True, "size": 4, "live": True},
            0x20000080: {"access": "r", "enabled": False, "size": 4, "live": True},
        })
        win._on_wp_values({0x20000040: 0x1234, 0x20000080: 0xabcd})
        assert writes == []

        win._highlight_fired_watchpoint(0x20000040)   # a watchpoint fired
        win._highlight_fired_watchpoint(None)         # ... and on resume, cleared
        assert writes == [], f"resume wrote memory unbidden: {writes}"

        # a real edit still writes
        win.wp_table.item(0, WP_VALUE).setText("0x2a")
        assert len(writes) == 1
    finally:
        win.close()


def test_connect_i2c_ft232h_routes_adapter_to_open_i2c(qapp, monkeypatch):
    # The "I2C (FT232H)" picker item reaches the controller as transport="i2c",
    # adapter="ft232h" and must open the FT232H bridge, not the USB-ISS default.
    from arvern_debug.gui import controller as ctrl_mod
    from arvern_debug.target import Target
    seen = {}

    def fake_open_i2c(port, target_addr=0x30, adapter="usb-iss", **kw):
        seen.update(port=port, adapter=adapter, addr=target_addr)
        return Target.open_mock()

    monkeypatch.setattr(ctrl_mod.Target, "open_i2c", staticmethod(fake_open_i2c))
    c = DebugController()
    ev = _record(c)
    c.do_connect("", 0, transport="i2c", i2c_addr=0x31, adapter="ft232h")
    assert seen == {"port": "", "adapter": "ft232h", "addr": 0x31}
    assert any(k == "connected" for k, v in ev)
    assert not any(k == "error" for k, v in ev)


def test_minidebug_i2c_ft232h_item_emits_ft232h_and_no_port(qapp):
    # Selecting "I2C (FT232H)" with the port box on 'mock' (what it shows when no
    # serial port exists, e.g. an FT232H claimed by WinUSB) must ask for the
    # FT232H -- never silently connect the mock.
    from arvern_debug.gui.controller import MOCK_PORT
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        emitted = []
        win.sig_connect.disconnect()                    # keep the worker out of it
        win.sig_connect.connect(lambda *a: emitted.append(a))
        win.transport_combo.setCurrentIndex(win.transport_combo.findData("i2c-ft232h"))
        win.port_combo.setCurrentIndex(win.port_combo.findData(MOCK_PORT))
        assert win.i2c_speed_combo.isVisibleTo(win) and not win.baud_combo.isVisibleTo(win)
        win._on_connect_clicked()
        port, _baud, transport, _addr, _speed, adapter, _tck = emitted[-1]
        assert (port, transport, adapter) == ("", "i2c", "ft232h")
    finally:
        win.close()


def test_minidebug_flags_preselect_i2c_ft232h(qapp):
    from arvern_debug.gui.links import link_key
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow(transport=link_key("i2c", "ft232h"))
    try:
        assert win.transport_combo.currentData() == "i2c-ft232h"
        assert win.transport_combo.currentText() == "I2C (FT232H)"
    finally:
        win.close()


def test_minidebug_typed_ftdi_url_reaches_the_ft232h_link(qapp):
    # A pyftdi URL typed into the port box picks one FT232H among several; the
    # still-selected list item must not override it.
    from arvern_debug.gui.controller import MOCK_PORT
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        emitted = []
        win.sig_connect.disconnect()
        win.sig_connect.connect(lambda *a: emitted.append(a))
        win.transport_combo.setCurrentIndex(win.transport_combo.findData("i2c-ft232h"))
        win.port_combo.setCurrentIndex(win.port_combo.findData(MOCK_PORT))
        win.port_combo.setEditText("ftdi://ftdi:232h:FT1/1")
        win._on_connect_clicked()
        assert emitted[-1][0] == "ftdi://ftdi:232h:FT1/1"
    finally:
        win.close()


def test_minidebug_port_auto_keeps_the_detected_selection(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow(port="auto")
    try:
        assert win.port_combo.currentText() != "auto"
    finally:
        win.close()


def test_coreinfo_names_ids_and_shows_jtag_idcode():
    from arvern_debug.gui.mainwindow import _coreinfo_text, _coreinfo_html

    info = {"misa": 0x40140016, "mvendorid": 0x8FB, "marchid": 0x36,
            "mhartid": 0, "dm_version": 3, "triggers": 2, "idcode": 0x080001F7}
    txt = _coreinfo_text(info)
    assert "0x000008fb (Arvern Silicon)" in txt
    assert "0x00000036 (aRVern)" in txt
    assert "JTAG IDCODE" in txt and "0x080001f7 (Arvern Silicon)" in txt
    assert "0x080001f7 (Arvern Silicon)" in _coreinfo_html(info)
    del info["idcode"]                                   # UART / I2C link
    assert "IDCODE" not in _coreinfo_text(info)


def test_csr_table_hides_absent_and_unbuilt_rows(qapp):
    from arvern_debug.csr import CSRS
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        vals = {a: 0 for a, _ in CSRS}
        vals[0xFFF] = 0x04400246                 # DE0-Nano-SoC: PMP 4, Zihpm 0
        for a in (0xB00, 0xB80, 0xB02, 0xB82, 0x320):
            vals[a] = None                       # Zicntr off: counters absent
        win._on_csrs(vals)
        hidden = lambda a: win.csr_table.isRowHidden(win._csr_row[a])
        assert not hidden(0x3B3) and hidden(0x3B4)        # pmpaddr3 shown, 4 not
        assert not hidden(0x3A0) and hidden(0x3A1)
        assert hidden(0xB00) and hidden(0xB03)
        counters_head = win._csr_sections[3][0]
        assert win.csr_table.isRowHidden(counters_head)   # whole section empty
        assert not hidden(0x744) and not hidden(0x310)
        assert win.csr_table.item(win._csr_row[0x7FF], 2).text() == "0x00000000"
        # a write's read-back updates one row and leaves visibility alone
        win._on_csrs({0x7FF: 0x7})
        assert win.csr_table.item(win._csr_row[0x7FF], 3).text().startswith("irqkill_muldiv")
        assert hidden(0x3B4)
        win._clear_csrs()
        assert not hidden(0x3B4)
        assert win.csr_table.item(win._csr_row[0x7FF], 2).text() == "--------"
    finally:
        win.close()


def test_csr_table_edit_emits_write_and_rejects_garbage(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        writes, logs = [], []
        win.sig_write_csr.connect(lambda a, v: writes.append((a, v)))
        win._log = logs.append
        win._on_csrs({0x7FF: 0x7})
        win.csr_table.item(win._csr_row[0x7FF], 2).setText("0xf")
        assert writes == [(0x7FF, 0xF)]
        win.csr_table.item(win._csr_row[0x7FF], 2).setText("zz")
        assert writes == [(0x7FF, 0xF)] and "not a 32-bit hex value" in logs[-1]
        assert win.csr_table.item(win._csr_row[0x7FF], 2).text() == "0x00000007"
        ro = win.csr_table.item(win._csr_row[0xFFF], 2)
        from PySide6.QtCore import Qt
        assert not (ro.flags() & Qt.ItemIsEditable)              # marv_cfg read-only
        rw = win.csr_table.item(win._csr_row[0x7FF], 2)
        assert ro.foreground().color() != rw.foreground().color()   # greyed out
    finally:
        win.close()


def test_controller_write_csr_reads_back(qapp):
    c = DebugController()
    c.do_connect("mock", 0)
    c.do_halt()
    got = {}
    c.csrs.connect(lambda d: got.update(d))
    c.do_write_csr(0x340, 0x12345678)
    assert got == {0x340: 0x12345678}
