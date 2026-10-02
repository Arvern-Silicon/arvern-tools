# SPDX-License-Identifier: BSD-3-Clause
"""RTT-over-TCP server and the Target lock it depends on (no hardware).

The gdbserver owns the debug adapter for the whole of an IDE session, so nothing
else can reach the board while it runs -- which is exactly when you want the
firmware's printf. :class:`RttServer` adds an OpenOCD-style RTT port alongside
the RSP one. That puts a second thread on a link with no internal
synchronisation, so these tests cover the locking as much as the server.
"""

import socket
import threading
import time

import pytest

from arvern_debug.gdbserver import RttServer
from arvern_debug.target import Target

@pytest.fixture(autouse=True)
def _isolate_gui_settings():
    """The gdbserver panel persists its link/RTT config via QSettings. Clear it
    around each test, or a value saved by a previous run -- or by the developer
    actually using the GUI -- leaks in and the assertions depend on machine
    state rather than on the code."""
    try:
        from PySide6.QtCore import QSettings
    except ImportError:
        yield
        return
    QSettings("aRVern", "gdbserver").clear()
    yield
    QSettings("aRVern", "gdbserver").clear()


CB = 0x8000_0000
UP_PTR, UP_SIZE = 0x8000_0100, 64
DOWN_PTR, DOWN_SIZE = 0x8000_0200, 32


def lay_rtt_block(t, up_size=None):
    t.write_mem(CB, b"SEGGER RTT".ljust(16, b"\0"))
    t.write_word(CB + 0x10, 1)
    t.write_word(CB + 0x14, 1)
    for slot, (ptr, size) in enumerate([(UP_PTR, up_size or UP_SIZE),
                                        (DOWN_PTR, DOWN_SIZE)]):
        d = CB + 0x18 + slot * 24
        for off, val in ((0, 0), (4, ptr), (8, size), (12, 0), (16, 0), (20, 0)):
            t.write_word(d + off, val)


def put_up(t, text, size=None):
    size = size or UP_SIZE
    wr = t.read_word(CB + 0x18 + 12)
    t.write_mem(UP_PTR + wr, text)
    t.write_word(CB + 0x18 + 12, (wr + len(text)) % size)


# -- the lock -----------------------------------------------------------------
class _InterleaveProbe:
    """Wraps a DebugModule and records the peak number of threads inside it.

    A plain "two threads, no exception" test passes without any lock at all --
    the mock is pure Python and the GIL makes short operations look atomic, so
    the bug never reproduces. Counting concurrent entries (and sleeping to widen
    the window) fails deterministically instead.
    """

    def __init__(self, dm):
        object.__setattr__(self, "_dm", dm)
        object.__setattr__(self, "_n", 0)
        object.__setattr__(self, "peak", 0)
        object.__setattr__(self, "_guard", threading.Lock())

    def __getattr__(self, name):
        attr = getattr(self._dm, name)
        if not callable(attr):
            return attr

        def wrapped(*a, **kw):
            with self._guard:
                object.__setattr__(self, "_n", self._n + 1)
                if self._n > self.peak:
                    object.__setattr__(self, "peak", self._n)
            try:
                time.sleep(0.0005)          # widen the interleaving window
                return attr(*a, **kw)
            finally:
                with self._guard:
                    object.__setattr__(self, "_n", self._n - 1)
        return wrapped


def _hammer(target, probe, use_lock, rounds=25):
    """Two threads running multi-call sequences, as the RSP and RTT paths do."""
    errors = []

    def rsp_like():
        try:
            for i in range(rounds):
                if use_lock:
                    with target.lock:
                        target.write_word(0x2000_0000, i)
                        assert target.read_word(0x2000_0000) == i
                else:
                    target.write_word(0x2000_0000, i)
                    target.read_word(0x2000_0000)
        except Exception as exc:            # noqa: BLE001
            errors.append(exc)

    def rtt_like():
        try:
            for _ in range(rounds):
                if use_lock:
                    with target.lock:
                        target.read_mem(CB, 16)
                else:
                    target.read_mem(CB, 16)
        except Exception as exc:            # noqa: BLE001
            errors.append(exc)

    ts = [threading.Thread(target=rsp_like), threading.Thread(target=rtt_like)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=30)
    assert not errors, errors
    return probe.peak


def test_target_lock_serialises_two_threads():
    t = Target.open_mock()
    t.halt()
    probe = _InterleaveProbe(t.dm)
    t.dm = probe
    assert _hammer(t, probe, use_lock=True) == 1


