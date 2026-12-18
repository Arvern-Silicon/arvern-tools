# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.transport.usb_iss
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""USB-ISS I2C backend (Devantech / Robot Electronics USB-ISS adapter).

The USB-ISS is a USB-serial bridge (a virtual COM port) that speaks a byte-command
protocol. This is the adapter the openMSP430 debug suite used
(``tools/lib/tcl-lib/dbg_i2c_usb-iss.tcl``); its I2C_DIRECT sequences are proven
against real silicon, so we mirror them.

One aRVern DMI transaction is a single **combined write-then-read with a repeated
START** (see :mod:`arvern_debug.transport.i2c`), issued as one I2C_DIRECT command:

    0x57 (I2C_DIRECT)
      0x01 START,  WRITE(1+N) [addr<<1|0, request…],   # N = 7 request bytes
      0x02 RESTART, WRITE(1) [addr<<1|1],
      READ(L-1) [ACK], 0x04 NACK, READ(1) [NACK],       # L = 5 response bytes
      0x03 STOP

I2C_DIRECT sub-commands: START=0x01, RESTART=0x02, STOP=0x03, NACK=0x04,
READ(n)=0x1F+n, WRITE(n)=0x2F+n (n = 1..16).

Setup uses a hardware I2C mode so the DTM's read-phase **clock stretching**
(``ST_READ_LOAD`` holds SCL low until the DMI op completes) is honoured.
"""

from __future__ import annotations

import logging

from ..errors import TransportError
from .i2c import I2cBackend

_log = logging.getLogger("arvern_debug.i2c.usb_iss")

# -- USB-ISS setup commands ---------------------------------------------------
ISS_CMD = 0x5A
ISS_VERSION = 0x01
ISS_MODE = 0x02
ISS_MODULE_ID = 0x07          # ISS_VERSION byte 0 is always 0x07

# I2C operating modes (mirrors dbg_i2c_usb-iss.tcl). Hardware modes support
# clock stretching, which the DTM needs.
I2C_S_100KHZ = 0x40
I2C_H_100KHZ = 0x60
I2C_H_400KHZ = 0x70
I2C_H_1000KHZ = 0x80

#: SCL bus speed -> USB-ISS hardware mode. All are hardware modes (clock stretch
#: honoured, which the DTM's read phase relies on). Higher = faster loads/debug;
#: the DTM (50 MHz clk) keeps up well past 1 MHz, so pick the fastest your wiring
#: is reliable at. Keys accepted on the CLI as ``--i2c-speed``.
I2C_SPEED_MODES = {
    "100k": I2C_H_100KHZ,
    "400k": I2C_H_400KHZ,
    "1000k": I2C_H_1000KHZ,
}


def speed_to_mode(speed):
    """Map a speed key ('100k'/'400k'/'1000k', or '1m') to a USB-ISS mode byte."""
    key = str(speed).strip().lower().replace("hz", "")
    if key in ("1m", "1000k"):
        key = "1000k"
    mode = I2C_SPEED_MODES.get(key)
    if mode is None:
        raise ValueError(f"unknown I2C speed {speed!r} "
                         f"(pick one of {', '.join(I2C_SPEED_MODES)})")
    return mode

# -- I2C_DIRECT sub-command set ------------------------------------------------
I2C_DIRECT = 0x57
DIR_START = 0x01
DIR_RESTART = 0x02
DIR_STOP = 0x03
DIR_NACK = 0x04


def _dir_read(n: int) -> int:
    """I2C_DIRECT READ n-bytes opcode (n = 1..16)."""
    return 0x1F + n


def _dir_write(n: int) -> int:
    """I2C_DIRECT WRITE n-bytes opcode (n = 1..16)."""
    return 0x2F + n


def direct_write_read_seq(addr7: int, out: bytes, read_len: int) -> bytes:
    """Build the I2C_DIRECT byte sequence for one combined write-then-read.

    Pure and testable: writes ``addr<<1|0`` + ``out`` (repeated START) then
    ``addr<<1|1`` and reads ``read_len`` bytes with the last NACK'd."""
    if not (1 <= len(out) <= 15):        # +1 addr byte must keep WRITE <= 16
        raise ValueError(f"USB-ISS write payload must be 1..15 bytes, got {len(out)}")
    if not (1 <= read_len <= 16):
        raise ValueError(f"USB-ISS read length must be 1..16 bytes, got {read_len}")
    wr = bytes([addr7 << 1]) + out                       # addr+W, then request
    seq = bytearray([I2C_DIRECT,
                     DIR_START, _dir_write(len(wr)), *wr,
                     DIR_RESTART, _dir_write(1), (addr7 << 1) | 1])
    if read_len > 1:
        seq += bytes([_dir_read(read_len - 1)])          # first L-1 bytes ACK'd
    seq += bytes([DIR_NACK, _dir_read(1), DIR_STOP])     # last byte NACK'd
    return bytes(seq)


