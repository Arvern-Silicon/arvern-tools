# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.transport.uart
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""UART transport for the aRVern ``arv_dtm_uart`` DTM.

Wire details (see ``arvern-ips/arv_dtm/doc/arv_dtm_uart.md``):

* 8-N-1, LSB-first, line idles high.
* **No configured baud** -- the DTM auto-measures the host baud from a single
  leading ``0x80`` sync char (its LSB-first low period is exactly 8 bit-times)
  and echoes ``0x80`` back at the measured baud as the handshake ACK. The host
  picks whatever baud it likes; the DTM tracks it.
* To reconnect from *any* prior state -- a stale lock, a different baud, a
  wildly-corrupt lock, or a command interpreter left mid-frame by a crashed
  session -- send a **break** (a long low past the DTM's fixed ``AB_BREAK_CLKS``
  system-clock window). It unlocks the baud and flushes the interpreter, so a
  following ``0x80`` re-measures cleanly. This is the reliable recovery; resending
  ``0x80`` alone only rescues a *changed* baud and cannot un-wedge a same-baud
  mid-frame desync.

Real-hardware notes baked in here (the sim never exposes these):

* USB-serial bridges (FTDI/CP210x) default to a ~16 ms read latency timer, which
  kills a naive request/response loop. We try to force low-latency mode.
* Reads always use a wall-clock deadline, never a fixed sleep -- the DTM's reply
  timing over a real link bears no relation to the sim's.
* The raw handshake/exchange bytes are logged at DEBUG so a failed bring-up on
  real silicon is diagnosable from the byte stream.
