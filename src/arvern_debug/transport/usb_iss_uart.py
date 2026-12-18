# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.transport.usb_iss_uart
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""UART transport for the aRVern ``arv_dtm_uart`` DTM, driven by a USB-ISS in
*serial* mode -- so one USB-ISS adapter can drive both an I2C-DTM board (see
:mod:`arvern_debug.transport.usb_iss`) and a UART-DTM board.

This is structurally the USB-ISS **command** backend (like the I2C one), NOT a
transparent COM port. Serial mode is a framed protocol on the USB-ISS virtual
COM port (Robot Electronics USB-ISS "Serial" docs):

* **Set serial mode**: ``0x5A 0x02 0x01 baud_hi baud_lo`` -> ``0xFF 0x00`` ACK.
  The DTM-facing baud is a 16-bit divisor ``round(48e6/(16*baud)) - 1`` (big
  endian). The pyserial baud we open the CDC port at is nominal (a CDC device
  ignores it) -- the divisor is the real UART rate.
* **Serial exchange** (``SERIAL_IO = 0x62``): write ``0x62 <tx...>`` (tx <= 30 =
  the TX buffer); read back ``[ACK/NACK][TxCount][RxCount] <rx...>``. A bare
  ``0x62`` polls for received bytes. NACK (0x00) = the 30-byte TX buffer is full.

On top of that byte-pipe rides the aRVern UART DTM protocol: the DTM auto-measures
the host baud from a leading ``0x80`` and echoes it (see
:mod:`arvern_debug.transport.uart`). We set ONE divisor at :meth:`open` and hand
the DTM a ``0x80`` -- no baud sweep. Break recovery (needed only to un-wedge a
mid-frame desync) is emulated by re-setting serial mode at a slow divisor, sending
a ``0x00`` (a long low), then restoring -- kept off the happy path.

