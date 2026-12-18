# SPDX-License-Identifier: BSD-3-Clause
"""Regression tests for gdbserver review fixes (range-step on WFI, malformed
packets, stale Ctrl-C, watchpoint keys, detach/disconnect cleanup, RTT client
stalls, RSP framing, bind warnings, locking, server stop)."""

import socket
import threading
import time

import pytest

from arvern_debug.dm import STEP_STOPPED_ON_WFI, WFI_ENCODING
from arvern_debug.gdbserver import (
    GdbServer,
    GdbStub,
    RspConnection,
    RttServer,
    build_parser,
    serve_connection,
)
from arvern_debug.mock import MockDm
from arvern_debug.target import Target


def _stub(triggers=2):
    t = Target.open_mock(MockDm(trigger_count=triggers))
    return t, GdbStub(t)


def _frame(payload: str) -> bytes:
    data = payload.encode("latin-1")
    return b"$" + data + b"#" + f"{sum(data) & 0xFF:02x}".encode()


class _FakeSock:
    """Replays queued bytes, records what was sent (blocking-socket double)."""
    def __init__(self, incoming: bytes):
        self._in = incoming
        self.sent = b""
    def recv(self, n):
        b, self._in = self._in[:n], self._in[n:]
        return b
    def sendall(self, data):
        self.sent += data
    def setblocking(self, flag):
        pass


def _lock_free_from_other_thread(lock) -> bool:
    got = []
    def grab():
        ok = lock.acquire(timeout=0.5)
        got.append(ok)
        if ok:
            lock.release()
    th = threading.Thread(target=grab)
    th.start()
    th.join()
    return got[0]


# -- G1: range step reaching a WFI -------------------------------------------
def test_range_step_on_wfi_continues_without_nameerror_or_lock():
    t, stub = _stub()
    pc = t.pc()
    t.write_mem(pc, WFI_ENCODING.to_bytes(4, "little"))
    seen = []
    def interrupt():
        seen.append(_lock_free_from_other_thread(t.lock))
        return True
    assert stub.dispatch(f"vCont;r{pc:x},{pc + 8:x}", interruptible=interrupt) == "S02"
    assert seen and all(seen)          # target.lock NOT held during the run


def test_range_step_reaching_wfi_mid_range_continues(monkeypatch):
    t, stub = _stub()
    pc = t.pc()
    called = []
    def step_range(*a, **k):
        called.append(1)
        return STEP_STOPPED_ON_WFI
    monkeypatch.setattr(t.dm, "step_range", step_range)
    # Ctrl-C only once the run has handed over to continue (after step_range)
    resp = stub.dispatch(f"vCont;r{pc:x},{pc + 0x100:x}",
                         interruptible=lambda: bool(called),
                         disconnected=lambda: False)
    assert called and resp == "S02"


# -- G2: malformed packets ----------------------------------------------------
@pytest.mark.parametrize("pkt", ["pzz", "m20000000", "Z1,zz,4",
                                 "qXfer:features:read:target.xml:0", "Pxx=00",
                                 "Z", "vCont;rzz", "M2000,4:zz"])
def test_malformed_packet_replies_error_and_keeps_session(pkt):
    t = Target.open_mock(MockDm(trigger_count=2))
    sock = _FakeSock(_frame(pkt) + _frame("qAttached"))
    serve_connection(sock, t, log=lambda m: None)        # must not raise
    assert b"$E01#" in sock.sent
    assert _frame("1") in sock.sent                      # next packet still served


def test_bad_checksum_chars_are_nakked_not_raised():
    sock = _FakeSock(b"$g#zz" + _frame("g"))
    conn = RspConnection(sock)
    assert conn.recv_packet() == ("packet", "g")         # the retransmission
    assert sock.sent == b"-+"