def test_without_the_lock_the_link_does_interleave():
    """The negative half: proves the test above is not passing vacuously."""
    t = Target.open_mock()
    t.halt()
    probe = _InterleaveProbe(t.dm)
    t.dm = probe
    assert _hammer(t, probe, use_lock=False) > 1


def test_target_lock_is_reentrant():
    """Locked regions nest: registers() -> read_reg, load -> write_mem, etc."""
    t = Target.open_mock()
    with t.lock:
        with t.lock:
            assert t.lock.acquire(blocking=False)
            t.lock.release()


# -- the server ---------------------------------------------------------------
@pytest.fixture
def served():
    t = Target.open_mock()
    t.halt()
    lay_rtt_block(t)
    logs = []
    srv = RttServer(t, host="127.0.0.1", port=0, cb_addr=CB, log=logs.append)
    srv.POLL_S = 0.01
    srv.ATTACH_RETRY_S = 0.05
    srv.start()
    port = srv._srv.getsockname()[1]
    try:
        yield t, srv, port, logs
    finally:
        srv.stop()
        t.close()


def _read_until(sock, want, timeout=5.0):
    sock.settimeout(0.2)
    got, deadline = b"", time.time() + timeout
    while time.time() < deadline and want not in got:
        try:
            got += sock.recv(256)
        except (socket.timeout, TimeoutError):
            pass
    return got


def test_client_receives_target_output(served):
    t, _srv, port, _logs = served
    c = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        put_up(t, b"hello from the target\n")
        assert b"hello from the target" in _read_until(c, b"target")
    finally:
        c.close()


def test_nothing_is_drained_while_no_client_is_connected(served):
    """Draining is destructive. Polling with nobody listening would empty the
    ring into nothing, so a terminal attaching later would see silence and look
    broken -- it must instead receive the backlog."""
    t, _srv, port, _logs = served
    put_up(t, b"printed before anyone connected\n")
    time.sleep(0.2)                          # plenty of poll cycles pass
    assert t.read_word(CB + 0x18 + 16) == 0  # RdOff untouched: nothing consumed

    c = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        assert b"before anyone connected" in _read_until(c, b"connected")
    finally:
        c.close()


def test_client_input_reaches_the_down_channel(served):
    t, _srv, port, _logs = served
    c = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        put_up(t, b"x")                      # force an attach
        _read_until(c, b"x")
        c.sendall(b"3")
        deadline = time.time() + 5
        while time.time() < deadline and t.read_word(CB + 0x18 + 24 + 12) == 0:
            time.sleep(0.02)
        assert t.read_word(CB + 0x18 + 24 + 12) == 1     # down WrOff advanced
        assert t.read_mem(DOWN_PTR, 1) == b"3"
    finally:
        c.close()


def test_stop_joins_the_poller_before_the_link_closes(served):
    _t, srv, _port, _logs = served
    assert srv._thread is not None and srv._thread.is_alive()
    srv.stop()
    assert srv._thread is None               # joined, not merely signalled


def test_attach_failure_is_logged_once_not_per_retry():
    """Before the firmware runs there is no control block; retrying is correct,
    but a per-second complaint would bury the RSP log."""
    t = Target.open_mock()
    t.halt()                                 # no block laid down
    logs = []
    srv = RttServer(t, host="127.0.0.1", port=0, cb_addr=CB, log=logs.append)
    srv.POLL_S = 0.01
    srv.ATTACH_RETRY_S = 0.01
    srv.start()
    port = srv._srv.getsockname()[1]
    try:
        c = socket.create_connection(("127.0.0.1", port), timeout=5)
        time.sleep(0.3)                      # many retries elapse
        c.close()
        assert sum("not ready" in m for m in logs) == 1
    finally:
        srv.stop()
        t.close()


# -- CLI wiring ---------------------------------------------------------------
def test_cli_starts_and_stops_the_rtt_server(monkeypatch):
    """--rtt-port must construct, start, and -- critically -- stop the server.

    The headless CLI cannot open a mock link (Target.open_link speaks only
    uart/i2c/jtag), so the wiring is verified here rather than by running the
    binary. The stop assertion is the valuable half: skipping it leaves a poller
    thread touching a transport the finally-block has already closed.
    """
    from arvern_debug import gdbserver as gs

    events = []

    class _FakeRtt:
        def __init__(self, target, host=None, port=None, cb_addr=None, log=None,
                     **kw):
            events.append(("init", port, cb_addr))

        def start(self):
            events.append(("start", None, None))

        def stop(self):
            events.append(("stop", None, None))

    target = Target.open_mock()
    monkeypatch.setattr(gs.Target, "open_link", staticmethod(lambda *a, **k: target))
    monkeypatch.setattr(gs, "RttServer", _FakeRtt)
    monkeypatch.setattr(gs, "serve", lambda *a, **k: None)

    assert gs.main(["--cli", "-p", "/dev/fake", "--rtt-port", "9090",
                    "--rtt-addr", "0x80000000"]) == 0
    assert [e[0] for e in events] == ["init", "start", "stop"]
    assert events[0][1] == 9090 and events[0][2] == 0x8000_0000


