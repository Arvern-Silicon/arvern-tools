# SPDX-License-Identifier: BSD-3-Clause
"""Adapter auto-detection + (transport, adapter) validation (no hardware).

Fakes ``serial.tools.list_ports.comports`` so detection is exercised against
scripted USB-device lists, and pins the pyftdi libusb enumeration to empty so the
result never depends on what's actually plugged into the test machine.
"""

import pytest

import serial.tools.list_ports as _lp

from arvern_debug.errors import ArvernDebugError
from arvern_debug.ports import detect_adapter
from arvern_debug.target import Target


class _Port:
    def __init__(self, vid=None, pid=None, product=None, device="/dev/fake"):
        self.vid, self.pid, self.product, self.device = vid, pid, product, device
        self.description = product


# Real USB signatures (USB-ISS read off hardware; FTDI/FT232H are well-known).
USB_ISS = _Port(0x04D8, 0xFFEE, "USB-ISS.", "/dev/cu.usbmodemX")
FT232H  = _Port(0x0403, 0x6014, "Single RS232-HS", "/dev/cu.usbserialFT")
FT232R  = _Port(0x0403, 0x6001, "FT232R USB UART", "/dev/cu.usbserialR")
CP210X  = _Port(0x10C4, 0xEA60, "CP2102 UART", "/dev/cu.SLAB")


@pytest.fixture
def ports(monkeypatch):
    """Yield a mutable list the tests fill; detection sees exactly it."""
    state = []
    monkeypatch.setattr(_lp, "comports", lambda: list(state))
    try:  # keep FT232H detection driven only by the fake comports list
        import pyftdi.ftdi as _f
        monkeypatch.setattr(_f.Ftdi, "list_devices", staticmethod(lambda: []))
    except Exception:
        pass
    return state


# -- UART ---------------------------------------------------------------------
def test_uart_detects_usb_iss(ports):
    ports.append(USB_ISS)
    assert detect_adapter("uart") == "usb-iss"


def test_uart_detects_generic_ftdi(ports):
    ports.append(FT232R)
    assert detect_adapter("uart") == "generic"


def test_uart_generic_serial_non_ftdi(ports):
    ports.append(CP210X)                       # not a USB-ISS -> generic path
    assert detect_adapter("uart") == "generic"


def test_uart_ambiguous_usb_iss_plus_direct(ports):
    ports.extend([USB_ISS, FT232R])
    with pytest.raises(ArvernDebugError, match="ambiguous"):
        detect_adapter("uart")


# -- I2C ----------------------------------------------------------------------
def test_i2c_detects_usb_iss(ports):
    ports.append(USB_ISS)
    assert detect_adapter("i2c") == "usb-iss"


def test_i2c_detects_ft232h(ports):
    ports.append(FT232H)
    assert detect_adapter("i2c") == "ft232h"


def test_i2c_ambiguous(ports):
    ports.extend([USB_ISS, FT232H])
    with pytest.raises(ArvernDebugError, match="ambiguous"):
        detect_adapter("i2c")


def test_i2c_none(ports):
    ports.append(CP210X)                       # a plain serial adapter can't do I2C
    with pytest.raises(ArvernDebugError, match="no I2C adapter"):
        detect_adapter("i2c")


# -- JTAG ---------------------------------------------------------------------
def test_jtag_detects_ft232h(ports):
    ports.append(FT232H)
    assert detect_adapter("jtag") == "ft232h"


def test_jtag_none(ports):
    ports.append(USB_ISS)
    with pytest.raises(ArvernDebugError, match="no FT232H"):
        detect_adapter("jtag")


# -- open_link validation / auto wiring ---------------------------------------
def test_open_link_rejects_impossible_pair():
    # ft232h can't drive UART in-tool -> rejected before any hardware access.
    with pytest.raises(ArvernDebugError, match="can't drive transport"):
        Target.open_link("uart", port="/dev/fake", adapter="ft232h")


def test_open_link_auto_uses_detection(monkeypatch):
    # adapter='auto' routes through detect_adapter; its error propagates.
    import arvern_debug.ports as ports_mod

    def _boom(_transport):
        raise ArvernDebugError("no adapter for the test")

    monkeypatch.setattr(ports_mod, "detect_adapter", _boom)
    with pytest.raises(ArvernDebugError, match="no adapter for the test"):
        Target.open_link("i2c", port=None, adapter="auto")


# -- T7: an explicit port names its adapter; no bus-wide detection -------------
def test_adapter_for_explicit_port(ports):
    from arvern_debug.ports import adapter_for_port
    ports.extend([USB_ISS, FT232R, FT232H])
    assert adapter_for_port("uart", FT232R.device) == "generic"
    assert adapter_for_port("uart", USB_ISS.device) == "usb-iss"
    assert adapter_for_port("uart", "/dev/pts/7") == "generic"       # pty, unlisted
    assert adapter_for_port("i2c", USB_ISS.device) == "usb-iss"
    assert adapter_for_port("i2c", "ftdi://ftdi:232h/1") == "ft232h"
    assert adapter_for_port("jtag", "ftdi://ftdi:232h/1") == "ft232h"
    assert adapter_for_port("uart", None) is None
    assert adapter_for_port("uart", "auto") is None


def test_open_link_explicit_port_skips_ambiguous_detection(ports, monkeypatch):
    # USB-ISS + FT232R both plugged: detect_adapter("uart") would be ambiguous,
    # but -p names the FT232R, so the generic UART path is used.
    ports.extend([USB_ISS, FT232R])
    seen = {}

    def _open_uart(port, adapter="auto", **kw):
        seen["adapter"] = adapter
        return "target"

    monkeypatch.setattr(Target, "open_uart", staticmethod(_open_uart))
    assert Target.open_link("uart", port=FT232R.device, adapter="auto") == "target"
    assert seen["adapter"] == "generic"


def test_autodetect_port_filters_by_adapter(ports):
    from arvern_debug.ports import autodetect_port
    ports.extend([USB_ISS, FT232R])
    assert autodetect_port("usb-iss") == USB_ISS.device
    assert autodetect_port("generic") == FT232R.device
    with pytest.raises(ArvernDebugError, match="multiple"):
        autodetect_port()
