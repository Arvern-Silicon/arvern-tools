"""Option validation and error reporting shared by arvern-loader and
arvern-gdbserver (the same checks arvern-cli has), plus the mock's model of a
hart reset clearing dcsr."""

import pytest

from arvern_debug import gdbserver, loader
from arvern_debug.dm import REGNO_DCSR
from arvern_debug.target import Target

DCSR_EBREAKM = 1 << 15


@pytest.mark.parametrize("argv", [
    ["fw.elf", "-b", "0"],
    ["fw.elf", "--break-baud", "-1"],
    ["fw.elf", "--i2c-addr", "0xA0"],
])
def test_loader_rejects_bad_options(argv):
    with pytest.raises(SystemExit) as exc:
        loader.build_parser().parse_args(argv)
    assert exc.value.code == 2


@pytest.mark.parametrize("argv", [
    ["--cli", "-b", "0"],
    ["--cli", "--break-baud", "0"],
    ["--cli", "--i2c-addr", "0x80"],
])
def test_gdbserver_rejects_bad_options(argv):
    with pytest.raises(SystemExit) as exc:
        gdbserver.build_parser().parse_args(argv)
    assert exc.value.code == 2


def test_loader_missing_file_fails_before_connecting(monkeypatch, capsys):
    def _no_link(*a, **k):
        raise AssertionError("must not connect")

    monkeypatch.setattr(loader, "resolve_link", _no_link)
    assert loader.main(["/nonexistent/fw.elf", "-p", "/dev/fake"]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_loader_value_error_is_reported_not_raised(monkeypatch, capsys, tmp_path):
    img = tmp_path / "fw.bin"
    img.write_bytes(b"\x13\x00\x00\x00")
    monkeypatch.setattr(loader, "resolve_link", lambda *a: ("/dev/fake", "usb-iss", False))

    def _open(*a, **k):
        raise ValueError("baud 40 out of USB-ISS serial range")

    monkeypatch.setattr(loader.Target, "open_link", staticmethod(_open))
    assert loader.main([str(img)]) == 2
    assert "out of USB-ISS serial range" in capsys.readouterr().err


def test_mock_hart_reset_clears_ebreakm():
    """An ndmreset resets dcsr, so a debugger must re-arm ebreakm afterwards."""
    t = Target.open_mock()
    t.halt()
    t.dm.enable_ebreak_debug()
    assert t.read_csr(REGNO_DCSR) & DCSR_EBREAKM
    t.dm.reset_halt()
    assert not t.read_csr(REGNO_DCSR) & DCSR_EBREAKM