def test_cli_leaves_rtt_off_by_default(monkeypatch):
    from arvern_debug import gdbserver as gs

    made = []
    target = Target.open_mock()
    monkeypatch.setattr(gs.Target, "open_link", staticmethod(lambda *a, **k: target))
    monkeypatch.setattr(gs, "RttServer", lambda *a, **k: made.append(1))
    monkeypatch.setattr(gs, "serve", lambda *a, **k: None)

    assert gs.main(["--cli", "-p", "/dev/fake"]) == 0
    assert made == []                      # unchanged behaviour when not asked for


# -- gdbserver GUI: attach / detach / retarget --------------------------------
def test_panel_worker_attaches_and_detaches_without_restarting_the_server():
    """The Attach button must retarget RTT mid-session.

    Attach/detach is driven from the GUI thread on purpose: the worker's event
    loop is blocked inside serve_forever(), so a queued slot would never run.
    This exercises that path -- including changing the port between attaches,
    which is the reason the fields stay editable while the server is up.
    """
    pytest.importorskip("PySide6")
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from arvern_debug.gui.gdbpanel import _ServerWorker

    t = Target.open_mock()
    t.halt()
    lay_rtt_block(t)
    w = _ServerWorker("mock", 0, "127.0.0.1", 0)
    w._target = t
    logs = []
    w.log_line.connect(logs.append)
    try:
        assert w.rtt_attached is False
        assert w.attach_rtt(0, CB) is True          # port 0 = ephemeral
        assert w.rtt_attached is True
        first = w._rtt._srv.getsockname()[1]

        assert w.attach_rtt(0, CB) is True          # idempotent, same server
        assert w._rtt._srv.getsockname()[1] == first

        w.detach_rtt()
        assert w.rtt_attached is False
        assert any("detached" in m for m in logs)

        assert w.attach_rtt(0, CB) is True          # re-attach on a new port
        assert w._rtt._srv.getsockname()[1] != first
    finally:
        w.detach_rtt()
        t.close()


def test_panel_worker_refuses_to_attach_with_no_link():
    pytest.importorskip("PySide6")
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from arvern_debug.gui.gdbpanel import _ServerWorker

    w = _ServerWorker("mock", 0, "127.0.0.1", 0)
    logs = []
    w.log_line.connect(logs.append)
    assert w.attach_rtt(9090, None) is False        # no target open yet
    assert any("not connected" in m for m in logs)


def test_gdb_panel_opens_wide_enough_for_every_control():
    """The server row grew (RTT port, address, Attach) past the old hardcoded
    760px default, leaving the port picker and both RTT fields squeezed."""
    pytest.importorskip("PySide6")
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from arvern_debug.gui.gdbpanel import GdbPanel

    w = GdbPanel()
    try:
        hint = w.sizeHint()
        w.resize(max(hint.width(), 760), max(hint.height(), 460))   # as main()
        w.show()
        app.processEvents()
        assert w.width() >= w.minimumSizeHint().width()

        # Controls with a meaningful natural width must not be compressed.
        for name in ("transport_combo", "port_combo", "listen_edit", "rtt_btn",
                     "start_btn", "stop_btn", "refresh_btn", "trace_cb"):
            c = getattr(w, name)
            assert c.width() >= c.sizeHint().width(), f"{name} is squeezed"

        # RTT lives on its own row, below Listen/Start/Stop -- it is a separate
        # service with its own lifecycle, and inlining it made the row so wide
        # the window could not open without squeezing the port picker.
        assert w.rtt_btn.y() > w.start_btn.y(), "RTT controls are not on their own row"
        assert w.rtt_edit.y() == w.rtt_btn.y()

        # The two fixed-width fields must stay legible even at minimum width --
        # with only a maximum set they collapsed to ~28px on a narrow window.
        w.resize(w.minimumSizeHint().width(), 400)
        app.processEvents()
        assert w.rtt_edit.width() >= 60, "RTT port field collapsed"
        assert w.rtt_addr_edit.width() >= 100, "RTT address field collapsed"
    finally:
        w.close()


