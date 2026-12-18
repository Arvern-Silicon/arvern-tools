# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.loader
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""``arvern-loader`` -- the flash-and-go front-end.

A deliberately thin companion to ``arvern-cli``: point it at a firmware image
and it halts the hart, SBA-writes the image, verifies, and (by default) resets
so the firmware runs. It duplicates *no* load logic -- everything routes through
the same :meth:`arvern_debug.target.Target.load_elf` / ``load_binary`` core the
``arvern-cli load`` subcommand uses. Reach for ``arvern-cli`` when you want
to inspect/poke a halted core; reach for ``arvern-loader`` when you just want an
image on the board.

Examples::

    arvern-loader -p /dev/cu.usbserial-XX leds.elf            # load + reset & run
    arvern-loader -p /dev/cu.usbserial-XX leds.elf --no-run   # load, leave halted
    arvern-loader -p /dev/cu.usbserial-XX app.bin --addr 0x20000000
"""

from __future__ import annotations

import argparse
import logging
import sys
import time

from . import __version__
from .argtypes import i2c_addr as _i2c_addr_type, positive_int
from .dm import REGNO_DPC
from .errors import ArvernDebugError
from .ports import resolve_link
from .progress import ProgressReporter
from .target import ADAPTERS, PLANNED_TRANSPORTS, TRANSPORTS, Target


def _int(s: str) -> int:
    """Parse an int in any base (0x.., 0b.., decimal)."""
    return int(s, 0)


def _fmt_duration(sec: float) -> str:
    """Human-friendly elapsed time: ``ms`` under a second, else ``s``."""
    return f"{sec * 1000:.0f} ms" if sec < 1.0 else f"{sec:.2f} s"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="arvern-loader",
        description="Load a firmware image onto the aRVern core over the arv_dtm "
                    "debug link (UART, I2C or JTAG).",
    )
    p.add_argument("--version", action="version", version=f"arvern-loader {__version__}")
    p.add_argument("file", help="firmware image: ELF (auto-detected) or raw binary")
    p.add_argument("--transport", default="uart",
                   choices=TRANSPORTS + PLANNED_TRANSPORTS, metavar="LINK",
                   help="DTM link: " + ", ".join(TRANSPORTS)
                        + " (default uart); planned: " + ", ".join(PLANNED_TRANSPORTS))
    p.add_argument("--adapter", default="auto", choices=ADAPTERS,
                   help="host USB bridge: auto (detect what's plugged in, default), "
                        "generic (any plain USB-serial), usb-iss, or ft232h. Must be "
                        "able to drive --transport (uart:generic/usb-iss · "
                        "i2c:usb-iss/ft232h · jtag:ft232h).")
    p.add_argument("-p", "--port", default=None,
                   help="serial device (e.g. /dev/cu.usbserial-XX, COM4); "
                        "omit or pass 'auto' to auto-detect the sole USB serial port")
    p.add_argument("-b", "--baud", type=positive_int, default=115200, help="host baud (default 115200)")
    p.add_argument("-t", "--timeout", type=float, default=1.0, help="per-op timeout in seconds")
    p.add_argument("--break-baud", type=positive_int, default=300, dest="break_baud",
                   help="baud for the auto-baud break re-arm frame (default 300)")
    p.add_argument("--i2c-addr", type=_i2c_addr_type, default=0x30, dest="i2c_addr",
                   metavar="ADDR", help="I2C target address for --transport i2c "
                                        "(7-bit, default 0x30)")
    p.add_argument("--i2c-speed", default="400k", dest="i2c_speed",
                   choices=("100k", "400k", "1000k"),
                   help="I2C SCL bus speed for --transport i2c (default 400k)")
    p.add_argument("--jtag-freq", type=float, default=1_000_000, dest="jtag_freq",
                   metavar="HZ", help="TCK frequency in Hz for --transport jtag "
                                      "(default 1000000 = 1 MHz)")
    p.add_argument("--slow", action="store_true",
                   help="disable FTDI fast mode (use the standard VCP driver)")
    p.add_argument("--addr", type=_int, default=0x20000000,
                   help="raw-binary load address (default 0x20000000; ignored for ELF)")
    p.add_argument("--no-verify", action="store_true", help="skip read-back verify")
    p.add_argument("--no-progress", action="store_true",
                   help="disable the load progress bar (auto-off when not a TTY)")
    p.add_argument("--no-run", action="store_true",
                   help="load only; leave the hart halted instead of reset & run")
    p.add_argument("-v", "--verbose", action="count", default=0,
                   help="-v info, -vv debug (raw frames on UART links)")
    return p


def _load(t: Target, args) -> int:
    with open(args.file, "rb") as fh:
        data = fh.read()
    t.halt()
    verify = not args.no_verify
    bar = ProgressReporter(enabled=(False if args.no_progress else None))
    if data[:4] == b"\x7fELF":
        if args.addr != 0x20000000:
            print(
                f"warning: --addr 0x{args.addr:08x} ignored for an ELF image "
                "(load addresses come from its segments)",
                file=sys.stderr,
            )
        t0 = time.perf_counter()
        try:
            image = t.load_elf(data, verify=verify, progress=bar)
        except Exception:
            bar.close()
            raise
        elapsed = time.perf_counter() - t0
        for seg in image.segments:
            print(f"  segment -> 0x{seg.paddr:08x}  {len(seg.data)} bytes")
        print(
            f"loaded {image.total_bytes} bytes in {len(image.segments)} segment(s)"
            + ("" if not verify else " (verified)")
        )
        print(f"entry = 0x{image.entry:08x}")
        print(f"load time: {_fmt_duration(elapsed)}")
    else:
        print(f"loading {len(data)} bytes to 0x{args.addr:08x} ...")
        t0 = time.perf_counter()
        try:
            t.load_binary(args.addr, data, verify=verify, progress=bar)
        except Exception:
            bar.close()
            raise
        elapsed = time.perf_counter() - t0
        print("load OK" + ("" if not verify else " (verified)"))
        print(f"load time: {_fmt_duration(elapsed)}")

    entry = image.entry if data[:4] == b"\x7fELF" else None
    if entry is not None:
        # Start at the ELF entry point, not wherever the hardware reset vector
        # happens to be (they differ for e.g. a RAM-linked image): reset-halt so
        # peripherals still come up clean, point dpc at e_entry, then run.
        if args.no_run:
            t.write_csr(REGNO_DPC, entry)
            print(f"hart left halted at entry 0x{entry:08x} (--no-run)")
        else:
            t.reset_halt()
            # resethaltreq persists across the reset it acted on: clear it, or
            # every later board reset would leave the core halted.
            t.dm.clr_resethaltreq()
            t.write_csr(REGNO_DPC, entry)
            t.resume()
            print(f"reset; running from entry 0x{entry:08x}")
    elif args.no_run:
        print("hart left halted (--no-run)")
    else:
        t.reset()
        print("reset; running")
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    level = logging.WARNING
    if args.verbose == 1:
        level = logging.INFO
    elif args.verbose >= 2:
        level = logging.DEBUG
    logging.basicConfig(level=level, format="%(name)s: %(message)s")
    print(f"arvern-loader {__version__}", file=sys.stderr)   # startup banner

    # Fail on a missing/unreadable image BEFORE touching the link.
    try:
        with open(args.file, "rb"):
            pass
    except OSError as exc:
        print(f"error: cannot read {args.file}: {exc.strerror or exc}", file=sys.stderr)
        return 2

    try:
        port, adapter, detected = resolve_link(args.transport, args.port, args.adapter)
        # JTAG and I2C over an FT232H ride a pyftdi URL over libusb, not a /dev
        # port: -p (if given) is that URL, else the first FT232H.
        if args.transport == "jtag":
            print(f"adapter: ft232h  TCK: {args.jtag_freq/1e6:g} MHz", file=sys.stderr)
        elif port is None:
            if args.transport == "i2c":
                print(f"adapter: {adapter}", file=sys.stderr)
        else:
            print(f"port: {port}" + (" (auto-detected)" if detected else ""),
                  file=sys.stderr)
            if args.transport != "i2c":      # baud is a UART notion; I2C uses --i2c-speed
                print(f"baud: {args.baud}", file=sys.stderr)
        target = Target.open_link(
            args.transport, port=port, baud=args.baud,
            timeout=args.timeout, break_baud=args.break_baud,
            fast=("off" if args.slow else "auto"), i2c_addr=args.i2c_addr,
            i2c_speed=args.i2c_speed, jtag_freq=args.jtag_freq, adapter=adapter,
            log=lambda m: print(m, file=sys.stderr),
        )
    except (ArvernDebugError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        return _load(target, args)
    except (ArvernDebugError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        target.close()


if __name__ == "__main__":
    sys.exit(main())
