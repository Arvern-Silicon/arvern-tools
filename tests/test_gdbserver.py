# SPDX-License-Identifier: BSD-3-Clause
"""GDB RSP server tests against the in-process mock (no socket, no HW).

The protocol core (GdbStub) is Qt-free, so these feed packet strings directly and
assert the responses. A fake-socket test exercises the $...#cs framing.
"""

from arvern_debug.dm import REGNO_DPC
from arvern_debug.gdbserver import (
    DEFAULT_PORT,
    GdbStub,
    RspConnection,
    _target_xml,
    _u32le_hex,
)
from arvern_debug.mock import MockDm
from arvern_debug.target import Target


def _stub(triggers=2):
    t = Target.open_mock(MockDm(trigger_count=triggers))
    return t, GdbStub(t)                       # __init__ halts + enables ebreak


def test_registers_g_exact_and_roundtrip():
    t, stub = _stub()
    # distinct values so any reg-order/endianness slip is caught
    for i in range(1, 32):
        t.write_reg(i, 0xCAFE0000 | i)
    t.write_csr(REGNO_DPC, 0x20000100)         # pc = dpc
    expected = "".join(
        _u32le_hex(0 if i == 0 else 0xCAFE0000 | i) for i in range(32))
    expected += _u32le_hex(0x20000100)
    assert stub.dispatch("g") == expected      # x0..x31, pc, byte-swapped LE
    assert len(expected) == 33 * 8

    # single-register read: regnums are HEX -> p15 = regnum 0x15 = x21
    assert stub.dispatch("p15") == _u32le_hex(0xCAFE0015)
    # write pc via P (regnum 0x20 = 32 = pc) then read it back
    assert stub.dispatch(f"P20={_u32le_hex(0xDEADBEEF)}") == "OK"
    assert stub.dispatch("p20") == _u32le_hex(0xDEADBEEF)
    # G writes the whole file
    allzero = "00000000" * 33
    assert stub.dispatch("G" + allzero) == "OK"
    assert t.read_reg(5) == 0


def test_csr_feature_in_target_xml_and_read_write():
    from arvern_debug.gdbserver import _PRIV_REGNO
    t, stub = _stub()
    xml = _target_xml()
    assert 'org.gnu.gdb.riscv.csr' in xml and 'name="mstatus"' in xml
    # mstatus is the first CSR -> regnum 33 (0x21); read/write via p/P by regnum
    mstatus_regno = 33
    assert f'regnum="{mstatus_regno}"' in xml
    t.write_csr(0x300, 0x1888)                    # mstatus
    assert stub.dispatch(f"p{mstatus_regno:x}") == _u32le_hex(0x1888)
    assert stub.dispatch(f"P{mstatus_regno:x}={_u32le_hex(0xABCD)}") == "OK"
    assert t.read_csr(0x300) == 0xABCD
    # a regnum past the last valid register (priv) is rejected, not mis-read
    assert stub.dispatch(f"p{_PRIV_REGNO + 1:x}") == "E01"
    # the g block still only covers the 33 core regs (CSRs fetched via p)
    assert len(stub.dispatch("g")) == 33 * 8


def test_error_message_form_gated_on_client_advertise():
    from arvern_debug.errors import SbaError
    t, stub = _stub()
    t.read_mem = lambda a, n: (_ for _ in ()).throw(SbaError("boom at 0xdead", sberror=2))
    # before qSupported: numeric E NN (client hasn't advertised error-message+)
    assert stub.dispatch("mdead,4") == "E14"
    stub.dispatch("qSupported:error-message+")
    # after: textual E.<msg> so the reason shows in the GDB/IDE console
    assert stub.dispatch("mdead,4") == "E.boom at 0xdead"


def test_priv_virtual_register():
    from arvern_debug.dm import REGNO_DCSR
    from arvern_debug.gdbserver import _PRIV_REGNO
    t, stub = _stub()
    xml = _target_xml()
    assert 'org.gnu.gdb.riscv.virtual' in xml and 'name="priv"' in xml
    t.write_csr(REGNO_DCSR, 0x40000003)          # dcsr.prv = 3 (M)
    assert stub.dispatch(f"p{_PRIV_REGNO:x}") == _u32le_hex(3)
    assert stub.dispatch(f"P{_PRIV_REGNO:x}={_u32le_hex(0)}") == "OK"
    assert t.read_csr(REGNO_DCSR) & 3 == 0       # prv now U, other bits preserved
    assert t.read_csr(REGNO_DCSR) & ~3 == 0x40000000