def test_attach_with_a_blank_port_falls_back_to_the_conventional_one():
    """Blank means "not configured", not "user error".

    RTT still never starts unaided -- pressing Attach is the request. But the
    port should not have to be typed to make one-click work, and the value
    actually used must land in the field so it is visible and persisted.
    """
    pytest.importorskip("PySide6")
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from arvern_debug.gdbserver import DEFAULT_RTT_PORT
    from arvern_debug.gui.gdbpanel import GdbPanel

    t = Target.open_mock()
    t.halt()
    lay_rtt_block(t)
    w = GdbPanel()
    try:
        # nothing configured, and no server running -> RTT must be off
        assert w.rtt_edit.text() == ""
        assert w.rtt_btn.text() == "Attach RTT"

        # Stub the server: this is about the panel's fallback, and binding the
        # real default port would collide with any gdbserver already running on
        # this machine -- exactly the flake that made this test fail once.
        from arvern_debug.gui import gdbpanel as gp
        used = []

        class _FakeRtt:
            def __init__(self, target, host=None, port=None, cb_addr=None,
                         log=None, **kw):
                used.append(port)

            def start(self):
                pass

            def stop(self):
                pass

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(gp, "RttServer", _FakeRtt)
        w._worker = gp._ServerWorker("mock", 0, "127.0.0.1", 0)
        w._worker._target = t
        try:
            w._on_rtt_clicked()                   # blank field
            assert w.rtt_edit.text() == str(DEFAULT_RTT_PORT)
            assert used == [DEFAULT_RTT_PORT]     # the fallback actually used
            assert w._worker.rtt_attached
            assert w.rtt_btn.text() == "Detach RTT"
            w._on_rtt_clicked()
            assert not w._worker.rtt_attached
        finally:
            monkeypatch.undo()
    finally:
        if w._worker is not None:
            w._worker.detach_rtt()
        w.close()
        t.close()


def test_worker_started_updates_the_ui_on_the_gui_thread():
    """`started` is emitted from the worker thread; its handler must not be.

    Regression (SIGTRAP on macOS): the handler was connected as a lambda. A
    lambda has no receiver QObject, so Qt cannot give it thread affinity and
    runs it as a DIRECT connection in the *emitting* thread -- which meant
    setText/setEnabled ran off the GUI thread and aborted the process. A bound
    method of the panel is queued onto the GUI thread instead.
    """
    pytest.importorskip("PySide6")
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QThread
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from arvern_debug.gui.gdbpanel import GdbPanel, _ServerWorker

    panel = GdbPanel()
    worker = _ServerWorker("mock", 0, "127.0.0.1", 0)
    thread = QThread()
    worker.moveToThread(thread)
    seen = []
    panel._set_rtt_ui = lambda attached: seen.append(threading.current_thread())
    panel._worker = worker
    panel._wire_worker()                            # the PRODUCTION wiring
    thread.started.connect(worker.started.emit)     # emit from the worker thread
    try:
        thread.start()
        deadline = time.time() + 10
        while not seen and time.time() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert seen, "handler never ran"
        assert seen[0] is threading.main_thread(), (
            f"UI updated from {seen[0].name!r}, not the GUI thread")
    finally:
        thread.quit()
        thread.wait(2000)
        panel.close()


def test_poll_interval_is_configurable():
    """Channel 0 is NO_BLOCK_SKIP: the target drops text if the ring fills
    between polls, so the rate has to be tunable rather than baked in."""
    t = Target.open_mock()
    srv = RttServer(t, host="127.0.0.1", port=0, poll_s=0.2)
    assert srv.POLL_S == 0.2
    assert RttServer(t, host="127.0.0.1", port=0).POLL_S == 0.1    # default
    t.close()


def test_broadcast_survives_a_burst_larger_than_the_socket_buffer():
    """Regression: client sockets were left non-blocking, so sendall() could
    raise BlockingIOError after a PARTIAL send -- truncating the output and,
    since that error is indistinguishable from a dead peer, dropping the client.

    It only shows up once the payload exceeds the socket send buffer, which a
    few KB on loopback does not: an earlier version of this test passed happily
    with the bug reinstated. Hence 1 MB, and a reader that starts late.
    """
    t = Target.open_mock()
    t.halt()
    lay_rtt_block(t)
    srv = RttServer(t, host="127.0.0.1", port=0, cb_addr=CB, log=lambda _m: None)
    srv.start()
    port = srv._srv.getsockname()[1]
    payload = b"A" * (1 << 20)
    got = bytearray()

    def reader(sock):
        sock.settimeout(0.5)
        deadline = time.time() + 30
        while len(got) < len(payload) and time.time() < deadline:
            try:
                chunk = sock.recv(65536)
            except (socket.timeout, TimeoutError):
                continue
            if not chunk:
                break
            got.extend(chunk)

    try:
        c = socket.create_connection(("127.0.0.1", port), timeout=10)
        # Let the server register the client, then start a reader that is slower
        # than the writer so the send buffer genuinely fills.
        deadline = time.time() + 5
        while not srv._clients and time.time() < deadline:
            time.sleep(0.01)
        assert srv._clients, "client never registered"

        th = threading.Thread(target=reader, args=(c,), daemon=True)
        th.start()
        srv._broadcast(payload)                 # the path under test
        th.join(timeout=30)

        assert len(got) == len(payload), (
            f"truncated: {len(got)}/{len(payload)} bytes")
        assert srv._clients, "client was dropped mid-send"
        c.close()
    finally:
        srv.stop()
        t.close()


