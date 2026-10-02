# SPDX-License-Identifier: BSD-3-Clause
"""Serial-port auto-detection tests (pyserial enumeration is monkeypatched)."""

from types import SimpleNamespace

import pytest
import serial.tools.list_ports as list_ports

from arvern_debug.errors import ArvernDebugError
from arvern_debug.ports import autodetect_port, list_serial_ports


def _port(device, vid=None, pid=None, description="n/a"):
    return SimpleNamespace(device=device, vid=vid, pid=pid, description=description)


def _fake_comports(monkeypatch, ports):
    monkeypatch.setattr(list_ports, "comports", lambda: list(ports))


def test_single_usb_port_autodetected(monkeypatch):
    _fake_comports(monkeypatch, [
        _port("/dev/cu.usbserial-FTF7TW7E", vid=0x0403, pid=0x6015, description="FT230X"),
        _port("/dev/cu.Bluetooth-Incoming-Port"),   # no vid -> filtered out
    ])
    assert autodetect_port() == "/dev/cu.usbserial-FTF7TW7E"


def test_no_usb_ports_raises_with_context(monkeypatch):
    _fake_comports(monkeypatch, [
        _port("/dev/cu.Bluetooth-Incoming-Port"),
        _port("/dev/cu.debug-console"),
    ])
    with pytest.raises(ArvernDebugError, match="no USB serial ports"):
        autodetect_port()


def test_empty_raises(monkeypatch):
    _fake_comports(monkeypatch, [])
    with pytest.raises(ArvernDebugError, match="no USB serial ports"):
        autodetect_port()


def test_multiple_usb_ports_raise_listing(monkeypatch):
    _fake_comports(monkeypatch, [
        _port("/dev/cu.usbserial-A", vid=0x0403, pid=0x6015, description="FT230X"),
        _port("/dev/cu.usbserial-B", vid=0x10C4, pid=0xEA60, description="CP2102"),
    ])
    with pytest.raises(ArvernDebugError) as ei:
        autodetect_port()
    msg = str(ei.value)
    assert "multiple serial ports" in msg
    assert "/dev/cu.usbserial-A" in msg and "/dev/cu.usbserial-B" in msg


def test_list_serial_ports_usb_filter(monkeypatch):
    _fake_comports(monkeypatch, [
        _port("/dev/cu.z", vid=0x0403, pid=0x6015),
        _port("/dev/cu.a"),                       # no vid
        _port("/dev/cu.m", vid=0x10C4, pid=0xEA60),
    ])
    usb = list_serial_ports(usb_only=True)
    assert [p.device for p in usb] == ["/dev/cu.m", "/dev/cu.z"]  # sorted, USB only
    allp = list_serial_ports(usb_only=False)
    assert len(allp) == 3