def test_server_survives_unexpected_session_error(monkeypatch):
    import arvern_debug.gdbserver as gs
    t = Target.open_mock(MockDm(trigger_count=2))
    srv = GdbServer(t, port=0, log=lambda m: None)
    calls = []
    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("unexpected")
    monkeypatch.setattr(gs, "serve_connection", boom)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    for _ in range(100):
        if srv._srv is not None:
            break
        time.sleep(0.01)
    port = srv._srv.getsockname()[1]
    for _ in range(2):                                   # two clients in a row
        c = socket.create_connection(("localhost", port))
        c.close()
        time.sleep(0.1)
    srv.stop()
    th.join(timeout=2)
    assert not th.is_alive()
    assert len(calls) == 2                               # still listening after #1


# -- G3: Ctrl-C crossing a stop reply ----------------------------------------
def test_stale_interrupt_outside_resume_is_ignored():
    t = Target.open_mock(MockDm(trigger_count=2))
    sock = _FakeSock(b"\x03" + _frame("?"))
    serve_connection(sock, t, log=lambda m: None)
    assert b"S02" not in sock.sent
    assert sock.sent.count(b"$") == 1                    # exactly one reply (to '?')
    assert t.is_halted()


# -- G4: watchpoints keyed by (type, addr, len) ------------------------------
def test_watchpoints_same_address_different_type_get_own_triggers(monkeypatch):
    from arvern_debug.dm import REGNO_DCSR
    t, stub = _stub(triggers=3)
    assert stub.dispatch("Z2,80000000,4") == "OK"
    assert stub.dispatch("Z3,80000000,4") == "OK"
    assert stub.dispatch("Z2,80000000,2") == "OK"
    assert len(set(stub._wp.values())) == 3              # three distinct triggers
    assert stub.dispatch("Z4,80000000,4") == "E01"       # none free -> error, not OK
    rd = stub._wp[("r", 0x80000000, 4)]
    t.write_csr(REGNO_DCSR, 2 << 6)
    monkeypatch.setattr(t.dm, "check_and_clear_trigger_hit0", lambda i: i == rd)
    assert stub.dispatch("?") == "T05rwatch:80000000;"
    assert stub.dispatch("z3,80000000,4") == "OK"        # removes only the read wp
    assert ("w", 0x80000000, 4) in stub._wp and ("r", 0x80000000, 4) not in stub._wp


# -- G5: detach / disconnect cleanup ------------------------------------------
def _armed(t, idx):
    # tdata1.type (bits 31:28) is WARL and reads 6 on aRVern even when the
    # trigger is disarmed: only the remaining fields say whether it is armed.
    return (t.dm.read_trigger_tdata1(idx) & 0x0FFFFFFF) != 0


def test_detach_clears_triggers_and_resumes():
    t, stub = _stub()
    stub.dispatch("Z1,20000010,4")
    idx = stub._hw_bp[0x20000010]
    assert stub.dispatch("D") == "OK"
    assert not t.is_halted()                             # GDB detach -> program runs
    t.halt()
    assert not _armed(t, idx)


def test_abrupt_disconnect_clears_owned_triggers():
    t = Target.open_mock(MockDm(trigger_count=2))
    sock = _FakeSock(_frame("Z1,20000010,4"))            # then EOF, no D
    serve_connection(sock, t, log=lambda m: None)
    assert t.is_halted()                                 # was halted: stays halted
    assert not _armed(t, 0) and not _armed(t, 1)


def test_attach_clears_stale_triggers():
    t = Target.open_mock(MockDm(trigger_count=2))
    t.halt()
    t.dm.set_exec_trigger(1, 0x20000020)                 # left by a dead session
    assert _armed(t, 1)
    GdbStub(t)
    assert not _armed(t, 1)


# -- G6: stalled RTT client ---------------------------------------------------
def test_stalled_rtt_client_is_dropped_not_blocking():
    t = Target.open_mock()
    rtt = RttServer(t, port=0, log=lambda m: None)
    rtt.SEND_TIMEOUT_S = 0.2
    rtt._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    rtt._srv.bind(("localhost", 0))
    rtt._srv.listen(1)
    client = socket.create_connection(rtt._srv.getsockname())
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    for _ in range(50):
        rtt._accept_pending()
        if rtt._clients:
            break
        time.sleep(0.01)
    assert rtt._clients
    t0 = time.monotonic()
    rtt._broadcast(b"x" * (32 << 20))                    # client never reads
    assert time.monotonic() - t0 < 5
    assert rtt._clients == []                            # dropped
    client.close()
    rtt.stop()