class UsbIssI2cBackend(I2cBackend):
    """I2C master over a USB-ISS adapter on a serial port."""

    name = "usb-iss"

    def __init__(self, port, mode=I2C_H_100KHZ, serial_baud=115200, timeout=1.0):
        self.port = port
        self.mode = mode
        self.serial_baud = int(serial_baud)
        self.timeout = float(timeout)
        self._ser = None
        # Left set when a reply was short/garbled: its late bytes may still be in
        # flight, so the next transaction flushes the input first.
        self._dirty = False

    # -- lifecycle -------------------------------------------------------------
    def open(self) -> None:
        if self._ser is not None:
            return
        import serial  # lazy: keep the package importable without pyserial
        try:
            self._ser = serial.Serial(self.port, baudrate=self.serial_baud,
                                      timeout=self.timeout)
        except Exception as exc:
            raise TransportError(f"could not open USB-ISS port {self.port!r}: {exc}") from exc
        try:
            try:
                self._check_version()
                self._set_mode()
            except OSError as exc:                # serial.SerialException (unplug, ...)
                raise TransportError(
                    f"USB-ISS I/O on {self.port} failed: {exc}") from exc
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

    # -- setup handshake -------------------------------------------------------
    def _check_version(self) -> None:
        """ISS_VERSION: 3 bytes back, byte0 must be the module id 0x07."""
        self._ser.write(bytes([ISS_CMD, ISS_VERSION]))
        self._ser.flush()
        v = self._ser.read(3)
        if len(v) != 3 or v[0] != ISS_MODULE_ID:
            raise TransportError(
                f"USB-ISS not detected on {self.port} (ISS_VERSION returned "
                f"{v.hex() or '<nothing>'}, expected module id 0x07)")
        _log.debug("USB-ISS fw=0x%02x mode=0x%02x", v[1], v[2])

    def _set_mode(self) -> None:
        """ISS_MODE: configure I2C; expect the [0xFF,0x00] success ack."""
        self._ser.write(bytes([ISS_CMD, ISS_MODE, self.mode, 0x00]))
        self._ser.flush()
        r = self._ser.read(2)
        if r[:1] != b"\xff":
            raise TransportError(
                f"USB-ISS I2C mode 0x{self.mode:02x} rejected (got "
                f"{r.hex() or '<nothing>'}, expected ff00)")

    # -- one DMI transaction ---------------------------------------------------
    def write_read(self, addr7: int, out: bytes, read_len: int) -> bytes:
        if self._ser is None:
            raise TransportError("USB-ISS backend used before open()")
        seq = direct_write_read_seq(addr7 & 0x7F, out, read_len)
        try:
            if self._dirty:
                self._ser.reset_input_buffer()    # drop a late reply to a failed op
            self._dirty = True                    # cleared only on a clean reply
            self._ser.write(seq)
            self._ser.flush()
            # I2C_DIRECT reply is a 2-byte header then the read data
            # (HW-confirmed on an FT-based USB-ISS, and matches the openMSP430 tcl):
            #   success -> [0xff][byte_count]  then <byte_count> data bytes
            #   failure -> [0x00][error_code]  (NACK / no device / bus error)
            header = self._ser.read(2)
            if len(header) < 2 or header[0] != 0xFF:
                raise TransportError(
                    f"USB-ISS I2C to 0x{addr7:02x} failed (header="
                    f"{header.hex() or '<nothing>'}; 00xx = NACK/no device/bus error)")
            if header[1] != read_len:
                raise TransportError(
                    f"USB-ISS I2C to 0x{addr7:02x}: adapter reports {header[1]} "
                    f"bytes read, expected {read_len} (header={header.hex()})")
            data = self._ser.read(read_len)
        except OSError as exc:                    # serial.SerialException (unplug, ...)
            raise TransportError(f"USB-ISS I/O on {self.port} failed: {exc}") from exc
        if len(data) == read_len:
            self._dirty = False
        return data

    def __repr__(self) -> str:
        return f"UsbIssI2cBackend(port={self.port!r}, mode=0x{self.mode:02x})"
