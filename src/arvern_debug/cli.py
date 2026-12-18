# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.cli
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""``arvern-cli`` command-line front-end.

The headless workhorse: run control, memory/register peek-poke, and image
loading over the arv_dtm debug link (UART, I2C or JTAG), built on this package's
DMI/DM stack.

Examples::

    arvern-cli -p /dev/cu.usbserial-XX info
    arvern-cli -p /dev/cu.usbserial-XX halt
    arvern-cli -p /dev/cu.usbserial-XX regs
    arvern-cli -p /dev/cu.usbserial-XX read 0x20000000 64
    arvern-cli -p /dev/cu.usbserial-XX write 0x20000000 0xdeadbeef
    arvern-cli -p /dev/cu.usbserial-XX load firmware.bin --addr 0x20000000 --run
"""

from __future__ import annotations

import argparse
import logging
import sys

from . import __version__
from .argtypes import positive_int, ranged_int
from .csr import id_text
from .errors import ArvernDebugError
from .ports import resolve_link
from .progress import ProgressReporter
from .target import ADAPTERS, PLANNED_TRANSPORTS, TRANSPORTS, Target


def _int(s: str) -> int:
    """Parse an int in any base (0x.., 0b.., decimal)."""
    return int(s, 0)


_ranged = ranged_int          # local aliases (kept for readability below)
_positive_int = positive_int


def _ensure_halted(t: Target) -> None:
    """Register/CSR access requires a halted hart: they go through the abstract
    Access Register command, which is only serviced in Debug Mode.

    MEMORY does NOT need this. SBA arbitrates for the core's data AHB port, so it
    works on a running hart -- see ``arvern/doc/debug_interface.md`` §1. Halting to
    read memory would stop a live system for no reason, which is exactly what the
    Debug Spec's "Minimally Intrusive Debugging" section exists to avoid.

    Auto-halt and tell the user, matching typical debugger behaviour; the user
    resumes explicitly when done."""
    if not t.is_halted():
        t.halt()
        print("note: halted the hart (register/CSR access requires halt)",
              file=sys.stderr)


def _hexdump(data: bytes, base: int = 0) -> str:
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off:off + 16]
        hexpart = " ".join(f"{b:02x}" for b in chunk)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{base + off:08x}  {hexpart:<47}  {asc}")
    return "\n".join(lines)


# -- command handlers ---------------------------------------------------------
def _cmd_info(t: Target, args) -> int:
    info = t.info()
    state = "halted" if info["halted"] else ("running" if info["running"] else "unavailable")
    print(f"DMI link up. Debug Module version = {info['dm_version']} (1.0 == 3)")
    idcode = getattr(t.dm.dmi.transport, "idcode", None)
    if idcode is not None:
        print(f"JTAG IDCODE = {id_text('idcode', idcode)}")
    print(f"dmstatus = 0x{info['dmstatus']:08x}  ->  hart {state}"
          + ("  (havereset)" if info["havereset"] else ""))
    return 0


def _cmd_halt(t: Target, args) -> int:
    t.halt()
    print("hart halted")
    return 0


def _cmd_resume(t: Target, args) -> int:
    t.resume()
    print("hart resumed")
    return 0


def _cmd_step(t: Target, args) -> int:
    _ensure_halted(t)
    t.step()
    print(f"stepped; pc = 0x{t.pc():08x}")
    return 0


def _cmd_reset(t: Target, args) -> int:
    if args.halt:
        t.reset_halt()
        print("system reset; hart halted at reset vector")
    else:
        t.reset()
        print("system reset; hart running")
    return 0


def _cmd_regs(t: Target, args) -> int:
    _ensure_halted(t)
    regs = t.registers()
    for i in range(0, t.dm.gpr_count(), 4):
        cols = "  ".join(f"x{j:<2}=0x{regs[f'x{j}']:08x}" for j in range(i, i + 4))
        print(cols)
    print(f"pc =0x{regs['pc']:08x}")
    return 0


def _cmd_reg(t: Target, args) -> int:
    _ensure_halted(t)
    if args.value is None:
        print(f"x{args.n} = 0x{t.read_reg(args.n):08x}")
    else:
        t.write_reg(args.n, args.value)
        print(f"x{args.n} <- 0x{args.value:08x}")
    return 0


def _cmd_csr(t: Target, args) -> int:
    _ensure_halted(t)
    if args.value is None:
        print(f"csr 0x{args.addr:03x} = 0x{t.read_csr(args.addr):08x}")
    else:
        t.write_csr(args.addr, args.value)
        print(f"csr 0x{args.addr:03x} <- 0x{args.value:08x}")
    return 0


def _cmd_read(t: Target, args) -> int:
    # No halt: SBA reads a running hart's memory without disturbing it.
    if args.length == 4 and (args.addr & 3) == 0 and not args.dump:
        print(f"0x{args.addr:08x}: 0x{t.read_word(args.addr):08x}")
    else:
        data = t.read_mem(args.addr, args.length)
        print(_hexdump(data, args.addr))
    return 0


def _cmd_write(t: Target, args) -> int:
    # No halt, as for read. `load` still halts: downloading code under a running
    # hart is a different proposition from poking data.
    if args.bytes:
        data = bytes(v & 0xFF for v in args.values)
        t.write_mem(args.addr, data)
        print(f"wrote {len(data)} bytes at 0x{args.addr:08x}")
    else:
        for i, v in enumerate(args.values):
            t.write_word(args.addr + 4 * i, v)
        print(f"wrote {len(args.values)} word(s) at 0x{args.addr:08x}")
    return 0


def _cmd_load(t: Target, args) -> int:
    with open(args.file, "rb") as fh:
        data = fh.read()
    t.halt()
    bar = ProgressReporter(enabled=(False if args.no_progress else None))
    if data[:4] == b"\x7fELF":
        # Addresses come from the ELF program headers; --addr does not apply.
        if args.addr != 0x20000000:
            print(
                f"warning: --addr 0x{args.addr:08x} ignored for an ELF image "
                "(load addresses come from its segments)"
            )
        try:
            image = t.load_elf(data, verify=not args.no_verify, progress=bar)
        except Exception:
            bar.close()
            raise
        for seg in image.segments:
            print(f"  segment -> 0x{seg.paddr:08x}  {len(seg.data)} bytes")
        print(
            f"loaded {image.total_bytes} bytes in {len(image.segments)} "
            f"segment(s)" + ("" if args.no_verify else " (verified)")
        )
        print(f"entry = 0x{image.entry:08x}")
    else:
        print(f"loading {len(data)} bytes to 0x{args.addr:08x} ...")
        try:
            t.load_binary(args.addr, data, verify=not args.no_verify, progress=bar)
        except Exception:
            bar.close()
            raise
        print("load OK" + ("" if args.no_verify else " (verified)"))
    if args.run:
        # reset() jumps to the reset vector (0x20000000 = pmem on this board);
        # for a normally-linked firmware that equals the ELF entry printed above.
        t.reset()
        print("reset; running")
    return 0


# -- parser -------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="arvern-cli",
        description="Host debug tool for the aRVern RISC-V core, over the arv_dtm "
                    "debug link (UART, I2C or JTAG).",
    )
    p.add_argument("--version", action="version", version=f"arvern-cli {__version__}")
    p.add_argument("--transport", default="uart",
                   choices=TRANSPORTS + PLANNED_TRANSPORTS, metavar="LINK",
                   help="DTM link: " + ", ".join(TRANSPORTS)
                        + " (default uart); planned: " + ", ".join(PLANNED_TRANSPORTS))
    p.add_argument("--adapter", default="auto", choices=ADAPTERS,
                   help="host USB bridge: auto (detect, default), generic (any "
                        "USB-serial), usb-iss, or ft232h -- must fit --transport")
    p.add_argument("-p", "--port", default=None,
                   help="serial device (e.g. /dev/cu.usbserial-XX, COM4); "
                        "omit or pass 'auto' to auto-detect the sole USB serial port")
    p.add_argument("-b", "--baud", type=_positive_int, default=115200, help="host baud (default 115200)")
    p.add_argument("-t", "--timeout", type=float, default=1.0, help="per-op timeout in seconds")
    p.add_argument("--break-baud", type=_positive_int, default=300, dest="break_baud",
                   help="baud for the auto-baud break re-arm frame (default 300)")
    p.add_argument("--slow", action="store_true",
                   help="disable FTDI fast mode (use the standard VCP driver)")
    p.add_argument("--i2c-addr", type=_ranged("I2C address", 0, 0x7F), default=0x30,
                   dest="i2c_addr",
                   metavar="ADDR", help="I2C target address for --transport i2c "
                                        "(7-bit, default 0x30)")
    p.add_argument("--i2c-speed", default="400k", dest="i2c_speed",
                   choices=("100k", "400k", "1000k"),
                   help="I2C SCL bus speed for --transport i2c (default 400k)")
    p.add_argument("--jtag-freq", type=float, default=1_000_000, dest="jtag_freq",
                   metavar="HZ", help="TCK frequency in Hz for --transport jtag "
                                      "(default 1000000 = 1 MHz)")
    p.add_argument("-v", "--verbose", action="count", default=0, help="-v info, -vv debug (raw frames on UART links)")

    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("info", help="show DMI link + hart status").set_defaults(func=_cmd_info)
    sub.add_parser("halt", help="halt the hart").set_defaults(func=_cmd_halt)
    sub.add_parser("resume", help="resume the hart").set_defaults(func=_cmd_resume)
    sub.add_parser("step", help="single-step one instruction").set_defaults(func=_cmd_step)

    sp = sub.add_parser("reset", help="reset the system (ndmreset)")
    sp.add_argument("--halt", action="store_true", help="halt at the reset vector (reset-halt)")
    sp.set_defaults(func=_cmd_reset)

    sub.add_parser("regs", help="dump all GPRs + pc").set_defaults(func=_cmd_regs)

    sp = sub.add_parser("reg", help="read/write a GPR")
    sp.add_argument("n", type=_ranged("register index", 0, 31), help="register index 0..31")
    sp.add_argument("value", type=_int, nargs="?", default=None, help="value to write (omit to read)")
    sp.set_defaults(func=_cmd_reg)

    sp = sub.add_parser("csr", help="read/write a CSR")
    sp.add_argument("addr", type=_ranged("CSR address", 0, 0xFFF), help="CSR address (12-bit)")
    sp.add_argument("value", type=_int, nargs="?", default=None, help="value to write (omit to read)")
    sp.set_defaults(func=_cmd_csr)

    sp = sub.add_parser("read", help="read memory (SBA)")
    sp.add_argument("addr", type=_int)
    sp.add_argument("length", type=_int, nargs="?", default=4, help="bytes to read (default 4)")
    sp.add_argument("--dump", action="store_true", help="force hexdump even for a single word")
    sp.set_defaults(func=_cmd_read)

    sp = sub.add_parser("write", help="write memory (SBA)")
    sp.add_argument("addr", type=_int)
    sp.add_argument("values", type=_int, nargs="+", help="word value(s), or byte values with --bytes")
    sp.add_argument("--bytes", action="store_true", help="treat values as bytes, not words")
    sp.set_defaults(func=_cmd_write)

    sp = sub.add_parser("load", help="load an ELF or raw binary image over SBA")
    sp.add_argument("file", help="ELF (auto-detected) or raw binary")
    sp.add_argument("--addr", type=_int, default=0x20000000, help="raw-binary load address (default 0x20000000; ignored for ELF)")
    sp.add_argument("--no-verify", action="store_true", help="skip read-back verify")
    sp.add_argument("--no-progress", action="store_true",
                    help="disable the load progress bar (auto-off when not a TTY)")
    sp.add_argument("--run", action="store_true", help="reset & run after loading")
    sp.set_defaults(func=_cmd_load)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    level = logging.WARNING
    if args.verbose == 1:
        level = logging.INFO
    elif args.verbose >= 2:
        level = logging.DEBUG
    logging.basicConfig(level=level, format="%(name)s: %(message)s")

    # Fail on a missing/unreadable image BEFORE touching the link.
    if getattr(args, "file", None) is not None:
        try:
            with open(args.file, "rb"):
                pass
        except OSError as exc:
            print(f"error: cannot read {args.file}: {exc.strerror or exc}", file=sys.stderr)
            return 2

    try:
        port, adapter, detected = resolve_link(args.transport, args.port, args.adapter)
        if detected:
            print(f"auto-detected port: {port}", file=sys.stderr)
        target = Target.open_link(
            args.transport, port=port, baud=args.baud, timeout=args.timeout,
            break_baud=args.break_baud, fast=("off" if args.slow else "auto"),
            i2c_addr=args.i2c_addr, i2c_speed=args.i2c_speed,
            jtag_freq=args.jtag_freq, adapter=adapter,
        )
    except (ArvernDebugError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        return args.func(target, args)
    except (ArvernDebugError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        target.close()


if __name__ == "__main__":
    sys.exit(main())