# -- G7: framing --------------------------------------------------------------
def test_bad_checksum_packet_is_not_dispatched():
    t = Target.open_mock(MockDm(trigger_count=2))
    t.halt()
    t.write_mem(0x20000000, b"\x00\x00\x00\x00")
    sock = _FakeSock(b"$M20000000,1:ab#00")              # wrong checksum, then EOF
    serve_connection(sock, t, log=lambda m: None)
    assert sock.sent.startswith(b"-")
    assert t.read_mem(0x20000000, 1) == b"\x00"          # write NOT executed


def test_nak_resends_last_packet():
    sock = _FakeSock(b"-" + _frame("g"))
    conn = RspConnection(sock)
    conn.send_packet("OK")
    sock.sent = b""
    assert conn.recv_packet() == ("packet", "g")
    assert sock.sent == _frame("OK") + b"+"


def test_peek_interrupt_keeps_0x03_inside_a_frame():
    a, b = socket.socketpair()
    try:
        conn = RspConnection(a)
        pkt = _frame("X20000000,2:\x03\x05")
        b.sendall(pkt)
        time.sleep(0.05)
        assert conn.peek_interrupt() is False            # 0x03 is payload here
        assert conn.recv_packet() == ("packet", "X20000000,2:\x03\x05")
        b.sendall(b"\x03")
        time.sleep(0.05)
        assert conn.peek_interrupt() is True             # a real interrupt
    finally:
        a.close()
        b.close()


# -- G8: bind addresses -------------------------------------------------------
def test_rtt_port_option_binds_localhost_unless_host_given():
    a = build_parser().parse_args(["--cli", "--rtt-port", "19021"])
    assert a.rtt_port == 19021 and a.rtt_host == "localhost"
    a = build_parser().parse_args(["--cli", "--rtt-port", "0.0.0.0:19021"])
    assert a.rtt_port == 19021 and a.rtt_host == "0.0.0.0"
    assert build_parser().parse_args(["--cli"]).rtt_port == 0
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--cli", "--rtt-port", "nope"])


def test_non_loopback_bind_warns():
    from arvern_debug.gdbserver import _is_loopback
    assert _is_loopback("localhost") and _is_loopback("127.0.0.1")
    assert not _is_loopback("0.0.0.0") and not _is_loopback("")
    t = Target.open_mock()
    logs = []
    srv = GdbServer(t, host="0.0.0.0", port=0, log=logs.append)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    time.sleep(0.2)
    srv.stop()
    th.join(timeout=2)
    assert any("warning" in m and "authentication" in m for m in logs)


# -- U4: attach holds the target lock -----------------------------------------
def test_attach_runs_under_target_lock(monkeypatch):
    t = Target.open_mock(MockDm(trigger_count=2))
    held = []
    orig = t.halt
    def halt():
        held.append(not _lock_free_from_other_thread(t.lock))
        orig()
    t.halt = halt
    serve_connection(_FakeSock(b""), t, log=lambda m: None)
    assert held and held[0]


# -- U5: stop() --------------------------------------------------------------
def test_stop_before_serve_forever_is_honoured():
    t = Target.open_mock()
    srv = GdbServer(t, port=0, log=lambda m: None)
    srv.stop()
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    th.join(timeout=2)
    assert not th.is_alive()


def test_stop_unblocks_active_session_and_running_continue():
    t = Target.open_mock(MockDm(trigger_count=2))
    srv = GdbServer(t, port=0, log=lambda m: None)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    for _ in range(100):
        if srv._srv is not None:
            break
        time.sleep(0.01)
    c = socket.create_connection(("localhost", srv._srv.getsockname()[1]))
    c.sendall(_frame("c"))                               # hart runs forever
    time.sleep(0.3)
    srv.stop()
    th.join(timeout=3)
    assert not th.is_alive()
    c.close()
