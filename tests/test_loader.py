# SPDX-License-Identifier: BSD-3-Clause
"""arvern-loader front-end tests: exercise the load/run flow against the mock DTM.

The loader's ``_load`` takes a Target + parsed args, so we drive it directly with
a mock-backed Target and a SimpleNamespace of args -- no serial port needed. The
ELF images are the same hand-built RV32 fixtures used by test_elf.
"""

from types import SimpleNamespace

import pytest

from arvern_debug.loader import build_parser, _load
from arvern_debug.target import Target
from tests.test_elf import build_elf32


def _args(file, **over):
    base = dict(file=str(file), addr=0x20000000, no_verify=False, no_run=False,
                no_progress=True)
    base.update(over)
    return SimpleNamespace(**base)


def _write(tmp_path, name, blob):
    path = tmp_path / name
    path.write_bytes(blob)
    return path


def test_load_elf_and_run(tmp_path):
    payload = bytes(range(48))
    elf = _write(tmp_path, "fw.elf",
                 build_elf32([(0x20000000, payload, len(payload))], entry=0x20000000))
    t = Target.open_mock()
    rc = _load(t, _args(elf))
    assert rc == 0
    assert not t.is_halted()          # default = reset & run -> hart running
    # load ran with verify=True (would have raised on mismatch); re-halt to
    # read back (SBA requires a halted hart -- reset left it running).
    t.halt()
    assert t.read_mem(0x20000000, len(payload)) == payload
    t.close()


def test_load_elf_no_run_leaves_halted(tmp_path):
    elf = _write(tmp_path, "fw.elf", build_elf32([(0x20000000, b"\xaa\xbb\xcc\xdd", 4)]))
    t = Target.open_mock()
    rc = _load(t, _args(elf, no_run=True))
    assert rc == 0
    assert t.is_halted()              # --no-run -> stays halted
    t.close()


def test_load_elf_starts_at_entry_point(tmp_path):
    # The ELF entry (0x20000010) is not the reset vector: after load the hart
    # must resume from e_entry, and resethaltreq must not stay armed.
    from arvern_debug.dm import REGNO_DPC
    payload = bytes(64)
    elf = _write(tmp_path, "fw.elf",
                 build_elf32([(0x20000000, payload, len(payload))], entry=0x20000010))
    from arvern_debug.mock import MockDm
    model = MockDm()
    t = Target.open_mock(model)
    t.halt()
    t.write_csr(REGNO_DPC, 0x12345678)
    writes = []
    orig = t.write_csr
    t.write_csr = lambda csr, v: (writes.append((csr, v)), orig(csr, v))[1]
    assert _load(t, _args(elf)) == 0
    assert (REGNO_DPC, 0x20000010) in writes
    assert not t.is_halted()                  # running
    assert not model.resethaltreq             # a later board reset won't halt
    t.close()


def test_load_elf_no_run_sets_dpc_to_entry(tmp_path):
    from arvern_debug.dm import REGNO_DPC
    elf = _write(tmp_path, "fw.elf",
                 build_elf32([(0x20000000, bytes(16), 16)], entry=0x20000008))
    t = Target.open_mock()
    t.halt()
    t.write_csr(REGNO_DPC, 0x12345678)
    assert _load(t, _args(elf, no_run=True)) == 0
    assert t.is_halted()
    assert t.pc() == 0x20000008               # GDB/resume starts at e_entry
    t.close()


def test_load_raw_binary_at_addr(tmp_path):
    blob = b"\x11\x22\x33\x44\x55\x66\x77\x88"
    bin_ = _write(tmp_path, "app.bin", blob)
    t = Target.open_mock()
    rc = _load(t, _args(bin_, addr=0x20000100))
    assert rc == 0
    assert not t.is_halted()
    t.halt()
    assert t.read_mem(0x20000100, len(blob)) == blob
    t.close()


def test_verify_disabled_still_loads(tmp_path):
    blob = b"\xde\xad\xbe\xef"
    bin_ = _write(tmp_path, "app.bin", blob)
    t = Target.open_mock()
    rc = _load(t, _args(bin_, no_verify=True))
    assert rc == 0
    t.halt()
    assert t.read_mem(0x20000000, 4) == blob
    t.close()


# -- parser wiring ------------------------------------------------------------
def test_parser_defaults():
    args = build_parser().parse_args(["-p", "/dev/null", "fw.elf"])
    assert args.file == "fw.elf"
    assert args.addr == 0x20000000
    assert args.break_baud == 300
    assert args.no_run is False
    assert args.no_verify is False


def test_parser_flags():
    args = build_parser().parse_args(
        ["-p", "COM4", "app.bin", "--addr", "0x80000000",
         "--no-run", "--no-verify", "--break-baud", "600"]
    )
    assert args.addr == 0x80000000
    assert args.no_run is True
    assert args.no_verify is True
    assert args.break_baud == 600


def test_parser_port_optional_defaults_none():
    # port is optional: omitting it selects auto-detect (resolved at open).
    args = build_parser().parse_args(["fw.elf"])
    assert args.port is None


def test_fmt_duration():
    from arvern_debug.loader import _fmt_duration
    assert _fmt_duration(0.0123).endswith(" ms")
    assert _fmt_duration(0.5) == "500 ms"
    assert _fmt_duration(1.5) == "1.50 s"


def test_load_prints_load_time(tmp_path, capsys):
    blob = b"\xde\xad\xbe\xef" * 8
    bin_ = _write(tmp_path, "app.bin", blob)
    t = Target.open_mock()
    _load(t, _args(bin_))
    out = capsys.readouterr().out
    assert "load time:" in out
    t.close()


def test_parser_transport_default_uart():
    args = build_parser().parse_args(["-p", "/dev/null", "fw.elf"])
    assert args.transport == "uart"


def test_parser_accepts_planned_transport():
    # A planned transport parses (choice is valid) but is rejected at open time
    # with a clear message -- see test_open_link_* below.
    args = build_parser().parse_args(["-p", "/dev/null", "fw.elf", "--transport", "cjtag"])
    assert args.transport == "cjtag"


def test_parser_rejects_unknown_transport():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["-p", "/dev/null", "fw.elf", "--transport", "usb"])


# -- transport dispatch seam --------------------------------------------------
def test_open_link_planned_transport_raises():
    from arvern_debug.errors import ArvernDebugError

    with pytest.raises(ArvernDebugError, match="not implemented yet"):
        Target.open_link("cjtag", port="/dev/null")  # uart/i2c/jtag wired; cjtag still planned


def test_open_link_unknown_transport_raises():
    from arvern_debug.errors import ArvernDebugError

    with pytest.raises(ArvernDebugError, match="unknown transport"):
        Target.open_link("usb", port="/dev/null")
