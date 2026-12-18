# SPDX-License-Identifier: BSD-3-Clause
"""Regression tests for GUI review fixes (minidebug controller/window, gdbserver
panel). Headless; skips cleanly where PySide6 is not installed."""

import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings                 # noqa: E402
from PySide6.QtWidgets import QApplication           # noqa: E402

from arvern_debug.dm import DCSR_EBREAK_ALL           # noqa: E402
from arvern_debug.gui.controller import DebugController  # noqa: E402
from arvern_debug.mock import MockDm                  # noqa: E402
from arvern_debug.target import Target                # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolate_gui_settings():
    for app in ("minidebug", "gdbserver"):
        QSettings("aRVern", app).clear()
    yield
    for app in ("minidebug", "gdbserver"):
        QSettings("aRVern", app).clear()


def _record(c):
    ev = []
    c.connected.connect(lambda i: ev.append(("connected", i)))
    c.disconnected.connect(lambda: ev.append(("disconnected", None)))
    c.hart_state.connect(lambda h: ev.append(("hart", h)))
    c.halt_cause.connect(lambda x: ev.append(("halt_cause", x)))
    c.error.connect(lambda m: ev.append(("error", m)))
    if hasattr(c, "status_polled"):
        c.status_polled.connect(lambda: ev.append(("polled", None)))
    c.watchpoints.connect(lambda w: ev.append(("wps", w)))
    return ev


class _DeadTarget:
    """A link whose adapter was unplugged: every op raises a non-Arvern error
    (as pyserial's SerialException, an OSError, does)."""

    def __init__(self, close_raises=True, halted_raises=True):
        self.close_raises = close_raises
        self.halted_raises = halted_raises
        self.closed = False

    def is_halted(self):
        if self.halted_raises:
            raise OSError("device disconnected")
        return False

    def close(self):
        self.closed = True
        if self.close_raises:
            raise OSError("port gone")


def _wait(pred, timeout=5.0):
    app = QApplication.instance()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if pred():
            return True
        time.sleep(0.005)
    return pred()


# -- U1: status poll ----------------------------------------------------------
def test_status_poll_reports_any_exception_and_always_acks(qapp):
    c = DebugController()
    ev = _record(c)
    c._target = _DeadTarget()
    c.do_poll_status()
    errs = [m for k, m in ev if k == "error"]
    assert errs and errs[0].startswith("status poll")
    assert ev[-1] == ("polled", None)          # ack follows the error

    ev.clear()
    c._target = None
    c.do_poll_status()                         # no target: still acks
    assert ev == [("polled", None)]


