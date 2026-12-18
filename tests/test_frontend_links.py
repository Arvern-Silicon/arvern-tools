# SPDX-License-Identifier: BSD-3-Clause
"""Front-end link selection, without hardware or Qt.

Covers the shared ``-p/--port`` + ``--adapter`` policy (:func:`resolve_link`) as
seen by ``arvern-cli``, ``arvern-loader`` and ``arvern-gdbserver``, the
gdbserver's headless fallback when PySide6 is absent, the CLI's ``--slow`` /
``--break-baud``, and the GUIs' Qt-free link-picker mapping.
"""

import sys

import pytest

from arvern_debug import ports
from arvern_debug.errors import ArvernDebugError
from arvern_debug.gui.links import (LIBUSB_KEYS, LINKS, link_key, link_port,
                                    split_link_key)
from arvern_debug.ports import resolve_link
from arvern_debug.target import Target


def _no_ports(*_a, **_k):
    raise ArvernDebugError("no USB serial ports detected; connect the board "
                           "or pass -p/--port")


def _must_not_autodetect(*_a, **_k):
    raise AssertionError("autodetect_port() must not run for this link")


# -- resolve_link --------------------------------------------------------------
def test_explicit_port_is_used_as_given(monkeypatch):
    monkeypatch.setattr(ports, "autodetect_port", _must_not_autodetect)
    assert resolve_link("uart", "/dev/ttyUSB3") == ("/dev/ttyUSB3", "auto", False)


@pytest.mark.parametrize("port", [None, "auto"])
def test_uart_port_autodetects(monkeypatch, port):
    monkeypatch.setattr(ports, "autodetect_port", lambda *a: "/dev/cu.usbserial-X")
    assert resolve_link("uart", port) == ("/dev/cu.usbserial-X", "auto", True)


def test_jtag_needs_no_serial_port(monkeypatch):
    monkeypatch.setattr(ports, "autodetect_port", _must_not_autodetect)
    assert resolve_link("jtag", None) == (None, "auto", False)


def test_i2c_ft232h_needs_no_serial_port(monkeypatch):
    monkeypatch.setattr(ports, "autodetect_port", _must_not_autodetect)
    assert resolve_link("i2c", "auto", "ft232h") == (None, "ft232h", False)


def test_i2c_auto_detected_ft232h_needs_no_serial_port(monkeypatch):
    monkeypatch.setattr(ports, "autodetect_port", _must_not_autodetect)
    monkeypatch.setattr(ports, "detect_adapter", lambda t: "ft232h")
    assert resolve_link("i2c", None, "auto") == (None, "ft232h", False)


def test_i2c_usb_iss_uses_the_serial_port(monkeypatch):
    monkeypatch.setattr(ports, "detect_adapter", lambda t: "usb-iss")
    monkeypatch.setattr(ports, "autodetect_port", lambda *a: "/dev/cu.usbmodemISS")
    assert resolve_link("i2c", None) == ("/dev/cu.usbmodemISS", "usb-iss", True)


def test_planned_transport_left_to_open_link(monkeypatch):
    monkeypatch.setattr(ports, "autodetect_port", _must_not_autodetect)
    port, _adapter, _det = resolve_link("cjtag", None)
    assert port is None
    with pytest.raises(ArvernDebugError, match="J-Link"):
        Target.open_link("cjtag", port=port)


# -- arvern-gdbserver ----------------------------------------------------------
def _headless_gdbserver(monkeypatch, seen):
    from arvern_debug import gdbserver as gs

    def fake_open_link(transport, **kw):
        seen.update(kw, transport=transport)
        return Target.open_mock()

    monkeypatch.setattr(gs.Target, "open_link", staticmethod(fake_open_link))
    monkeypatch.setattr(gs, "serve", lambda *a, **k: None)
    return gs


