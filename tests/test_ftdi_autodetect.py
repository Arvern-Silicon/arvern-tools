# SPDX-License-Identifier: BSD-3-Clause
"""FTDI fast-transport auto-detection and fallback (no libusb / no hardware).

These test the *selector* -- which transport gets chosen and that any fast-path
failure degrades to the standard VCP transport -- with the FTDI open path mocked.
"""

import arvern_debug.ports as ports
from arvern_debug.errors import TransportError
from arvern_debug.target import Target
from arvern_debug.transport.ftdi import FtdiUartTransport
from arvern_debug.transport.uart import UartTransport


class _PortInfo:
    def __init__(self, device, vid, pid=0x6015, serial_number="FTX123"):
        self.device = device
        self.vid = vid
        self.pid = pid
        self.serial_number = serial_number


def test_ftdi_url_only_for_ftdi_vid(monkeypatch):
    monkeypatch.setattr(
        "serial.tools.list_ports.comports",
        lambda: [_PortInfo("/dev/ftdi", ports.FTDI_VID),
                 _PortInfo("/dev/cp210x", 0x10C4)])
    assert ports.ftdi_url_for_device("/dev/ftdi") == \
        "ftdi://0x0403:0x6015:FTX123/1"
    assert ports.ftdi_url_for_device("/dev/cp210x") is None      # not FTDI
    assert ports.ftdi_url_for_device("/dev/nope") is None        # unknown


def _log_sink():
    lines = []
    return lines, lines.append


def test_selector_uses_ftdi_when_available(monkeypatch):
    monkeypatch.setattr(ports, "ftdi_url_for_device", lambda d: "ftdi://x/1")
    monkeypatch.setattr(FtdiUartTransport, "open", lambda self: None)  # pretend libusb ok
    lines, log = _log_sink()
    t = Target._make_uart_transport("/dev/ftdi", 500000, 300, 1.0, "auto", log)
    assert isinstance(t, FtdiUartTransport)
    assert any("fast mode enabled" in m for m in lines)


def test_selector_falls_back_when_ftdi_open_fails(monkeypatch):
    monkeypatch.setattr(ports, "ftdi_url_for_device", lambda d: "ftdi://x/1")

    def boom(self):
        raise TransportError("libusb: device busy (VCP driver holds it)")

    monkeypatch.setattr(FtdiUartTransport, "open", boom)
    lines, log = _log_sink()
    t = Target._make_uart_transport("/dev/ftdi", 500000, 300, 1.0, "auto", log)
    assert isinstance(t, UartTransport) and not isinstance(t, FtdiUartTransport)
    assert any("unavailable" in m and "standard driver" in m for m in lines)


def test_selector_standard_for_non_ftdi(monkeypatch):
    monkeypatch.setattr(ports, "ftdi_url_for_device", lambda d: None)  # e.g. CP210x
    lines, log = _log_sink()
    t = Target._make_uart_transport("/dev/cp210x", 500000, 300, 1.0, "auto", log)
    assert type(t) is UartTransport
    assert lines == []                                   # silent: nothing to report


class _FakeFtdiSer:
    """Serial double recording break_condition toggles and baudrate touches."""
    def __init__(self):
        self.baudrate = 500000
        self.events = []
        self._bc = False

    @property
    def break_condition(self):
        return self._bc

    @break_condition.setter
    def break_condition(self, v):
        self._bc = v
        self.events.append(("break", v))

    def reset_input_buffer(self):
        self.events.append(("flush", None))


def test_ftdi_break_is_native_not_baud_swap():
    # The baud-swap break wedges the DTM over libusb; the FTDI transport must use
    # a native break condition and never touch the baudrate.
    t = FtdiUartTransport("/dev/ftdi", "ftdi://x/1", baud=500000, break_baud=300)
    ser = _FakeFtdiSer()
    t._ser = ser
    t._break()
    assert ("break", True) in ser.events and ("break", False) in ser.events
    assert ser.baudrate == 500000                # baudrate left untouched (no swap)
    assert ser.events[-1] == ("flush", None)     # input flushed after the break


def test_selector_fast_off_skips_ftdi_entirely(monkeypatch):
    called = {"probed": False}

    def probe(d):
        called["probed"] = True
        return "ftdi://x/1"

    monkeypatch.setattr(ports, "ftdi_url_for_device", probe)
    lines, log = _log_sink()
    t = Target._make_uart_transport("/dev/ftdi", 500000, 300, 1.0, "off", log)
    assert type(t) is UartTransport
    assert called["probed"] is False                     # fast disabled -> no probe