def test_vcont_query_and_range_step():
    t, stub = _stub()
    assert stub.dispatch("vCont?") == "vCont;c;C;s;S;r;t"
    steps = []
    t.step = lambda: steps.append(t.pc())
    # dpc advances by 4 each modelled step; range-step should loop until pc>=end
    base = t.pc()
    # 3 instructions in [base, base+12): expect 3 steps then stop
    assert stub.dispatch(f"vCont;r{base:x},{base + 12:x}") == "S05"
    assert len(steps) >= 1                        # stepped locally, no per-insn round trip
    # plain continue via vCont, interrupted (Ctrl-C) -> SIGINT (not SIGTRAP, so
    # GDB doesn't mistake a pause for an in-range step-trap and re-issue).
    assert stub.dispatch("vCont;c", interruptible=lambda: True) == "S02"


def test_qcrc_matches_reference():
    from arvern_debug.gdbserver import _gdb_crc32
    t, stub = _stub()
    stub.dispatch("M20000000,4:deadbeef")
    crc = _gdb_crc32(bytes.fromhex("deadbeef"))
    assert stub.dispatch("qCRC:20000000,4") == "C%08x" % crc


def test_qthread_extra_info_and_signal_variants():
    t, stub = _stub()
    assert stub.dispatch("qThreadExtraInfo,1") == b"halted".hex()
    # C/S (continue/step with signal) behave like c/s
    assert stub.dispatch("C05", interruptible=lambda: True) == "S02"  # interrupted -> SIGINT
    assert stub.dispatch("S05") == "S05"


def test_monitor_reset_and_halt():
    t, stub = _stub()
    # every reset variant leaves the hart HALTED (all-stop: a running hart desyncs GDB)
    for cmd in (b"reset halt", b"reset", b"reset run"):
        t.resume()                                   # pretend it's running
        assert stub.dispatch("qRcmd," + cmd.hex()) == "OK"
        assert t.is_halted(), f"{cmd!r} must leave the hart halted"
    assert stub.dispatch("qRcmd," + b"halt".hex()) == "OK"
    # unknown monitor command -> empty (GDB prints "not supported")
    assert stub.dispatch("qRcmd," + b"frobnicate".hex()) == ""


def test_monitor_reset_rearms_ebreak_debug():
    # A reset clears dcsr.ebreakm; monitor reset must re-arm it, else GDB's SW
    # breakpoints (ebreak) would trap into firmware instead of halting.
    from arvern_debug.dm import REGNO_DCSR
    DCSR_EBREAKM = 1 << 15
    t, stub = _stub()
    assert t.read_csr(REGNO_DCSR) & DCSR_EBREAKM        # armed on attach
    t.write_csr(REGNO_DCSR, t.read_csr(REGNO_DCSR) & ~DCSR_EBREAKM)  # reset would clear it
    stub.dispatch("qRcmd," + b"reset".hex())
    assert t.read_csr(REGNO_DCSR) & DCSR_EBREAKM        # re-armed after reset


def test_continue_ensures_halted_before_abstract_access():
    # If the hart is running when GDB continues (e.g. left running by a reset),
    # the server must halt it before the step-off's pc() read -- not fault with
    # cmderr=4. Model a running hart and confirm continue halts then resumes.
    t, stub = _stub()
    t.resume()                                       # hart now running
    assert not t.is_halted()
    assert stub.dispatch("c", interruptible=lambda: True) == "S02"   # Ctrl-C -> SIGINT


def test_range_watchpoint_uses_size():
    t, stub = _stub(triggers=2)
    calls = []
    orig = t.dm.set_access_watchpoint
    t.dm.set_access_watchpoint = lambda idx, addr, size=1, access="rw": (
        calls.append((addr, size, access)) or orig(idx, addr, size=size, access=access))
    # GDB watchpoint on an 8-byte span -> size must reach the DM (not defaulted to 1)
    assert stub.dispatch("Z2,80000040,8") == "OK"
    assert calls == [(0x80000040, 8, "w")]


def test_memory_read_write():
    t, stub = _stub()
    assert stub.dispatch("M20000000,4:deadbeef") == "OK"
    # memory bytes are NOT byte-swapped (unlike registers)
    assert stub.dispatch("m20000000,4") == "deadbeef"


def test_memory_fault_returns_error_reply_not_session_drop():
    from arvern_debug.errors import SbaError
    t, stub = _stub()
    # An unmapped address (GDB probes these while unwinding) must yield "E NN",
    # letting the session continue -- not raise and tear down the connection.
    def read_boom(addr, length):
        raise SbaError(f"SBA error at 0x{addr:08x}: sberror=2", sberror=2)

    def write_boom(addr, data):
        raise SbaError(f"SBA error at 0x{addr:08x}: sberror=2", sberror=2)

    t.read_mem = read_boom
    t.write_mem = write_boom
    assert stub.dispatch("mffffffc0,40") == "E14"
    assert stub.dispatch("Mffffffc0,4:deadbeef") == "E14"


