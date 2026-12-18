# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.target
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""High-level convenience API over a :class:`DebugModule`.

Byte-oriented memory access (little-endian, with read-modify-write for unaligned
edges), register dumps, and binary image loading -- the operations a loader or a
GUI actually calls. Thin: all real work lives in :mod:`arvern_debug.dm`.
"""

from __future__ import annotations

import threading

from .dm import REGNO_DPC, DebugModule
from .errors import ArvernDebugError, DmError

#: DTM transports these tools drive. ``PLANNED_TRANSPORTS`` are reserved names
#: (accepted by ``--transport``, rejected by :meth:`Target.open_link` with a clear
#: message) so the CLI surface is stable; a new link slots in by adding an
#: ``open_<name>`` path below plus its arg group. cJTAG (``DTM_TYPE=3``) is
#: debugged today with a J-Link in its cJTAG mode.
TRANSPORTS = ("uart", "i2c", "jtag")
PLANNED_TRANSPORTS = ("cjtag",)

#: Host adapters that can drive each transport (for --adapter validation). The
#: union is what the ``--adapter`` CLI choice offers; ``auto`` detects one of them.
_TRANSPORT_ADAPTERS = {
    "uart": ("generic", "usb-iss"),
    "i2c":  ("usb-iss", "ft232h"),
    "jtag": ("ft232h",),
}
#: All selectable adapter names (plus ``auto``) — the CLI ``--adapter`` choices.
ADAPTERS = ("auto",) + tuple(dict.fromkeys(a for v in _TRANSPORT_ADAPTERS.values() for a in v))


class Target:
    """A halted-hart view of the aRVern core for debug host applications."""

    def __init__(self, dm: DebugModule):
        self.dm = dm
        #: Re-entrant lock for callers that share one Target across threads.
        #:
        #: NOT taken internally, and that is deliberate. Locking each method
        #: would make ``registers()`` atomic while leaving ``halt();
        #: registers()`` unprotected -- false confidence, since almost every
        #: real sequence spans several calls. Worse, the debug path frequently
        #: reaches past this class into ``target.dm`` directly, which no
        #: method-level lock could cover.
        #:
        #: So the granularity is the caller's: hold it for as long as your
        #: operation must be indivisible. The RSP server takes it per GDB
        #: packet; the RTT poller takes it per drain. Single-threaded consumers
        #: (the CLI, the loader, minidebug -- whose worker thread owns the only
        #: reference) can ignore it entirely.
        #:
        #: Re-entrant so a locked region may call other locked regions.
        self.lock = threading.RLock()

    # -- construction ----------------------------------------------------------
    @classmethod
    def open_link(cls, transport="uart", **kw) -> "Target":
        """Open a Target over the named DTM ``transport`` (dispatch seam).

        ``adapter`` selects the host USB bridge and defaults to ``"auto"``, which
        *detects* what's plugged in (:func:`arvern_debug.ports.detect_adapter` --
        keyed off USB VID/PID, non-intrusive). Pass an explicit ``"generic"`` /
        ``"usb-iss"`` / ``"ft232h"`` to force one; an adapter that can't drive the
        chosen transport is rejected with a clear error. Other keyword args
        (``port``, ``baud``, ``timeout``, ``break_baud``, ``i2c_addr``,
        ``i2c_speed``, ``jtag_freq``) are forwarded to the per-transport opener.
        """
        name = (transport or "uart").lower()
        log = kw.get("log")

        if name in TRANSPORTS:
            adapter = kw.get("adapter", "auto")
            if adapter == "auto":
                from .ports import adapter_for_port, detect_adapter
                # An explicit port names the adapter by itself (its VID/PID, or a
                # pyftdi ftdi:// URL); only scan the bus when no port was given,
                # so another plugged-in adapter can't make it "ambiguous".
                adapter = adapter_for_port(name, kw.get("port"))
                if adapter is None:
                    adapter = detect_adapter(name)      # raises if none / ambiguous
                if log:
                    log(f"auto-detected {name} adapter: {adapter}")
            valid = _TRANSPORT_ADAPTERS[name]
            if adapter not in valid:
                raise ArvernDebugError(
                    f"adapter {adapter!r} can't drive transport {name!r} "
                    f"(valid: {', '.join(valid)})")

        if name == "uart":
            return cls.open_uart(
                kw["port"],
                baud=kw.get("baud", 115200),
                timeout=kw.get("timeout", 1.0),
                break_baud=kw.get("break_baud", 300),
                fast=kw.get("fast", "auto"),
                adapter=adapter,
                log=log,
            )
        if name == "i2c":
            return cls.open_i2c(
                kw["port"],
                target_addr=kw.get("i2c_addr", 0x30),
                adapter=adapter,
                speed=kw.get("i2c_speed", "400k"),
                timeout=kw.get("timeout", 1.0),
                log=log,
            )
        if name == "jtag":
            return cls.open_jtag(
                url=kw.get("port"),          # a pyftdi ftdi:// URL (not a /dev path)
                frequency=kw.get("jtag_freq", 1_000_000),
                timeout=kw.get("timeout", 1.0),
                pipeline=kw.get("jtag_pipeline"),
                log=log,
            )
        if name in PLANNED_TRANSPORTS:
            raise ArvernDebugError(
                f"transport {name!r} is not implemented yet in arvern-tools "
                f"(available: {', '.join(TRANSPORTS)})"
                + ("; debug a cJTAG (DTM_TYPE=3) build with a J-Link in its "
                   "cJTAG mode" if name == "cjtag" else "")
            )
        raise ArvernDebugError(
            f"unknown transport {name!r} (expected one of: "
            f"{', '.join(TRANSPORTS + PLANNED_TRANSPORTS)})"
        )

    @classmethod
    def open_uart(cls, port, baud=115200, timeout=1.0, break_baud=300,
                  fast="auto", adapter="auto", log=None) -> "Target":
        """Open a UART link, bring the DM up, and return a Target.

        ``break_baud`` sets the baud used to generate the auto-baud break
        re-arm frame (a ``0x00`` = 9-bit-time low); the default 300 gives a
        ~30 ms low that clears the DTM's fixed-clock break watchdog across the
        supported system-clock range.

        ``adapter`` picks the host UART bridge: ``"auto"``/``"generic"`` (default)
        is a plain USB-serial port (FTDI/CP210x/CH340 etc.); ``"usb-iss"`` drives a
        USB-ISS in serial mode, so one USB-ISS handles both UART and I2C boards --
        slower than a direct FTDI and un-pipelined, but one dongle. ``fast`` picks
        the libusb low-latency path (~1 ms vs the VCP driver's ~16 ms): ``"auto"``
        uses it when the port is an FTDI chip and pyftdi can claim it, else the
        standard driver; ``False``/``"off"`` always uses the standard driver.
        ``log`` (a callable) receives a one-line note about which mode is active.
        """
        _log = log or (lambda _m: None)
        if adapter == "usb-iss":
            from .transport.usb_iss_uart import UsbIssUartTransport
            transport = UsbIssUartTransport(port, baud=baud, break_baud=break_baud,
                                            read_timeout=timeout)
            _log(f"UART via USB-ISS (serial mode) on {port} @ {baud} baud")
        else:
            transport = cls._make_uart_transport(port, baud, break_baud, timeout, fast, _log)
        dm = cls._connect_dm(transport, timeout)
        # Surface the pipeline window: >1 means DMI batching (register/memory/step
        # reads) engages; ==1 means the DTM advertises no usable RX FIFO and every
        # transaction is a separate round trip (the big interactive-latency knob).
        _log(f"DMI pipeline window={dm.pipeline_window} "
             f"(rx_fifo={dm.rx_fifo_depth}B) -- "
             + ("batched reads active" if dm.pipeline_window > 1
                else "NO FIFO: reads are sequential (slow); add a DTM RX FIFO to speed up"))
        return cls(dm)

    @staticmethod
    def _make_uart_transport(port, baud, break_baud, timeout, fast, log):
        """Select the UART transport: FTDI fast (libusb) when applicable, else
        the standard pyserial VCP transport. Any fast-path failure degrades
        gracefully to the standard transport with a logged reason."""
        from .transport.uart import UartTransport

        if fast in ("auto", True, "on"):
            from .ports import ftdi_url_for_device
            url = ftdi_url_for_device(port)
            if url:
                try:
                    from .transport.ftdi import FtdiUartTransport
                    t = FtdiUartTransport(port, url, baud=baud,
                                          break_baud=break_baud, read_timeout=timeout)
                    t.open()                       # claims the device; may fail
                    log(f"FTDI fast mode enabled ({url}, latency 1ms)")
                    return t
                except Exception as exc:  # noqa: BLE001 -- degrade, never fail here
                    log(f"FTDI fast mode unavailable ({exc}); "
                        "using standard driver (slower)")
        return UartTransport(port, baud=baud, break_baud=break_baud,
                             read_timeout=timeout)

    @classmethod
    def open_i2c(cls, port, target_addr=0x30, adapter="usb-iss", speed="400k",
                 timeout=1.0, log=None) -> "Target":
        """Open an I2C link, bring the DM up, and return a Target.

        ``adapter`` selects the host I2C bridge: ``"usb-iss"`` (default; ``port``
        is its serial device) or ``"ft232h"`` (MPSSE over libusb; ``port`` is a
        pyftdi ``ftdi://`` URL, anything else opens the first FT232H).
        ``target_addr`` is the DTM's 7-bit I2C target address (the ``I2C_ADDR``
        parameter of ``arv_dtm``, default 0x30). ``speed`` is the SCL bus clock --
        ``"100k"`` / ``"400k"`` / ``"1000k"`` (``1000k`` needs the DTM clock at
        40x SCL or more). Unlike UART, I2C is not pipelined -- one combined
        write-then-read per DMI transaction.
        """
        _log = log or (lambda _m: None)
        from .transport.i2c import I2cTransport
        if adapter == "usb-iss":
            from .transport.usb_iss import UsbIssI2cBackend, speed_to_mode
            try:
                mode = speed_to_mode(speed)
            except ValueError as exc:
                raise ArvernDebugError(str(exc)) from exc
            backend = UsbIssI2cBackend(port, mode=mode, timeout=timeout)
        elif adapter == "ft232h":
            from .transport.ft232h import Ft232hI2cBackend, speed_to_hz, DEFAULT_URL
            try:
                hz = speed_to_hz(speed)
            except ValueError as exc:
                raise ArvernDebugError(str(exc)) from exc
            # FT232H MPSSE is libusb, not a COM port: use a pyftdi URL, defaulting
            # to the first FT232H (a /dev path from auto-detect doesn't apply).
            url = port if (port and str(port).startswith("ftdi://")) else DEFAULT_URL
            backend = Ft232hI2cBackend(url=url, freq=hz, timeout=timeout)
        else:
            raise ArvernDebugError(
                f"unknown I2C adapter {adapter!r} (expected 'usb-iss' or 'ft232h')")
        transport = I2cTransport(backend, target_addr=target_addr, read_timeout=timeout)
        dm = cls._connect_dm(transport, timeout)
        _log(f"I2C ({adapter}) link up: target 0x{target_addr:02x} @ {speed}, "
             f"pipeline window={dm.pipeline_window} (I2C is un-pipelined -- "
             "one write-then-read per transaction)")
        return cls(dm)

    @classmethod
    def open_jtag(cls, url=None, frequency=1_000_000, timeout=1.0,
                  idle=None, pipeline=None, log=None) -> "Target":
        """Open a JTAG link to the standard RISC-V JTAG DTM (via an FTDI MPSSE,
        e.g. an FT232H), bring the DM up, and return a Target.

        ``url`` is a pyftdi device URL (``ftdi://ftdi:232h/1`` = the first FT232H)
        -- MPSSE is libusb, not a COM port, so a ``/dev`` path does not apply.
        ``frequency`` is the TCK rate (Hz). ``idle`` overrides the DTM's
        ``dtmcs.idle`` Run-Test/Idle hint. ``pipeline`` forces DMI batching on/off
        (None = the ARVERN_JTAG_PIPELINE env default); the interactive gdbserver
        passes False because pipelining is only safe for controlled bulk transfers.
        """
        _log = log or (lambda _m: None)
        from .transport.jtag import JtagTransport, DEFAULT_URL
        # a /dev path from auto-detect doesn't apply to libusb MPSSE
        url = url if (url and str(url).startswith("ftdi://")) else DEFAULT_URL
        transport = JtagTransport(url=url, frequency=frequency, timeout=timeout,
                                  idle=idle, pipeline=pipeline)
        dm = cls._connect_dm(transport, timeout)
        _log(f"JTAG link up on {transport.url}: IDCODE=0x{transport.idcode:08x}, "
             f"dtmcs=0x{transport.dtmcs:08x} (idle={transport.idle_cycles}), "
             f"pipeline window={dm.pipeline_window} "
             f"({'batched' if dm.pipeline_window > 1 else 'un-pipelined'})")
        return cls(dm)

    @staticmethod
    def _connect_dm(transport, timeout):
        """Bring the DM up over ``transport``; close the transport (releasing the
        port / USB device) if that fails, so a retry can open it again."""
        dm = DebugModule.over(transport, timeout=timeout)
        try:
            dm.connect()
        except BaseException:
            try:
                transport.close()
            except Exception:  # noqa: BLE001 -- keep the original error
                pass
            raise
        return dm

    @classmethod
    def open_mock(cls, dm_model=None, timeout=1.0) -> "Target":
        """Open a Target on an in-process mock DTM (for tests/demos)."""
        from .mock.transport import LoopbackTransport

        dm = DebugModule.over(LoopbackTransport(dm_model), timeout=timeout)
        dm.connect()
        return cls(dm)

    def close(self) -> None:
        self.dm.close()

    # -- run control (delegates) ----------------------------------------------
    def halt(self):
        self.dm.halt()

    def resume(self):
        self.dm.resume()

    def step(self):
        self.dm.step()

    def reset(self):
        self.dm.reset()

    def reset_halt(self):
        self.dm.reset_halt()

    def is_halted(self) -> bool:
        return self.dm.is_halted()

    # -- registers -------------------------------------------------------------
    def read_reg(self, n: int) -> int:
        return self.dm.read_gpr(n)

    def write_reg(self, n: int, value: int) -> None:
        self.dm.write_gpr(n, value)

    def read_csr(self, csr: int) -> int:
        return self.dm.read_csr(csr)

    def write_csr(self, csr: int, value: int) -> None:
        self.dm.write_csr(csr, value)

    def pc(self) -> int:
        """The resume PC (``dpc``); valid while halted."""
        return self.dm.read_csr(REGNO_DPC)

    def registers(self) -> dict:
        """Return {'x0'..'x31': value, 'pc': dpc} (hart must be halted).

        Uses the DM's fast register-file stream (abstractauto + post-increment)
        when available, falling back to per-register reads otherwise."""
        vals = self.dm.read_gprs()
        regs = {f"x{i}": vals[i] for i in range(32)}
        regs["pc"] = self.pc()
        return regs

    # -- memory (byte-oriented, little-endian) --------------------------------
    def read_word(self, addr: int) -> int:
        return self.dm.sba_read32(addr)

    def write_word(self, addr: int, value: int) -> None:
        self.dm.sba_write32(addr, value)

    def read_mem(self, addr: int, length: int) -> bytes:
        """Read ``length`` bytes from ``addr`` (any alignment)."""
        if length <= 0:
            return b""
        start = addr & ~0x3
        end = (addr + length + 3) & ~0x3
        words = self.dm.read_mem_block(start, (end - start) // 4)
        buf = b"".join(w.to_bytes(4, "little") for w in words)
        off = addr - start
        return buf[off:off + length]

    def write_mem(self, addr: int, data: bytes) -> None:
        """Write ``data`` bytes at ``addr`` (any alignment; edges via RMW)."""
        data = bytes(data)
        if not data:
            return
        start, words = self._to_words(addr, data)
        self.dm.write_mem_block(start, words)

    def _to_words(self, addr: int, data: bytes):
        """Return ``(start_word_addr, [words])`` to write ``data`` at ``addr``.

        Only the partial edge words are read back (read-modify-write) -- the
        first word when ``addr`` is unaligned, the last when the end is -- so an
        image whose length isn't a multiple of 4 costs one extra word read, not
        a read of the whole span. A fully word-aligned image needs no bus reads.
        """
        start = addr & ~0x3
        end = (addr + len(data) + 3) & ~0x3
        buf = bytearray(end - start)
        head = bool(addr & 0x3)
        tail = bool((addr + len(data)) & 0x3)
        if end - start == 4:
            if head or tail:
                buf[0:4] = self.dm.read_mem_block(start, 1)[0].to_bytes(4, "little")
        else:
            if head:
                buf[0:4] = self.dm.read_mem_block(start, 1)[0].to_bytes(4, "little")
            if tail:
                buf[-4:] = self.dm.read_mem_block(end - 4, 1)[0].to_bytes(4, "little")
        off = addr - start
        buf[off:off + len(data)] = data
        words = [int.from_bytes(buf[i:i + 4], "little") for i in range(0, len(buf), 4)]
        return start, words

    # -- image loading ---------------------------------------------------------
    # Each segment is loaded in a SINGLE SBA block op: one address setup for the
    # whole segment, then windowed request pipelining. Progress is reported from
    # inside the block op -- one call per pipelined batch -- so the bar stays
    # smooth at batch granularity.

    @staticmethod
    def _seg_reporter(reporter, phase, base, seg_len, total):
        """Adapt a block op's word progress to the byte/phase progress bar.

        The block op reports ``(done_words, total_words)`` for one segment; this
        maps it to cumulative bytes across the whole image: ``base`` is the byte
        count of already-finished segments, ``seg_len`` this segment's byte
        length (its last word may be partial, so clamp), ``total`` the image size.
        """
        def cb(done_words, _total_words):
            seg_done = min(seg_len, done_words * 4)
            reporter(base + seg_done, total, phase)
        return cb

    def _write_segment(self, addr, data, wprogress=None) -> None:
        if not data:
            if wprogress:
                wprogress(0, 0)
            return
        start, words = self._to_words(addr, data)
        self.dm.write_mem_block(start, words, progress=wprogress)

    def _verify_segment(self, addr, data, wprogress=None) -> None:
        if not data:
            if wprogress:
                wprogress(0, 0)
            return
        start = addr & ~0x3
        end = (addr + len(data) + 3) & ~0x3
        words = self.dm.read_mem_block(start, (end - start) // 4, progress=wprogress)
        buf = b"".join(w.to_bytes(4, "little") for w in words)
        off = addr - start
        readback = buf[off:off + len(data)]
        if readback != data:
            for i, (a, b) in enumerate(zip(readback, data)):
                if a != b:
                    raise DmError(
                        f"verify failed at 0x{addr + i:08x}: "
                        f"wrote 0x{b:02x}, read 0x{a:02x}"
                    )
            raise DmError("verify failed (length mismatch)")

    def load_binary(self, addr: int, data: bytes, verify: bool = True,
                    progress=None) -> None:
        """Write a raw binary image to ``addr`` and optionally verify it back.

        ``progress``, if given, is called as ``progress(done, total, phase)``
        with ``phase`` in ``{"write", "verify"}`` as bytes move over the link.
        """
        data = bytes(data)
        total = len(data)
        wp = self._seg_reporter(progress, "write", 0, total, total) if progress else None
        self._write_segment(addr, data, wp)
        if verify:
            vp = self._seg_reporter(progress, "verify", 0, total, total) if progress else None
            self._verify_segment(addr, data, vp)

    def load_elf(self, source, verify: bool = True, progress=None):
        """Parse an RV32 ELF and SBA-write each PT_LOAD segment to its load address.

        ``source`` is a path or raw ``bytes``. Returns the parsed
        :class:`arvern_debug.elf.ElfImage` (entry point + segments) so callers
        can report/act on the entry address. Loading is filesz-only per
        segment; see :func:`arvern_debug.elf.parse_elf` for the bss rationale.

        All segments are written first, then (optionally) all verified, so
        ``progress`` reports one continuous ``write`` pass and one ``verify``
        pass across the whole image rather than interleaving per segment.
        """
        from .elf import parse_elf

        image = parse_elf(source)
        total = image.total_bytes

        base = 0
        for seg in image.segments:
            wp = self._seg_reporter(progress, "write", base, len(seg.data), total) if progress else None
            self._write_segment(seg.paddr, seg.data, wp)
            base += len(seg.data)

        if verify:
            base = 0
            for seg in image.segments:
                vp = self._seg_reporter(progress, "verify", base, len(seg.data), total) if progress else None
                self._verify_segment(seg.paddr, seg.data, vp)
                base += len(seg.data)

        return image

    # -- status ----------------------------------------------------------------
    def info(self) -> dict:
        st = self.dm.dmstatus()
        return {
            "dmstatus": st,
            "dm_version": st & 0xF,
            "halted": bool(st & (1 << 9)),
            "running": bool(st & (1 << 11)),
            "havereset": bool(st & (1 << 19)),
        }

    def __repr__(self) -> str:
        return f"Target(dm={self.dm!r})"
