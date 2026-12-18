# SPDX-License-Identifier: BSD-3-Clause
"""Z0 software breakpoints planted by the server: the original instruction is
kept, hidden from memory reads, updated by writes over it, and restored when the
session ends -- including when GDB vanishes while the program runs."""

import pytest

from arvern_debug.dm import REGNO_DCSR, REGNO_DPC, WFI_ENCODING
from arvern_debug.errors import SbaError
from arvern_debug.gdbserver import GdbStub, serve_connection
from arvern_debug.mock import MockDm
from arvern_debug.target import Target

BASE = 0x20000000
EBREAK = (0x00100073).to_bytes(4, "little")
C_EBREAK = (0x9002).to_bytes(2, "little")
CODE = bytes.fromhex("13050000" "93050100" "13061000" "93068000")   # 4 instructions


def _stub():
    model = MockDm(trigger_count=2)
    t = Target.open_mock(model)
    t.halt()
    t.write_mem(BASE, CODE)
    return t, model, GdbStub(t)


def _ebreak_hit(model, t, pc):
    """Make the mock look as if the hart executed the ebreak at ``pc``."""
    model.csr[REGNO_DPC] = pc                               # works while running too
    model.halted = True
    model._set_dcsr_cause(1)


def test_z0_plants_ebreak_and_z0_removal_restores():
    t, _m, stub = _stub()
    assert stub.dispatch(f"Z0,{BASE + 4:x},4") == "OK"
    assert t.read_mem(BASE + 4, 4) == EBREAK               # planted in memory
    assert stub.dispatch(f"z0,{BASE + 4:x},4") == "OK"
    assert t.read_mem(BASE, 16) == CODE                    # original back


def test_z0_compressed_kind_plants_c_ebreak():
    t, _m, stub = _stub()
    assert stub.dispatch(f"Z0,{BASE + 2:x},2") == "OK"
    assert t.read_mem(BASE + 2, 2) == C_EBREAK
    assert t.read_mem(BASE, 2) == CODE[:2]                 # neighbour half untouched
    assert t.read_mem(BASE + 4, 4) == CODE[4:8]
    assert stub.dispatch(f"z0,{BASE + 2:x},2") == "OK"
    assert t.read_mem(BASE, 16) == CODE


def test_z0_is_idempotent_and_unknown_removal_is_ok():
    t, _m, stub = _stub()
    assert stub.dispatch(f"Z0,{BASE:x},4") == "OK"
    assert stub.dispatch(f"Z0,{BASE:x},4") == "OK"          # GDB may re-insert
    assert stub._sw_bp[BASE] == CODE[:4]                    # original, not the ebreak
    assert stub.dispatch(f"z0,{BASE + 8:x},4") == "OK"      # never planted -> OK
    assert stub.dispatch(f"z0,{BASE:x},4") == "OK"
    assert t.read_mem(BASE, 4) == CODE[:4]


def test_z0_unsupported_kind_is_an_error():
    _t, _m, stub = _stub()
    assert stub.dispatch(f"Z0,{BASE:x},3").startswith("E")
    assert not stub._sw_bp


def test_z0_read_only_memory_reports_cannot_insert():
    t, _m, stub = _stub()
    real_write = t.write_mem
    t.write_mem = lambda a, d: None                         # ROM: writes vanish
    assert stub.dispatch(f"Z0,{BASE:x},4").startswith("E")
    assert not stub._sw_bp
    t.write_mem = real_write
    assert t.read_mem(BASE, 4) == CODE[:4]


def test_z0_bus_error_reports_error():
    t, _m, stub = _stub()
    t.read_mem = lambda a, n: (_ for _ in ()).throw(SbaError("x", sberror=2))
    assert stub.dispatch(f"Z0,{BASE:x},4") == "E14"
    assert not stub._sw_bp


def test_memory_reads_hide_planted_breakpoints():
    t, _m, stub = _stub()
    stub.dispatch(f"Z0,{BASE + 4:x},4")
    stub.dispatch(f"Z0,{BASE + 10:x},2")
    assert stub.dispatch(f"m{BASE:x},10") == CODE.hex()     # whole block
    assert stub.dispatch(f"m{BASE + 6:x},2") == CODE[6:8].hex()   # partial overlap
    assert stub.dispatch(f"m{BASE + 11:x},3") == CODE[11:14].hex()
    from arvern_debug.gdbserver import _gdb_crc32
    assert stub.dispatch(f"qCRC:{BASE:x},10") == "C%08x" % _gdb_crc32(CODE)


def test_wfi_check_sees_through_a_breakpoint():
    t, _m, stub = _stub()
    t.write_mem(BASE, WFI_ENCODING.to_bytes(4, "little"))
    stub.dispatch(f"Z0,{BASE:x},4")
    assert stub._is_wfi(BASE)