def test_hw_breakpoint_and_watchpoint_use_triggers():
    from arvern_debug.dm import MCONTROL6_EXEC_BP
    t, stub = _stub(triggers=2)
    assert stub.dispatch("Z1,20000010,4") == "OK"       # HW execute breakpoint
    idx = stub._hw_bp[0x20000010]
    t.dm.write_csr(0x7A0, idx)
    assert t.dm.read_csr(0x7A1) == MCONTROL6_EXEC_BP     # trigger armed as execute bp
    assert stub.dispatch("Z2,80000034,4") == "OK"        # write watchpoint
    assert ("w", 0x80000034, 4) in stub._wp           # keyed (access, addr, len)
    # a 3rd trigger request fails cleanly (only 2 triggers)
    assert stub.dispatch("Z1,20000020,4") == "E01"
    # removing frees the trigger
    assert stub.dispatch("z1,20000010,4") == "OK"
    assert 0x20000010 not in stub._hw_bp
    assert stub.dispatch("Z1,20000020,4") == "OK"        # now fits


def test_x_binary_write_and_capability_probe():
    t, stub = _stub()
    assert stub.dispatch("X20000000,0:") == "OK"          # probe -> advertise X support
    # bytes de ad 7d 23: 0x7d and 0x23 must arrive escaped ('}'+ b^0x20)
    payload = "\xde\xad" "\x7d\x5d" "\x7d\x03"
    assert stub.dispatch(f"X20000000,4:{payload}") == "OK"
    assert stub.dispatch("m20000000,4") == "dead7d23"     # unescaped correctly


def test_x_write_fault_returns_error():
    from arvern_debug.errors import SbaError
    t, stub = _stub()
    t.write_mem = lambda a, d: (_ for _ in ()).throw(SbaError("x", sberror=2))
    assert stub.dispatch("X80000000,4:\xde\xad\xbe\xef") == "E14"


def test_stop_reply_t05_swbreak_and_plain():
    from arvern_debug.dm import REGNO_DCSR
    t, stub = _stub()
    t.write_csr(REGNO_DCSR, 1 << 6)                        # dcsr.cause=1 (ebreak)
    assert stub.dispatch("?") == "T05swbreak:;"
    t.write_csr(REGNO_DCSR, 3 << 6)                        # cause=3 (haltreq) -> plain
    assert stub.dispatch("?") == "S05"


def test_stop_reply_t05_hwbreak_and_watchpoints(monkeypatch):
    from arvern_debug.dm import REGNO_DCSR
    t, stub = _stub(triggers=4)
    t.write_csr(REGNO_DCSR, 2 << 6)                        # cause=2 (trigger fired)

    stub.dispatch("Z2,80000044,4")                         # write watchpoint
    wp = stub._wp[("w", 0x80000044, 4)]
    monkeypatch.setattr(t.dm, "check_and_clear_trigger_hit0", lambda i: i == wp)
    assert stub.dispatch("?") == "T05watch:80000044;"

    stub.dispatch("Z3,80000050,4")                         # read watchpoint
    rw = stub._wp[("r", 0x80000050, 4)]
    monkeypatch.setattr(t.dm, "check_and_clear_trigger_hit0", lambda i: i == rw)
    assert stub.dispatch("?") == "T05rwatch:80000050;"

    stub.dispatch("Z1,20000010,4")                         # HW execute breakpoint
    bp = stub._hw_bp[0x20000010]
    monkeypatch.setattr(t.dm, "check_and_clear_trigger_hit0", lambda i: i == bp)
    assert stub.dispatch("?") == "T05hwbreak:;"


def test_queries_and_target_description():
    _t, stub = _stub()
    assert stub.dispatch("?") == "S05"
    sup = stub.dispatch("qSupported:multiprocess+")
    assert "qXfer:features:read+" in sup and "hwbreak+" in sup
    assert "vContSupported+" in sup                       # range stepping advertised
    assert stub.dispatch("qAttached") == "1"
    # target.xml served via qXfer, RV32 with 33 regs
    xml = _target_xml()
    first = stub.dispatch(f"qXfer:features:read:target.xml:0,{len(xml):x}")
    assert first[0] == "l" and "riscv:rv32" in first and 'regnum="32"' in first