# -- RSP session teardown -----------------------------------------------------
def test_server_recovers_when_gdb_vanishes_while_the_target_runs():
    """A dropped connection during `continue` must not wedge the server.

    recv() == b"" (orderly close) read the same as "no Ctrl-C", so `_continue`
    looped forever on a hart that had no reason to halt. serve_connection never
    returned, and because the listener serves ONE client at a time, every later
    attach hung -- "CLion cannot start a new debug session".
    """
    from arvern_debug.gdbserver import GdbServer

    t = Target.open_mock()
    logs = []
    srv = GdbServer(t, host="127.0.0.1", port=0, log=logs.append)

    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    sock.close()
    srv.port = port

    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        deadline = time.time() + 10
        while not any("listening" in m for m in logs) and time.time() < deadline:
            time.sleep(0.01)

        def rsp(c, payload):
            body = payload.encode()
            cs = sum(body) & 0xFF
            c.sendall(b"$" + body + b"#" + f"{cs:02x}".encode())

        c1 = socket.create_connection(("127.0.0.1", port), timeout=10)
        c1.settimeout(5)
        rsp(c1, "c")                       # resume: the mock hart keeps running
        time.sleep(0.3)
        c1.close()                         # GDB vanishes mid-run

        # The server must free the slot and take a second client.
        deadline = time.time() + 15
        c2 = None
        while c2 is None and time.time() < deadline:
            try:
                c2 = socket.create_connection(("127.0.0.1", port), timeout=2)
                c2.settimeout(5)
                rsp(c2, "?")               # must actually answer, not just accept
                assert c2.recv(64), "second session accepted but unresponsive"
            except (OSError, AssertionError):
                if c2:
                    c2.close()
                c2 = None
                time.sleep(0.2)
        assert c2 is not None, "server never accepted a second session"
        c2.close()
    finally:
        srv.stop()
        th.join(timeout=5)
        t.close()


def test_target_lock_is_free_while_gdb_has_the_target_running():
    """RTT must be able to reach the link DURING a continue.

    `serve_connection` locks per packet, but `_continue` blocks for as long as
    the program runs. Holding the lock across that wait shut the RTT poller out
    for the whole execution -- exactly when a firmware printf matters. The fix
    locks only around each poll of the wait loop, so the lock is free almost all
    of the time.

    This asserts lock availability rather than an actual RTT drain: the mock DTM
    still answers sberror=7 for SBA on a running hart (see the divergence noted
    in test_gui_controller.py), so a real drain cannot be exercised offline.
    """
    from arvern_debug.gdbserver import GdbServer

    t = Target.open_mock()
    t.halt()
    logs = []
    gdb = GdbServer(t, host="127.0.0.1", port=0, log=logs.append)
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    gdb.port = probe.getsockname()[1]
    probe.close()

    th = threading.Thread(target=gdb.serve_forever, daemon=True)
    th.start()
    try:
        deadline = time.time() + 10
        while not any("listening" in m for m in logs) and time.time() < deadline:
            time.sleep(0.01)

        g = socket.create_connection(("127.0.0.1", gdb.port), timeout=10)
        g.settimeout(5)
        body = b"c"                                # resume: _continue now blocks
        g.sendall(b"$" + body + b"#" + f"{sum(body) & 0xFF:02x}".encode())
        time.sleep(0.3)                            # let it settle into the wait

        # An RTT poller would do exactly this. Try repeatedly: the RSP thread
        # takes the lock briefly on each dmstatus poll, so a single unlucky
        # attempt proving nothing is expected -- sustained failure is the bug.
        got = 0
        for _ in range(20):
            if t.lock.acquire(timeout=0.2):
                got += 1
                t.lock.release()
            time.sleep(0.01)
        assert got >= 18, (
            f"lock only free {got}/20 times while running -- the RSP thread is "
            "holding it across the continue")
        g.close()
    finally:
        gdb.stop()
        th.join(timeout=5)
        t.close()