@pytest.mark.parametrize("packet", ["M", "X"])
def test_write_over_breakpoint_updates_saved_original(packet):
    t, _m, stub = _stub()
    stub.dispatch(f"Z0,{BASE + 4:x},4")
    new = bytes.fromhex("b7c50000" "37060100" "b7060200")   # covers the breakpoint
    if packet == "M":
        assert stub.dispatch(f"M{BASE:x},{len(new):x}:{new.hex()}") == "OK"
    else:
        assert stub.dispatch(f"X{BASE:x},{len(new):x}:" + new.decode("latin-1")) == "OK"
    assert t.read_mem(BASE + 4, 4) == EBREAK                 # still planted
    assert stub.dispatch(f"m{BASE:x},c") == new.hex()        # reads show new code
    stub.dispatch(f"z0,{BASE + 4:x},4")
    assert t.read_mem(BASE, 12) == new                       # removal restores NEW code


def test_partial_write_over_breakpoint():
    t, _m, stub = _stub()
    stub.dispatch(f"Z0,{BASE + 4:x},4")
    stub.dispatch(f"M{BASE + 6:x},2:abcd")                   # upper half only
    assert t.read_mem(BASE + 4, 4) == EBREAK
    stub.dispatch(f"z0,{BASE + 4:x},4")
    assert t.read_mem(BASE + 4, 4) == CODE[4:6] + bytes.fromhex("abcd")


def test_resume_from_a_planted_breakpoint_steps_over_it():
    """With always-inserted breakpoints GDB may resume at a planted address: the
    original instruction must run once and the ebreak be re-planted."""
    t, model, stub = _stub()
    stub.dispatch(f"Z0,{BASE:x},4")
    t.write_csr(REGNO_DPC, BASE)
    seen = []
    real_step = t.step

    def step():
        seen.append(t.read_mem(BASE, 4))                     # what the hart executes
        real_step()
    t.step = step
    stub._single_step()
    assert seen == [CODE[:4]]
    assert t.read_mem(BASE, 4) == EBREAK                     # re-planted


def test_detach_restores_code_and_resumes():
    t, _m, stub = _stub()
    stub.dispatch(f"Z0,{BASE:x},4")
    assert stub.dispatch("D") == "OK"
    assert t.read_mem(BASE, 16) == CODE
    assert not t.is_halted()


def test_abrupt_disconnect_while_halted_restores_and_stays_halted():
    t, _m, stub = _stub()
    stub.dispatch(f"Z0,{BASE:x},4")
    stub.release(resume=False)
    assert t.read_mem(BASE, 16) == CODE
    assert t.is_halted()


def test_gdb_gone_mid_run_restores_without_halting():
    t, _m, stub = _stub()
    stub.dispatch(f"Z0,{BASE:x},4")
    t.resume()
    stub._left_running = True
    halts = []
    real_halt = t.halt
    t.halt = lambda: (halts.append(1), real_halt())[1]
    stub.release(resume=False)
    assert t.read_mem(BASE, 16) == CODE                      # restored over SBA
    assert not halts and not t.is_halted()                   # never stopped the program


def test_ebreak_hit_after_gdb_left_is_resumed():
    """GDB vanished mid-run, then the hart hit one of our ebreaks: nobody can
    service that stop, so cleanup restores the code and lets it run on."""
    t, model, stub = _stub()
    stub.dispatch(f"Z0,{BASE + 4:x},4")
    stub._left_running = True
    _ebreak_hit(model, t, BASE + 4)
    stub.release(resume=False)
    assert t.read_mem(BASE, 16) == CODE
    assert not t.is_halted()


def test_ebreak_hit_during_cleanup_is_resumed():
    t, model, stub = _stub()
    stub.dispatch(f"Z0,{BASE + 4:x},4")
    t.resume()
    stub._left_running = True
    real_write = t.write_mem

    def write(addr, data):                                    # hart hits it mid-cleanup
        _ebreak_hit(model, t, BASE + 4)
        real_write(addr, data)
    t.write_mem = write
    stub.release(resume=False)
    assert not t.is_halted()


def test_user_halt_after_gdb_left_is_not_resumed():
    """A halt that is not one of our ebreaks (e.g. a haltreq) is left alone."""
    t, model, stub = _stub()
    stub.dispatch(f"Z0,{BASE + 4:x},4")
    stub._left_running = True
    t.write_csr(REGNO_DCSR, (t.read_csr(REGNO_DCSR) & ~(7 << 6)) | (3 << 6))
    stub.release(resume=False)
    assert t.is_halted()


def test_serve_connection_end_restores_breakpoints():
    import socket
    t, _m, _stub_unused = _stub()
    a, b = socket.socketpair()
    try:
        def frame(p):
            d = p.encode()
            return b"$" + d + b"#" + f"{sum(d) & 0xFF:02x}".encode()
        b.sendall(frame(f"Z0,{BASE:x},4"))
        b.shutdown(socket.SHUT_WR)                           # GDB vanishes
        serve_connection(a, t, log=lambda m: None)
    finally:
        a.close()
        b.close()
    assert t.read_mem(BASE, 16) == CODE