@pytest.mark.parametrize("argv", [["--cli"], ["--cli", "-p", "auto"]])
def test_gdbserver_autodetects_the_port(monkeypatch, capsys, argv):
    seen = {}
    gs = _headless_gdbserver(monkeypatch, seen)
    monkeypatch.setattr(ports, "autodetect_port", lambda *a: "/dev/cu.usbserial-X")
    assert gs.main(argv) == 0
    assert seen["port"] == "/dev/cu.usbserial-X"
    assert "auto-detected port: /dev/cu.usbserial-X" in capsys.readouterr().err


def test_gdbserver_missing_port_is_a_clean_error(monkeypatch, capsys):
    seen = {}
    gs = _headless_gdbserver(monkeypatch, seen)
    monkeypatch.setattr(ports, "autodetect_port", _no_ports)
    assert gs.main(["--cli"]) == 2
    err = capsys.readouterr().err
    assert "error: no USB serial ports detected" in err
    assert "Traceback" not in err
    assert seen == {}                                  # never tried to open a link


def test_gdbserver_jtag_passes_no_port(monkeypatch):
    seen = {}
    gs = _headless_gdbserver(monkeypatch, seen)
    monkeypatch.setattr(ports, "autodetect_port", _must_not_autodetect)
    assert gs.main(["--cli", "--transport", "jtag"]) == 0
    assert seen["transport"] == "jtag" and seen["port"] is None


def test_gdbserver_without_pyside6_falls_back_to_headless(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "PySide6", None)  # find_spec -> None
    seen = {}
    gs = _headless_gdbserver(monkeypatch, seen)
    monkeypatch.setattr(ports, "autodetect_port", lambda *a: "/dev/cu.usbserial-X")
    assert gs.main([]) == 0                             # bare launch, no GUI possible
    err = capsys.readouterr().err
    assert "pip install '.[gui]'" in err and "headless" in err
    assert seen["port"] == "/dev/cu.usbserial-X"


def test_gdbserver_explicit_gui_without_pyside6_is_an_error(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "PySide6", None)
    seen = {}
    gs = _headless_gdbserver(monkeypatch, seen)
    assert gs.main(["--gui"]) == 1
    assert "pip install '.[gui]'" in capsys.readouterr().err
    assert seen == {}


# -- arvern-cli ----------------------------------------------------------------
def _cli_capture(monkeypatch, seen):
    from arvern_debug import cli

    def fake_open_link(transport, **kw):
        seen.update(kw, transport=transport)
        return Target.open_mock()

    monkeypatch.setattr(cli.Target, "open_link", staticmethod(fake_open_link))
    return cli


def test_cli_accepts_slow_and_break_baud(monkeypatch):
    seen = {}
    cli = _cli_capture(monkeypatch, seen)
    assert cli.main(["-p", "/dev/fake", "--slow", "--break-baud", "150", "info"]) == 0
    assert seen["fast"] == "off" and seen["break_baud"] == 150


def test_cli_fast_mode_by_default(monkeypatch):
    seen = {}
    cli = _cli_capture(monkeypatch, seen)
    assert cli.main(["-p", "/dev/fake", "info"]) == 0
    assert seen["fast"] == "auto" and seen["break_baud"] == 300


def test_cli_missing_port_is_a_clean_error(monkeypatch, capsys):
    seen = {}
    cli = _cli_capture(monkeypatch, seen)
    monkeypatch.setattr(ports, "autodetect_port", _no_ports)
    assert cli.main(["info"]) == 2
    assert "error: no USB serial ports detected" in capsys.readouterr().err


def test_cli_i2c_ft232h_skips_port_autodetect(monkeypatch):
    seen = {}
    cli = _cli_capture(monkeypatch, seen)
    monkeypatch.setattr(ports, "autodetect_port", _must_not_autodetect)
    assert cli.main(["--transport", "i2c", "--adapter", "ft232h", "info"]) == 0
    assert seen["port"] is None and seen["adapter"] == "ft232h"