Serial mode has no backpressure (unlike the I2C path's clock stretching), so each
DMI op is *fire then poll*: a ``0x62`` write-exchange followed by bare ``0x62``
polls until the 5 response bytes arrive. It works but is slower than I2C.

STATUS: implemented to the vendor spec; **needs hardware bring-up** (see
``diagnostics/uart_diag.py --adapter usb-iss``). The two behaviours to confirm on silicon are
(a) that ``ISS_MODE`` is still accepted mid-serial-session (used by break), and
(b) that a ``0x80`` sent via ``0x62`` auto-baud-locks the DTM and echoes back.
"""

from __future__ import annotations

import logging
import time

from ..errors import SyncError, TransportError
from .base import Transport
from .uart import SYNC_CHAR
from .usb_iss import ISS_CMD, ISS_VERSION, ISS_MODE, ISS_MODULE_ID

_log = logging.getLogger("arvern_debug.uart.usb_iss")

SERIAL_MODE = 0x01     # ISS_MODE sub-value: serial (UART)
SERIAL_IO = 0x62       # serial exchange command
TX_BUF = 30            # USB-ISS serial TX buffer (bytes); NACK if a write overflows it


def baud_to_divisor(baud: int) -> int:
    """USB-ISS serial baud divisor: ``round(48e6/(16*baud)) - 1`` (0..0xFFFF)."""
    if int(baud) <= 0:
        raise ValueError(f"baud must be a positive integer, got {baud!r}")
    div = round(48_000_000 / (16 * int(baud))) - 1
    if not (0 <= div <= 0xFFFF):
        raise ValueError(f"baud {baud} out of USB-ISS serial range "
                         f"(divisor {div} not in 0..65535)")
    return div


class UsbIssUartTransport(Transport):
    """DMI-over-UART transport whose byte-pipe is a USB-ISS in serial mode."""

    kind = "uart"

    def __init__(self, port, baud=115200, read_timeout=1.0, break_baud=300,
                 serial_baud=1_000_000, sync_attempts=8):
        self.port = port
        self.baud = int(baud)                 # DTM-facing baud (set via divisor)
        baud_to_divisor(self.baud)            # validate early (ValueError)
        self.read_timeout = float(read_timeout)
        self.break_baud = int(break_baud)     # slow divisor used to emulate a break
        self.serial_baud = int(serial_baud)   # nominal CDC rate (ignored by the device)
        self.sync_attempts = int(sync_attempts)
        self._ser = None
        self._rxbuf = bytearray()             # RX bytes collected but not yet consumed
        # Left set when an exchange fails (short read / I/O error): late bytes may
        # still arrive and the DTM may be mid-frame, so the next transact flushes
        # and re-arms (break + 0x80) first. Off the hot path.
        self._dirty = False
        self._bit_time = 10.0 / self.baud

    # -- lifecycle -------------------------------------------------------------
    def open(self) -> None:
        if self._ser is not None:
            return
        import serial  # lazy: keep the package importable without pyserial
        try:
            self._ser = serial.Serial(self.port, baudrate=self.serial_baud,
                                      timeout=0.05)
        except Exception as exc:
            raise TransportError(
                f"could not open USB-ISS port {self.port!r}: {exc}") from exc
        try:
            self._check_version()
            self._set_serial_mode(self.baud)
        except BaseException:
            # Don't leak the handle: a later open() would short-circuit on it
            # and skip the (failed) setup.
            self.close()
            raise

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    # -- USB-ISS setup ---------------------------------------------------------
    def _io(self, fn, *args):
        """Run a pyserial call, mapping I/O errors (unplug, ...) to TransportError."""
        try:
            return fn(*args)
        except OSError as exc:                    # serial.SerialException
            self._dirty = True
            raise TransportError(f"USB-ISS I/O on {self.port} failed: {exc}") from exc

    def _check_version(self) -> None:
        """ISS_VERSION: 3 bytes back, byte0 must be the module id 0x07."""
        self._io(self._ser.write, bytes([ISS_CMD, ISS_VERSION]))
        self._io(self._ser.flush)
        v = self._io(self._ser.read, 3)
        if len(v) != 3 or v[0] != ISS_MODULE_ID:
            raise TransportError(
                f"USB-ISS not detected on {self.port} (ISS_VERSION returned "
                f"{v.hex() or '<nothing>'}, expected module id 0x07)")
        _log.debug("USB-ISS fw=0x%02x mode=0x%02x", v[1], v[2])

    def _set_serial_mode(self, baud: int) -> None:
        """ISS_MODE serial at ``baud`` (via divisor); expect the [0xFF,0x00] ack."""
        div = baud_to_divisor(baud)
        self._io(self._ser.reset_input_buffer)
        self._io(self._ser.write, bytes([ISS_CMD, ISS_MODE, SERIAL_MODE,
                                         (div >> 8) & 0xFF, div & 0xFF]))
        self._io(self._ser.flush)
        r = self._io(self._ser.read, 2)
        if r[:1] != b"\xff":
            raise TransportError(
                f"USB-ISS serial mode @ {baud} baud (divisor 0x{div:04x}) rejected "
                f"(got {r.hex() or '<nothing>'}, expected ff00)")

    # -- serial exchange (0x62) ------------------------------------------------
    def _serial_io(self, tx: bytes = b"") -> tuple[int, int, bytes]:
        """One SERIAL_IO exchange. Writes ``0x62 <tx>`` and returns
        ``(ack, tx_buf_remaining, rx_bytes)``. ``tx`` must be <= 30 bytes."""
        if len(tx) > TX_BUF:
            raise TransportError(f"USB-ISS serial TX {len(tx)}B exceeds {TX_BUF}B buffer")
        self._io(self._ser.write, bytes([SERIAL_IO]) + tx)
        self._io(self._ser.flush)
        hdr = self._read_exact(3)                 # [ack, txcount, rxcount]
        if len(hdr) < 3:
            raise TransportError(
                f"USB-ISS serial: short status ({hdr.hex() or '<nothing>'}, "
                "expected 3 bytes) -- link stalled?")
        ack, _txcount, rxcount = hdr[0], hdr[1], hdr[2]
        rx = self._read_exact(rxcount) if rxcount else b""
        if len(rx) != rxcount:
            raise TransportError(
                f"USB-ISS serial: got {len(rx)}/{rxcount} promised RX bytes")
        return ack, _txcount, rx

    def _read_exact(self, n: int) -> bytes:
        """Read exactly ``n`` bytes from the CDC port or fewer on timeout."""
        if n == 0:
            return b""
        deadline = time.monotonic() + self.read_timeout
        buf = bytearray()
        while len(buf) < n:
            chunk = self._io(self._ser.read, n - len(buf))
            if chunk:
                buf.extend(chunk)
            elif time.monotonic() >= deadline:
                break
        return bytes(buf)

    # -- session ---------------------------------------------------------------
    def connect(self) -> None:
        """Bring the DTM up via the ``0x80`` auto-baud handshake.

        Happy path: send ``0x80`` (through ``0x62``) and poll for the DTM's echo.
        A miss re-arms with an emulated break and retries -- the uncertain
        (mid-session ISS_MODE) mechanism stays off the first attempt.
        """
        self.open()
        self._rxbuf.clear()
        self._handshake(break_first=False)

    def _handshake(self, break_first: bool) -> None:
        """The ``0x80`` auto-baud handshake loop (optionally re-arming first)."""
        if break_first:
            self._break()
        for attempt in range(1, self.sync_attempts + 1):
            ack, _tx, rx = self._serial_io(bytes([SYNC_CHAR]))
            if ack == 0x00:                       # TX buffer full: let it drain, retry
                time.sleep(0.01)
                continue
            self._rxbuf.extend(rx)
            end = time.monotonic() + min(0.4, self.read_timeout)
            while SYNC_CHAR not in self._rxbuf and time.monotonic() < end:
                _, _, rx = self._serial_io()      # bare poll for the echo
                self._rxbuf.extend(rx)
            if SYNC_CHAR in self._rxbuf:
                idx = self._rxbuf.index(SYNC_CHAR)
                del self._rxbuf[:idx + 1]         # consume up to & incl. the echo
                _log.debug("USB-ISS serial auto-baud OK @ %d baud (attempt %d)",
                           self.baud, attempt)
                self._dirty = False
                return
            _log.debug("USB-ISS serial sync attempt %d/%d missed -> break + retry",
                       attempt, self.sync_attempts)
            self._break()
        raise SyncError(
            f"USB-ISS serial auto-baud failed on {self.port} (no 0x80 echo) at "
            f"{self.baud} baud after {self.sync_attempts} attempts. Check wiring "
            f"(USB-ISS I/O2->DTM RX, I/O1<-DTM TX, common GND) and DEBUG_EN=1.")

    def _break(self) -> None:
        """Emulate a line break to unlock the DTM auto-baud + flush its command
        interpreter: transmit a ``0x00`` at a slow baud (a long continuous low),
        then restore the operating baud. (Mid-serial-session ``ISS_MODE`` is
        HW-confirmed to work.)

        CRITICAL: the USB-ISS serial TX is buffered/non-blocking -- the ``0x62``
        exchange returns *before* the byte leaves the wire. We MUST wait for the
        ``0x00`` to fully transmit at ``break_baud`` before switching the baud
        back, otherwise the low is truncated by the mode change and no real break
        is generated. (This was why reconnecting to an already-locked DTM failed:
        pyserial's ``flush()`` blocks for the standard transport, but the USB-ISS
        hands the byte off and returns immediately.)"""
        self._set_serial_mode(self.break_baud)
        try:
            self._serial_io(bytes([0x00]))            # 0x00 = 9 continuous low bit-times
        except TransportError:
            pass
        # e.g. 300 baud -> ~30 ms low; wait for it to fully clock out, then a margin.
        time.sleep(9.0 / self.break_baud + 0.010)
        self._set_serial_mode(self.baud)
        self._rxbuf.clear()

    # -- transaction -----------------------------------------------------------
    def transact(self, request: bytes, response_len: int) -> bytes:
        """One DMI transaction: send ``request`` via ``0x62``, then poll bare
        ``0x62`` accumulating RX until ``response_len`` bytes arrive."""
        if self._ser is None:
            raise TransportError("transact() before connect()/open()")
        if self._dirty:
            # A previous exchange failed: drop stale RX (ours and the adapter's)
            # and re-arm the DTM so a late reply can't be read as this one.
            _log.debug("previous exchange failed -> flush + break + re-sync")
            self._rxbuf.clear()
            self._io(self._ser.reset_input_buffer)
            self._handshake(break_first=True)
        self._dirty = True                        # cleared only on a complete exchange
        _log.debug("TX %s", bytes(request).hex())
        deadline = time.monotonic() + self.read_timeout
        ack, _tx, rx = self._serial_io(bytes(request))
        if ack == 0x00:
            raise TransportError("USB-ISS serial TX NACK (30-byte buffer full)")
        self._rxbuf.extend(rx)
        while len(self._rxbuf) < response_len and time.monotonic() < deadline:
            _, _, rx = self._serial_io()          # bare poll
            self._rxbuf.extend(rx)
        if len(self._rxbuf) < response_len:
            raise TransportError(
                f"short response: got {len(self._rxbuf)}/{response_len} bytes "
                f"within {self.read_timeout}s -- link may have lost sync "
                f"(retry connect())")
        resp = bytes(self._rxbuf[:response_len])
        del self._rxbuf[:response_len]
        _log.debug("RX %s", resp.hex())
        self._dirty = False
        return resp

    def __repr__(self) -> str:
        return f"UsbIssUartTransport(port={self.port!r}, baud={self.baud})"