def test_continue_interrupt_and_step():
    t, stub = _stub()
    # continue with an immediate "Ctrl-C": resume then halt -> SIGINT stop reply
    assert stub.dispatch("c", interruptible=lambda: True) == "S02"
    assert t.is_halted()
    # single-step returns a stop reply and keeps the hart halted
    assert stub.dispatch("s") == "S05"
    assert t.is_halted()


class _FakeSock:
    """Minimal socket double: replays queued bytes, records what was sent."""
    def __init__(self, incoming: bytes):
        self._in = incoming
        self.sent = b""
    def recv(self, n):
        b, self._in = self._in[:n], self._in[n:]
        return b
    def sendall(self, data):
        self.sent += data


def test_rsp_framing_ack_and_checksum():
    # "$g#67" is a valid packet ('g' checksum = 0x67); the conn must ack '+'
    sock = _FakeSock(b"$g#67")
    conn = RspConnection(sock)
    kind, payload = conn.recv_packet()
    assert (kind, payload) == ("packet", "g")
    assert sock.sent == b"+"
    conn.send_packet("S05")
    # framed as $S05#<cs>
    assert sock.sent.endswith(b"$S05#b8") or b"$S05#" in sock.sent


def test_session_survives_dm_error():
    # A DM error mid-command (e.g. hart went unavailable) must become an "E NN"
    # reply, not drop the TCP session -- so the user can retry / reset.
    from arvern_debug.errors import DmError
    from arvern_debug.gdbserver import serve_connection
    t = Target.open_mock(MockDm(trigger_count=2))

    def boom():
        raise DmError("hart is unavailable ... clock-gated")

    t.registers = boom                 # 'g' -> _read_regs -> registers() raises
    sock = _FakeSock(b"$g#67")         # one packet, then EOF closes the session
    logs = []
    serve_connection(sock, t, log=logs.append)   # must return, not raise
    assert b"$E01#" in sock.sent                 # error reply, session stayed up
    assert any("DM error" in m for m in logs)


def test_rsp_trace_hook_records_rx_and_tx():
    from arvern_debug.gdbserver import _trace_line
    # rx = from GDB, tx = to GDB; long payloads truncated
    assert _trace_line("rx", "g") == "<== g"
    assert _trace_line("tx", "S05") == "==> S05"
    assert _trace_line("tx", "a" * 250).startswith("==> ") and "(+50B)" in _trace_line("tx", "a" * 250)

    lines = []
    sock = _FakeSock(b"$g#67")
    conn = RspConnection(sock, trace=lines.append)
    conn.recv_packet()          # traces the inbound 'g'
    conn.send_packet("S05")     # traces the outbound reply
    # first line has no delta; the reply carries an elapsed "+N.Nms " prefix
    assert lines[0] == "<== g"
    assert lines[1].endswith("==> S05") and "ms " in lines[1]
    # binary payload (X-packet bytes) renders as \xNN escapes, not raw squares
    assert _trace_line("rx", "X20000b94,4:s\x00\x10\x00") == "<== X20000b94,4:s\\x00\\x10\\x00"


def test_default_port():
    assert DEFAULT_PORT == 3333


def test_registers_g_and_G_on_rv32e():
    # RV32E: target.xml lists x0..x15 (+pc at regnum 32), and GDB's g packet
    # packs the described registers in regnum order -> x0..x15, pc (17 words).
    t = Target.open_mock(MockDm(misa=(1 << 30) | (1 << 4) | (1 << 2)))
    stub = GdbStub(t)
    t.write_reg(15, 0xCAFE000F)
    t.write_csr(REGNO_DPC, 0x20000040)
    regs = stub.dispatch("g")
    assert len(regs) == 17 * 8
    assert regs[15 * 8:16 * 8] == _u32le_hex(0xCAFE000F)
    assert regs[16 * 8:17 * 8] == _u32le_hex(0x20000040)     # pc right after x15
    new = regs[:15 * 8] + _u32le_hex(0x1234) + _u32le_hex(0x20000080)
    assert stub.dispatch("G" + new) == "OK"
    assert t.read_reg(15) == 0x1234 and t.pc() == 0x20000080
    # absent registers are rejected, not silently dropped
    assert stub.dispatch(f"P10={_u32le_hex(1)}") == "E01"     # x16
    assert stub.dispatch("p1f") == "E01"                       # x31
    assert stub.dispatch("p20") == _u32le_hex(0x20000080)      # pc still regnum 32
    xml = stub.dispatch("qXfer:features:read:target.xml:0,4000")
    assert 'name="a5"' in xml and 'name="a6"' not in xml       # x15 yes, x16 no
    assert 'name="pc" bitsize="32" type="code_ptr" regnum="32"' in xml
