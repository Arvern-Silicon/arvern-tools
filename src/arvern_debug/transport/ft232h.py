# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.transport.ft232h
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""FT232H (MPSSE) backend(s) for the aRVern DTM -- e.g. an Adafruit FT232H breakout.

The FT232H is an FTDI USB **High-Speed** multi-protocol chip. Via pyftdi's MPSSE
(over libusb) it is an I2C / SPI / JTAG master; it also does plain UART. This
module provides the **I2C** master backend. The other two protocols:

* **UART** already works with no new code -- the FT232H is just another FTDI chip,
  so the standard FTDI fast path (:mod:`arvern_debug.transport.ftdi`) drives it as
  a low-latency UART when it enumerates as a serial port. Being USB High-Speed, it
  should also beat the FT232R on the per-round-trip latency wall (see
  ``doc/performance.md``).
* **JTAG** (to the RISC-V-standard JTAG DTM) is a separate transport -- planned.

I2C mapping: one aRVern DMI transaction is a combined write-then-read with a
repeated START, which is exactly pyftdi's ``I2cPort.exchange(out, readlen)``.
Clock stretching is enabled so the DTM's read-phase SCL-hold (``ST_READ_LOAD``)
is honoured -- the same requirement the USB-ISS backend meets with a HW I2C mode.

Wiring note: clock stretching needs **D7 (ADBUS7) jumpered to D0 (SCL)** --
pyftdi senses the stretched SCL on AD7; without it the hold is ignored and reads
return garbage. SDA is D1 (out) + D2 (in) tied together.

MPSSE is libusb, NOT a COM port -- the device is a pyftdi URL
(``ftdi://ftdi:232h/1`` = the first FT232H), not a ``/dev`` path. libusb access
is out-of-box on macOS; Linux needs a udev rule; Windows needs a WinUSB/libusbK
driver (Zadig).
"""

from __future__ import annotations

import logging

from ..errors import TransportError
from .i2c import I2cBackend

_log = logging.getLogger("arvern_debug.i2c.ft232h")

#: Default pyftdi device URL: the first FT232H on the bus.
DEFAULT_URL = "ftdi://ftdi:232h/1"

#: I2C speed key -> SCL frequency (Hz). Accepted as ``--i2c-speed``.
I2C_SPEED_HZ = {"100k": 100_000, "400k": 400_000, "1000k": 1_000_000}


def speed_to_hz(speed) -> int:
    """Map a speed key ('100k'/'400k'/'1000k', or '1m') to an SCL frequency."""
    key = str(speed).strip().lower().replace("hz", "")
    if key in ("1m", "1000k"):
        key = "1000k"
    hz = I2C_SPEED_HZ.get(key)
    if hz is None:
        raise ValueError(f"unknown I2C speed {speed!r} "
                         f"(pick one of {', '.join(I2C_SPEED_HZ)})")
    return hz


class Ft232hI2cBackend(I2cBackend):
    """I2C master over an FT232H (MPSSE) via pyftdi. Drop-in :class:`I2cBackend`."""

    name = "ft232h"

    def __init__(self, url=DEFAULT_URL, freq=400_000, timeout=1.0):
        self.url = url or DEFAULT_URL
        self.freq = int(freq)
        self.timeout = float(timeout)
        self._ctrl = None
        self._ports = {}          # addr7 -> I2cPort (cached)

    def open(self) -> None:
        if self._ctrl is not None:
            return
        try:
            from pyftdi.i2c import I2cController
        except ImportError as exc:
            raise TransportError(
                "FT232H I2C needs pyftdi -- install the 'ftdi' extra "
                "(pip install '.[ftdi]' in the arvern-tools checkout)") from exc
        ctrl = I2cController()
        try:
            # clockstretching=True: the DTM holds SCL low during its read phase
            # until the DMI op completes -- the master must wait it out.
            ctrl.configure(self.url, frequency=self.freq, clockstretching=True)
        except Exception as exc:
            raise TransportError(
                f"could not open FT232H I2C on {self.url!r}: {exc} "
                "(check the URL, libusb access, and that no other process holds "
                "the device)") from exc
        self._ctrl = ctrl
        _log.debug("FT232H I2C up on %s @ %d Hz (clock stretching on)",
                   self.url, self.freq)

    def close(self) -> None:
        if self._ctrl is not None:
            try:
                self._ctrl.terminate()
            finally:
                self._ctrl = None
                self._ports.clear()

    def write_read(self, addr7: int, out: bytes, read_len: int) -> bytes:
        if self._ctrl is None:
            raise TransportError("FT232H I2C backend used before open()")
        addr7 &= 0x7F
        port = self._ports.get(addr7)
        if port is None:
            port = self._ports[addr7] = self._ctrl.get_port(addr7)
        try:
            # exchange(): write `out`, repeated START, read `read_len` -> one
            # combined transaction, exactly the DMI write-then-read shape.
            return bytes(port.exchange(out=bytes(out), readlen=read_len))
        except Exception as exc:
            raise TransportError(
                f"FT232H I2C to 0x{addr7:02x} failed: {exc} "
                "(NACK / no device / bus error?)") from exc

    def __repr__(self) -> str:
        return f"Ft232hI2cBackend(url={self.url!r}, freq={self.freq})"
