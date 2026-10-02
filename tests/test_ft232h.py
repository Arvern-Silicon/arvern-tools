# SPDX-License-Identifier: BSD-3-Clause
"""FT232H I2C backend tests against a fake pyftdi I2cController (no hardware).

Verifies the backend maps onto pyftdi correctly: clock-stretching + frequency at
configure(), and one DMI write-then-read onto ``I2cPort.exchange(out, readlen)``.
"""

import pytest

pytest.importorskip("pyftdi")

import pyftdi.i2c as pyi2c

from arvern_debug.transport.ft232h import Ft232hI2cBackend, speed_to_hz


def test_speed_to_hz():
    assert speed_to_hz("100k") == 100_000
    assert speed_to_hz("400k") == 400_000
    assert speed_to_hz("1000k") == 1_000_000
    assert speed_to_hz("1m") == 1_000_000        # alias
    with pytest.raises(ValueError):
        speed_to_hz("99k")


def test_backend_maps_onto_pyftdi(monkeypatch):
    calls = {}

    class FakePort:
        def __init__(self, addr):
            self.addr = addr

        def exchange(self, out=b"", readlen=0, **kw):
            calls["exchange"] = (self.addr, bytes(out), readlen)
            return bytes([0xDE, 0xAD, 0xBE, 0xEF, 0x00])[:readlen]

    class FakeCtrl:
        def configure(self, url, **kw):
            calls["configure"] = (url, kw)

        def get_port(self, addr):
            return FakePort(addr)

        def terminate(self):
            calls["terminated"] = True

    monkeypatch.setattr(pyi2c, "I2cController", FakeCtrl)

    b = Ft232hI2cBackend(url="ftdi://ftdi:232h/1", freq=400_000)
    b.open()
    url, kw = calls["configure"]
    assert url == "ftdi://ftdi:232h/1"
    assert kw.get("frequency") == 400_000
    assert kw.get("clockstretching") is True         # the DTM read-phase needs it

    got = b.write_read(0x30, b"\x55\x01\x02", 5)
    assert calls["exchange"] == (0x30, b"\x55\x01\x02", 5)  # combined write-then-read
    assert got == bytes([0xDE, 0xAD, 0xBE, 0xEF, 0x00])

    b.close()
    assert calls.get("terminated") is True


def test_write_read_before_open_raises(monkeypatch):
    from arvern_debug.errors import TransportError
    b = Ft232hI2cBackend()
    with pytest.raises(TransportError):
        b.write_read(0x30, b"\x55", 5)