def test_loader_i2c_ft232h_skips_port_autodetect(monkeypatch, tmp_path):
    from arvern_debug import loader

    seen = {}

    def fake_open_link(transport, **kw):
        seen.update(kw, transport=transport)
        return Target.open_mock()

    monkeypatch.setattr(loader.Target, "open_link", staticmethod(fake_open_link))
    monkeypatch.setattr(ports, "autodetect_port", _must_not_autodetect)
    fw = tmp_path / "fw.bin"
    fw.write_bytes(b"\x13\x00\x00\x00")
    assert loader.main([str(fw), "--transport", "i2c", "--adapter", "ft232h",
                        "--no-progress", "--no-run"]) == 0
    assert seen["port"] is None and seen["adapter"] == "ft232h"


# -- GUI link picker (Qt-free) -------------------------------------------------
def test_every_link_pair_has_a_picker_item():
    pairs = {(t, a) for _l, _k, t, a in LINKS}
    assert {("uart", "usb-iss"), ("i2c", "usb-iss"), ("i2c", "ft232h"),
            ("jtag", "ft232h")} <= pairs
    assert len({k for _l, k, _t, _a in LINKS}) == len(LINKS)   # keys unique


@pytest.mark.parametrize("transport,adapter,key", [
    ("uart", None, "uart"),
    ("uart", "auto", "uart"),
    ("uart", "generic", "uart"),
    ("uart", "usb-iss", "uart-usbiss"),
    ("uart-usbiss", None, "uart-usbiss"),
    ("i2c", None, "i2c"),
    ("i2c", "usb-iss", "i2c"),
    ("i2c", "ft232h", "i2c-ft232h"),
    ("jtag", "ft232h", "jtag"),
    (None, "ft232h", None),
])
def test_link_key_folds_flags(transport, adapter, key):
    assert link_key(transport, adapter) == key


def test_split_link_key():
    assert split_link_key("i2c-ft232h") == ("i2c", "ft232h")
    assert split_link_key("i2c") == ("i2c", "usb-iss")
    assert split_link_key("uart-usbiss") == ("uart", "usb-iss")
    assert split_link_key(None) == ("uart", "auto")


def test_link_port_ignores_serial_ports_for_ft232h_links():
    assert set(LIBUSB_KEYS) == {"i2c-ft232h", "jtag"}
    assert link_port("i2c-ft232h", "mock") == ""
    assert link_port("jtag", "/dev/cu.usbserial-X") == ""
    assert link_port("jtag", "ftdi://ftdi:232h:FT1/1") == "ftdi://ftdi:232h:FT1/1"
    assert link_port("i2c", "/dev/cu.usbmodemISS") == "/dev/cu.usbmodemISS"
    assert link_port("uart", "mock") == "mock"


class _FakeCombo:
    """Duck-typed editable QComboBox: items + the edit text."""

    def __init__(self, items, index, text=None):
        self._items, self._index = items, index
        self._text = items[index][0] if text is None else text

    def currentText(self):
        return self._text

    def currentIndex(self):
        return self._index

    def itemText(self, i):
        return self._items[i][0]

    def itemData(self, i):
        return self._items[i][1]


def test_combo_port_prefers_typed_text():
    from arvern_debug.gui.links import combo_port

    items = [("/dev/cu.usbserial-X  FT232R [0403:6001]", "/dev/cu.usbserial-X"),
             ("mock (no hardware)", "mock")]
    assert combo_port(_FakeCombo(items, 0)) == "/dev/cu.usbserial-X"
    assert combo_port(_FakeCombo(items, 1)) == "mock"
    assert combo_port(_FakeCombo(items, 1, "ftdi://ftdi:232h:X/1")) == "ftdi://ftdi:232h:X/1"
    assert combo_port(_FakeCombo(items, 0, " /dev/ttyUSB7 ")) == "/dev/ttyUSB7"
