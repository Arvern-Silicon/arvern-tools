# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.transport.ftdi
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Fast FTDI UART transport: same wire protocol as :class:`UartTransport`, but
driven through **libusb** (pyftdi) instead of the OS virtual-COM-port driver, so
the FTDI chip's **latency timer** can be lowered to ~1 ms.

Why this matters: every DMI transaction is a tiny (5-byte) request/response. The
FTDI chip holds a partial USB packet until its latency timer expires before
forwarding it upstream. The default is 16 ms, and on macOS the VCP driver pins it
there (pyserial's low-latency mode is Linux-only). At ~9 transactions per
single-stepped instruction that is the dominant cost of stepping. Talking to the
chip directly over libusb lets us set the latency register to 1 ms -- ~16x less
per-transaction latency across *all* debug traffic.

Everything except :meth:`open` is inherited from :class:`UartTransport`: pyftdi's
``serialext`` returns a pyserial-compatible ``Serial`` object, so the auto-baud
handshake, framing, break re-arm, and pipelined batch exchange are all reused
verbatim.

This is opt-in via the ``[ftdi]`` extra (``pip install '.[ftdi]'`` in the arvern-tools checkout);
the selector in :meth:`arvern_debug.target.Target.open_uart` falls back to the
standard VCP transport when pyftdi is absent or libusb cannot claim the device.
"""

from __future__ import annotations

import logging
import time

from ..errors import TransportError
from .uart import UartTransport

_log = logging.getLogger("arvern_debug.uart.ftdi")


class FtdiUartTransport(UartTransport):
    """:class:`UartTransport` over libusb (pyftdi) with a 1 ms latency timer."""

    kind = "uart-ftdi"

    def __init__(self, port, url, baud=115200, read_timeout=1.0, sync_attempts=8,
                 break_baud=300, latency_ms=1, **kw):
        super().__init__(port, baud=baud, read_timeout=read_timeout,
                         sync_attempts=sync_attempts, break_baud=break_baud, **kw)
        self._url = url
        self._latency_ms = max(1, int(latency_ms))

    def open(self) -> None:
        """Open via libusb and drop the latency timer. Leaves ``_ser`` unset (and
        releases the device) on any failure, so the caller can fall back to the
        VCP transport cleanly."""
        if self._ser is not None:
            return
        try:
            from pyftdi.serialext import serial_for_url
        except ImportError as exc:
            raise TransportError(
                "pyftdi not installed -- fast FTDI mode needs the 'ftdi' extra: "
                "pip install '.[ftdi]' in the arvern-tools checkout"
            ) from exc

        try:
            ser = serial_for_url(self._url, baudrate=self.baud, timeout=0.05)
        except Exception as exc:  # FtdiError / USBError / ValueError ...
            raise TransportError(
                f"could not open FTDI device via libusb ({self._url}): {exc}. "
                "On macOS the VCP driver may hold the device -- unload it or use "
                "the standard (slower) transport."
            ) from exc

        # Access the underlying Ftdi controller to program the latency register.
        ftdi = getattr(ser, "ftdi", None) or getattr(ser, "udev", None)
        try:
            if ftdi is None or not hasattr(ftdi, "set_latency_timer"):
                raise TransportError("pyftdi Serial exposes no latency-timer control")
            ftdi.set_latency_timer(self._latency_ms)
        except Exception as exc:
            try:
                ser.close()
            except Exception:  # noqa: BLE001
                pass
            raise TransportError(f"FTDI latency-timer set failed: {exc}") from exc

        self._ser = ser
        _log.debug("FTDI fast open %s @ %d baud, latency=%dms",
                   self._url, self.baud, self._latency_ms)

    def _break(self) -> None:
        """Generate the auto-baud re-arm break by holding TX low natively, NOT by
        the base class's baud-swap trick.

        Over libusb, swapping the FTDI baud around a ``0x00`` write does not
        produce a clean break -- it wedges the DTM (confirmed on an FT232R: a
        baud-swap break kills the link, a native break condition re-arms it
        cleanly). We hold a real break condition for the same low duration the
        baud-swap ``0x00`` would have (``9 / break_baud`` s, ~30 ms at 300), long
        enough to clear the DTM's fixed-clock break window."""
        ser = self._ser
        ser.break_condition = True
        time.sleep(9.0 / self.break_baud)     # match the baud-swap low: ~30 ms @ 300
        ser.break_condition = False
        time.sleep(4 * self._bit_time)        # let the DTM settle before the next 0x80
        ser.reset_input_buffer()              # drop the re-lock echo / framing junk

    def __repr__(self) -> str:
        return (f"FtdiUartTransport(url={self._url!r}, baud={self.baud}, "
                f"latency={self._latency_ms}ms)")