"""

from __future__ import annotations

import logging
import time

from ..errors import SyncError, TransportError
from .base import Transport

_log = logging.getLogger("arvern_debug.uart")

SYNC_CHAR = 0x80  # auto-baud sync / echo char

#: Fallback baud rates the host sweeps if the selected baud never echoes. The DTM
#: auto-measures whatever it receives, but a cold DTM may only lock certain rates,
#: so the host adapts instead of failing. The selected baud is always tried first.
BAUD_SWEEP = (500000, 921600, 460800, 230400, 115200, 1000000)


class UartTransport(Transport):
    """DMI-over-UART transport built on pyserial.

    Args:
        port: OS serial device (e.g. ``/dev/cu.usbserial-XXXX``, ``COM4``).
        baud: host baud rate. The DTM auto-measures whatever we send, so this is
            simply the rate the host clocks bytes out at. Higher = faster loads,
            but the link must stay reliable; 115200 is a safe default.
        read_timeout: per-transaction response deadline, seconds.
        sync_attempts: how many ``0x80`` handshake attempts before giving up.
    """

    kind = "uart"

    def __init__(self, port, baud=115200, read_timeout=1.0, sync_attempts=8,
                 break_baud=300, sweep_attempts=2, baud_sweep=BAUD_SWEEP):
        self.port = port
        self.baud = int(baud)
        if self.baud <= 0:
            raise ValueError(f"baud must be a positive integer, got {baud!r}")
        self.read_timeout = float(read_timeout)
        self.sync_attempts = int(sync_attempts)
        # Fallback baud sweep: attempts per candidate + the candidate list. Set
        # baud_sweep=() to disable and only try the selected baud.
        self.sweep_attempts = int(sweep_attempts)
        self.baud_sweep = tuple(baud_sweep)
        # Baud used only to synthesize the reconnect break: a 0x00 here is a continuous
        # low of 9 bit-times = 9/break_baud s (300 -> 30 ms), which must exceed the DTM's
        # break window AB_BREAK_CLKS/f_clk. 30 ms clears the 1Mi default for f_clk >= ~35
        # MHz (e.g. 21 ms at 50 MHz). Lower this for a very low f_clk or a larger
        # AB_BREAK_CLKS; raise it for a small AB_BREAK_CLKS to reconnect faster.
        self.break_baud = int(break_baud)
        self._ser = None
        # Set while an exchange is in progress and left set if it fails (short
        # read, I/O error): late response bytes may still arrive, and the DTM's
        # command interpreter may be mid-frame. The next exchange then re-arms
        # (break) and re-syncs (0x80) before sending anything. Off the hot path.
        self._dirty = False
        # Nominal bit time; used only to pace the blind resync pulses.
        self._bit_time = 10.0 / self.baud

    # -- lifecycle -------------------------------------------------------------
    def open(self) -> None:
        """Open the serial port (idempotent)."""
        if self._ser is not None:
            return
        import serial  # lazy: keeps the package importable without pyserial

        try:
            self._ser = serial.Serial(
                port=self.port,
                baudrate=self.baud,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                # Short read granularity; the deadline loop in _read() owns the
                # real timeout. rtscts/dsrdtr off -> plain 3-wire UART.
                timeout=0.05,
            )
        except Exception as exc:  # serial.SerialException and friends
            raise TransportError(f"could not open serial port {self.port!r}: {exc}") from exc

        # FTDI/CP210x latency-timer killer. Best-effort; not all backends expose it.
        try:
            self._ser.set_low_latency_mode(True)
        except (NotImplementedError, ValueError, AttributeError, OSError):
            _log.debug("low-latency mode not available on %s", self.port)

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    # -- session ---------------------------------------------------------------
    def connect(self) -> None:
        """Bring the link up via the ``0x80`` auto-baud handshake, sweeping bauds.

        Tries the selected baud first (leading re-arm break + retry loop). The DTM
        auto-measures whatever we send, but a *cold* DTM may only lock certain
        rates, so if the selected baud never echoes we re-arm and retry at the
        other rates in :data:`BAUD_SWEEP` before giving up -- the host adapts
        instead of failing on a baud the cold DTM cannot capture. On success
        ``self.baud`` is updated to the rate that actually locked.

        Every candidate begins with a re-arm break, guaranteeing a known-flushed
        start from any prior state (stale lock, wrong baud, or a command
        interpreter a crashed session left mid-frame), so the first ``0x80`` can
        never be mis-parsed as command data.
        """
        self.open()
        self._ser.reset_input_buffer()
        self._ser.reset_output_buffer()

        original = self.baud
        candidates = [original] + [b for b in self.baud_sweep if b != original]
        for baud in candidates:
            primary = baud == original
            attempts = self.sync_attempts if primary else self.sweep_attempts
            # Primary keeps the user's full read_timeout; sweep probes fail fast
            # (a valid echo returns within milliseconds regardless of baud).
            probe_timeout = self.read_timeout if primary else min(self.read_timeout, 0.4)
            if self._sync_at_baud(baud, attempts, probe_timeout):
                self._dirty = False
                if not primary:
                    _log.info("auto-baud: %d baud did not echo; locked at %d instead",
                              original, baud)
                return

        self.baud = original
        self._bit_time = 10.0 / original
        raise SyncError(
            f"auto-baud handshake failed on {self.port} (no 0x80 echo) after "
            f"trying baud rates {', '.join(str(b) for b in candidates)}. Check "
            f"wiring (host TX->DTM RX, host RX<-DTM TX, common GND) and that "
            f"DEBUG_EN=1."
        )

    def _sync_at_baud(self, baud: int, attempts: int, probe_timeout: float) -> bool:
        """Re-arm and run the ``0x80`` handshake at ``baud``. Returns True on echo,
        leaving ``self.baud``/``self._bit_time`` set to the locked rate on success.

        The leading break unlocks a stale baud and flushes any mid-frame command
        interpreter; each miss re-arms before the next ``0x80``.
        """
        self._ser.baudrate = baud
        self.baud = baud
        self._bit_time = 10.0 / baud
        self._break()
        for attempt in range(1, attempts + 1):
            self._write(bytes([SYNC_CHAR]))
            echo = self._read(1, timeout=probe_timeout)
            if echo == bytes([SYNC_CHAR]):
                _log.debug("auto-baud sync OK @ %d baud (attempt %d)", baud, attempt)
                return True
            _log.debug("sync @ %d baud attempt %d/%d: got %s -> break + retry",
                       baud, attempt, attempts, echo.hex() if echo else "<timeout>")
            self._break()
        return False

    def _break(self) -> None:
        """Force the DTM to unlock its baud AND flush its command interpreter.

        Holds the line low past the DTM's break window (a fixed ``AB_BREAK_CLKS``
        system clocks -- an *absolute* time, independent of the operating baud and
        robust even to a wildly-corrupt lock), re-arming it from *any* state:
        same-baud reconnect, changed baud, or a mid-frame desync that resending
        ``0x80`` cannot recover.

        Portable generation: a ``0x00`` clocked at ``break_baud`` is a continuous low
        of start + 8 zero bits = 9 bit-times = 9/break_baud s (default 300 -> 30 ms),
        an absolute duration set to clear the DTM window with margin. Works even on
        drivers that silently ignore ``send_break()``. The high stop bit afterwards
        lets the DTM settle before the next ``0x80``.
        """
        ser = self._ser
        saved = ser.baudrate
        try:
            ser.baudrate = self.break_baud
            self._write(bytes([0x00]))
        finally:
            ser.baudrate = saved
        time.sleep(4 * self._bit_time)
        self._ser.reset_input_buffer()  # drop the re-lock echo / framing junk

    def _resync_if_dirty(self) -> None:
        """After a failed exchange: break (flushes the DTM interpreter and our
        input, dropping any late response bytes) and redo the ``0x80`` handshake
        at the locked baud, so a late reply can never be read as the next one."""
        if not self._dirty:
            return
        _log.debug("previous exchange failed -> break + re-sync before next op")
        try:
            ok = self._sync_at_baud(self.baud, self.sync_attempts, self.read_timeout)
        except OSError as exc:              # baudrate switch / flush on a dead port
            raise TransportError(f"serial re-sync on {self.port} failed: {exc}") from exc
        if not ok:
            raise SyncError(
                f"link on {self.port} lost sync after a failed exchange and the "
                f"0x80 re-sync at {self.baud} baud did not echo -- reconnect")
        self._dirty = False

    # -- transaction -----------------------------------------------------------
    def transact(self, request: bytes, response_len: int) -> bytes:
        if self._ser is None:
            raise TransportError("transact() before connect()/open()")
        self._resync_if_dirty()
        self._dirty = True                  # cleared only on a complete exchange
        _log.debug("TX %s", request.hex())
        self._write(request)
        resp = self._read(response_len)
        _log.debug("RX %s", resp.hex())
        if len(resp) != response_len:
            raise TransportError(
                f"short response: got {len(resp)}/{response_len} bytes "
                f"({resp.hex() or '<none>'}) within {self.read_timeout}s -- "
                f"link may have lost sync (retry connect())"
            )
        self._dirty = False
        return resp

    def transact_many(self, requests, response_len: int):
        """Pipelined batch exchange: stream all requests, then read all responses.

        This is where the FTDI latency timer is defeated. A per-request loop pays
        the ~16 ms USB read-latency timer once *per* round-trip; here we write
        every request frame back-to-back (one ``write``), so the DTM's responses
        stream out continuously and fill the FTDI packet threshold, letting the
        driver bulk-forward them -- the timer is paid once for the whole batch.

        The caller (:class:`~arvern_debug.dm.DebugModule`) sizes each batch to the
        DTM's advertised pipeline window, so the device RX FIFO never overruns and
        the ``len(requests) * response_len`` response bytes stay well under the
        FTDI RX buffer.
        """
        if self._ser is None:
            raise TransportError("transact_many() before connect()/open()")
        if not requests:
            return []
        self._resync_if_dirty()
        self._dirty = True                  # cleared only on a complete exchange
        want = response_len * len(requests)
        blob = b"".join(requests)
        _log.debug("TX*%d %s", len(requests), blob.hex())
        self._write(blob)
        # Deadline scales with batch size: base timeout covers link latency plus
        # the wire time of all the response bytes at the operating baud.
        timeout = self.read_timeout + want * self._bit_time
        resp = self._read(want, timeout=timeout)
        _log.debug("RX*%d %s", len(requests), resp.hex())
        if len(resp) != want:
            raise TransportError(
                f"short batched response: got {len(resp)}/{want} bytes "
                f"({resp.hex() or '<none>'}) for {len(requests)} requests within "
                f"{timeout:.3f}s -- link may have lost sync (retry connect())"
            )
        self._dirty = False
        return [resp[i * response_len:(i + 1) * response_len]
                for i in range(len(requests))]

    # -- raw byte helpers ------------------------------------------------------
    def _write(self, data: bytes) -> None:
        try:
            self._ser.write(data)
            self._ser.flush()
        except OSError as exc:              # serial.SerialException (unplug, ...)
            self._dirty = True
            raise TransportError(f"serial write on {self.port} failed: {exc}") from exc

    def _read(self, n: int, timeout: float | None = None) -> bytes:
        """Read exactly ``n`` bytes or return fewer on wall-clock timeout."""
        deadline = time.monotonic() + (self.read_timeout if timeout is None else timeout)
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = self._ser.read(n - len(buf))
            except OSError as exc:          # serial.SerialException (unplug, ...)
                self._dirty = True
                raise TransportError(f"serial read on {self.port} failed: {exc}") from exc
            if chunk:
                buf.extend(chunk)
            elif time.monotonic() >= deadline:
                break
        return bytes(buf)

    def __repr__(self) -> str:
        return f"UartTransport(port={self.port!r}, baud={self.baud})"