def test_status_tick_never_stacks_polls(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win._connected = True
        sent = []
        win.sig_poll_status.connect(lambda: sent.append(1))
        win._on_status_tick()
        win._on_status_tick()                  # first one still in flight
        assert len(sent) == 1
        win._on_status_polled()                # ack
        win._on_status_tick()
        assert len(sent) == 2
    finally:
        win._connected = False
        win.close()


def test_status_poll_error_stops_polling_and_flags_link(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win._connected = True
        win._poll_timer.start()
        win._status_poll_inflight = True
        win._on_error("status poll: unexpected error: device disconnected")
        assert not win._poll_timer.isActive()
        assert not win._status_poll_inflight
        assert "link lost" in win.status_lbl.text()
        # an unrelated watch-poll error must not be mistaken for it
        win._poll_timer.start()
        win._on_error("poll watchpoints: boom")
        assert win._poll_timer.isActive()
    finally:
        win._poll_timer.stop()
        win._connected = False
        win.close()


# -- U7: one halt report per halt ---------------------------------------------
def test_status_poll_does_not_rereport_a_known_halt(qapp):
    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)
    c.do_halt()
    assert sum(k == "halt_cause" for k, _ in ev) == 1
    ev.clear()
    c.do_poll_status()                          # stale queued poll after the halt
    assert not any(k in ("hart", "halt_cause") for k, _ in ev)
    # ...but a fresh running->halted edge is still reported
    c.do_resume()
    c._target.halt()                            # e.g. a breakpoint hit
    c.do_poll_status()
    assert sum(k == "halt_cause" for k, _ in ev) == 1


# -- U2: disconnect on a dead adapter -----------------------------------------
@pytest.mark.parametrize("halted_raises", [True, False])
def test_disconnect_recovers_from_dead_adapter(qapp, halted_raises):
    c = DebugController()
    ev = _record(c)
    dead = _DeadTarget(close_raises=True, halted_raises=halted_raises)
    c._target = dead
    c.do_disconnect()                           # must not raise
    assert c._target is None
    assert dead.closed
    assert ("disconnected", None) in ev


# -- U3: SW breakpoints keep working after Reset / Load -----------------------
def _ebreak_clearing_target():
    model = MockDm(trigger_count=0)
    t = Target.open_mock(model)
    orig = model._write_dmcontrol

    def write_dmcontrol(data):                  # model: ndmreset clears dcsr.ebreak*
        was_in_reset = model._in_reset
        orig(data)
        if was_in_reset and not model._in_reset:
            model.csr[0x7B0] &= ~DCSR_EBREAK_ALL
    model._write_dmcontrol = write_dmcontrol
    return model, t


def _ebreak_armed(model):
    return model.csr[0x7B0] & DCSR_EBREAK_ALL == DCSR_EBREAK_ALL


def test_reset_rearms_ebreak(qapp):
    model, t = _ebreak_clearing_target()
    t.halt()
    c = DebugController()
    c._target = t
    c.do_reset(True)                             # reset-halt: re-armed at once
    assert _ebreak_armed(model)

    c.do_reset(False)                            # runs: cannot re-arm yet
    assert not _ebreak_armed(model)
    c.do_halt()                                  # ...re-armed on the next halt
    assert _ebreak_armed(model)


def test_load_rearms_ebreak_and_unpatches_sw_breakpoints(qapp, tmp_path):
    model, t = _ebreak_clearing_target()
    t.halt()
    c = DebugController()
    c._target = t
    bp = 0x400
    t.write_mem(bp, b"\x13\x00\x00\x00")         # a 32-bit nop
    c.do_toggle_breakpoint(bp)                    # no triggers -> SW ebreak
    assert c._breakpoints[bp][0] == "sw"
    assert t.read_mem(bp, 4) != b"\x13\x00\x00\x00"

    img = tmp_path / "fw.bin"
    img.write_bytes(b"\xAA" * 16)
    c.do_load(str(img), 0x1000, False, False)     # image does not cover bp
    assert t.read_mem(bp, 4) == b"\x13\x00\x00\x00"   # no ghost ebreak left
    assert c._breakpoints == {}
    assert _ebreak_armed(model)

    c.do_load(str(img), 0x1000, False, True)      # run after load
    c.do_halt()
    assert _ebreak_armed(model)


# -- U8: watch value write width ----------------------------------------------
def test_watch_value_edit_writes_at_most_8_bytes(qapp):
    from arvern_debug.gui.mainwindow import MainWindow, WP_ADDR, WP_VALUE
    from PySide6.QtCore import Qt

    win = MainWindow()
    try:
        win._connected = True
        addr = 0x20000100
        win._on_watchpoints({addr: {"access": "rw", "enabled": False,
                                    "size": 32, "live": False}})
        writes = []
        win.sig_write_mem.connect(lambda a, d: writes.append((a, d)))
        row = next(r for r in range(win.wp_table.rowCount())
                   if win.wp_table.item(r, WP_ADDR).data(Qt.UserRole) == addr)
        win.wp_table.item(row, WP_VALUE).setText("0x1122")
        assert writes and writes[-1][0] == addr
        assert len(writes[-1][1]) == 8
    finally:
        win._connected = False
        win.close()


# -- U9: live rows survive the first halt -------------------------------------
def test_live_watch_rows_survive_coreinfo(qapp):
    t = Target.open_mock(MockDm(trigger_count=2))
    c = DebugController()
    ev = _record(c)
    c._target = t
    c.do_toggle_watchpoint(0x20000040, 4, "rw")   # added while running
    t.halt()
    c.do_read_coreinfo()                          # first halt
    assert c._wp_live.get(0x20000040) is True
    last = [w for k, w in ev if k == "wps"][-1]
    assert 0x20000040 in last and last[0x20000040]["live"] is True
    assert c._trigger_count == 2


# -- U10: GUI watch extras pruned ---------------------------------------------
def test_removed_watch_rows_stop_the_live_timer(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        win._connected = True
        win._on_watchpoints({0x100: {"access": "rw", "enabled": False,
                                     "size": 4, "live": True}})
        assert win._wp_live_timer.isActive()
        win._on_watchpoints({})                   # row removed
        assert win._wp_live == {} and win._wp_size == {} and win._wp_can_arm == {}
        assert not win._wp_live_timer.isActive()
    finally:
        win._connected = False
        win.close()


# -- U11: 32-bit values cross signals unsigned --------------------------------
def test_csr_and_load_signals_carry_unsigned_32bit(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        got = []
        win.sig_write_csr.connect(lambda a, v: got.append(v))
        win.sig_load.connect(lambda p, a, v, r: got.append(a))
        win.sig_write_csr.emit(0x7C0, 0x80000000)
        win.sig_load.emit("/nonexistent.bin", 0x80000000, False, False)
        assert got == [0x80000000, 0x80000000]
    finally:
        win.close()


# -- U12: second connect does not leak the first link -------------------------
def test_second_connect_closes_first_link(qapp):
    c = DebugController()
    ev = _record(c)
    c.do_connect("mock", 0)
    first = c._target
    closed = []
    orig = first.close
    first.close = lambda: (closed.append(1), orig())
    c.do_connect("mock", 0)
    assert closed == [1]
    assert c._target is not None and c._target is not first
    assert not any(k == "error" for k, _ in ev)


# -- U14: dead slots removed --------------------------------------------------
def test_placeholder_arming_slots_are_gone(qapp):
    assert not hasattr(DebugController, "do_toggle_watchpoint_enabled")
    assert not hasattr(DebugController, "do_set_watchpoint_access")


# -- U6: closing the window disconnects and stops the worker ------------------
def test_close_disconnects_and_stops_worker_thread(qapp):
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    win.sig_connect.emit("mock", 0, "uart", 0x30, "400k", "auto", 1_000_000)
    assert _wait(lambda: win._connected)
    thread, ctl = win._thread, win._ctl
    win.close()
    assert ctl._target is None                 # do_disconnect really ran
    assert not thread.isRunning()
    win.close()                                # idempotent


# -- U5 / U13: gdbserver panel ------------------------------------------------
class _FakeServer:
    instances = []

    def __init__(self, *a, **k):
        self.serving = threading.Event()
        self.stop_evt = threading.Event()
        self.served = False
        _FakeServer.instances.append(self)

    linger = 0.0

    def serve_forever(self):
        self.served = True
        self.serving.set()
        self.stop_evt.wait(10)
        time.sleep(self.linger)                 # slow teardown (e.g. GDB packet)

    def stop(self):
        self.stop_evt.set()


def test_worker_stop_before_server_exists_is_honoured(qapp, monkeypatch):
    import arvern_debug.gui.gdbpanel as gp

    _FakeServer.instances.clear()
    monkeypatch.setattr(gp, "GdbServer", _FakeServer)
    w = gp._ServerWorker(gp.MOCK_PORT, 0, "127.0.0.1", 0)
    w.stop()                                   # pressed while still connecting
    w.run()                                    # must return, not serve
    assert _FakeServer.instances and not _FakeServer.instances[0].served


def test_panel_close_stops_running_server_thread(qapp, monkeypatch):
    import arvern_debug.gui.gdbpanel as gp

    _FakeServer.instances.clear()
    monkeypatch.setattr(gp, "GdbServer", _FakeServer)
    monkeypatch.setattr(_FakeServer, "linger", 2.5)   # outlasts a fixed 2 s wait
    panel = gp.GdbPanel(None)
    panel.port_combo.setCurrentIndex(panel.port_combo.findData(gp.MOCK_PORT))
    panel._on_start()
    assert _wait(lambda: _FakeServer.instances
                 and _FakeServer.instances[0].serving.is_set())
    thread = panel._thread
    panel.close()
    assert _FakeServer.instances[0].stop_evt.is_set()
    assert thread.isFinished()


def test_rtt_detach_does_not_block_caller(qapp):
    import arvern_debug.gui.gdbpanel as gp

    class _SlowRtt:
        def stop(self):
            time.sleep(1.0)

    w = gp._ServerWorker(gp.MOCK_PORT, 0, "127.0.0.1", 0)
    done = threading.Event()
    w.rtt_detached.connect(lambda: done.set())
    w._rtt = _SlowRtt()
    t0 = time.monotonic()
    w.detach_rtt_async()
    assert time.monotonic() - t0 < 0.5          # returned before the stop finished
    assert not w.rtt_attached
    w._detach_thread.join(5)
    assert _wait(done.is_set)                   # delivered to the GUI thread


def test_csr_and_load_slots_receive_unsigned_values_end_to_end(qapp, tmp_path):
    """The queued path to the @Slot(int, object) / (str, object, ...) slots
    resolves and delivers 0x80000000 unsigned (log shows no negative hex)."""
    from arvern_debug.gui.mainwindow import MainWindow

    win = MainWindow()
    try:
        logs, csrs = [], []
        win._ctl.log.connect(win._log)
        win._ctl.csrs.connect(lambda d: csrs.append(dict(d)))
        win._ctl.log.connect(lambda m: logs.append(m))
        win.sig_connect.emit("mock", 0, "uart", 0x30, "400k", "auto", 1_000_000)
        assert _wait(lambda: win._connected)
        win.sig_halt.emit()
        assert _wait(lambda: win._halted)
        win.sig_write_csr.emit(0x340, 0x80000000)          # mscratch
        assert _wait(lambda: any(0x340 in d for d in csrs))
        assert any("0x80000000" in m for m in logs)
        assert not any("-0x" in m for m in logs)
        img = tmp_path / "fw.bin"
        img.write_bytes(b"\x00" * 8)
        win.sig_load.emit(str(img), 0x80000000, False, False)
        assert _wait(lambda: any("@ 0x80000000" in m for m in logs))
    finally:
        win.close()


def test_rtt_binds_localhost_not_gdb_listen_host(qapp, monkeypatch):
    import arvern_debug.gui.gdbpanel as gp
    from arvern_debug.gdbserver import build_parser

    seen = {}

    class _Rtt:
        def __init__(self, target, host, port, **k):
            seen.update(host=host, port=port)

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(gp, "RttServer", _Rtt)
    w = gp._ServerWorker(gp.MOCK_PORT, 0, "0.0.0.0", 0)
    w._target = object()
    assert w.attach_rtt(19021)
    assert seen == {"host": "localhost", "port": 19021}

    args = build_parser().parse_args(["--gui"])
    args.rtt_host = "0.0.0.0"                     # from --rtt-port HOST:PORT
    args.rtt_port = 19022
    panel = gp.GdbPanel(args)
    assert panel._rtt_host == "0.0.0.0"
    assert panel.rtt_edit.text() == "19022"
