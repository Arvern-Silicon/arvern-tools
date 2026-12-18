#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""UART link diagnostic for the aRVern UART DTM (DTM_TYPE=1).

Auto-detects the host adapter -- a plain USB-serial (FTDI / CP210x / CH340 …) or a
USB-ISS in serial mode -- and walks the link step by step, reporting PASS/FAIL and
a fix hint at each layer (adapter -> auto-baud -> DM / SBA). Exit code 0 = healthy.

    python diagnostics/uart_diag.py                 # auto-detect, full link check
    python diagnostics/uart_diag.py -b 400000
    python diagnostics/uart_diag.py --adapter usb-iss

Deeper byte-level bisection for a totally dead link (plain serial adapters):
    python diagnostics/uart_diag.py --loopback      # jumper adapter TX<->RX, or a board UART_RX->TX loop
    python diagnostics/uart_diag.py --sniff 3       # send 0x80, print whatever returns
    python diagnostics/uart_diag.py --scan          # try 0x80 across bauds
"""
import argparse
import time

from _common import Diag, check_dm, resolve_adapter, usb_iss_present


def _open_raw(port, baud):
    import serial
    return serial.Serial(port, baudrate=baud, bytesize=8, parity="N",
                         stopbits=1, timeout=0.1)


# -- deep byte-level bisection modes (plain serial only) ----------------------
def mode_loopback(port, baud):
    print(f"# LOOPBACK on {port} @ {baud}\n"
          f"  (jumper the adapter's TX<->RX, or a board-side UART_RX->UART_TX loop)\n")
    ser = _open_raw(port, baud); ser.reset_input_buffer()
    pat = bytes([0x80, 0x55, 0xAA, 0x00, 0xFF, 0x5A])
    ser.write(pat); ser.flush(); time.sleep(0.2)
    got = ser.read(len(pat)); ser.close()
    print(f"  sent {pat.hex()}\n  recv {got.hex() or '<nothing>'}")
    if got == pat:
        print("  PASS -- the looped path works. If it was a board-side loop, the whole "
              "physical path (adapter+wires+pins) is good; suspect the DTM/build.")
        return 0
    print("  FAIL -- " + ("nothing echoed: jumper missing / TX-RX pins wrong / bad port."
                          if not got else "garbled: baud or adapter issue."))
    return 1


def mode_sniff(port, baud, secs):
    print(f"# SNIFF on {port} @ {baud} for {secs}s (poking 0x80 every 200 ms)\n")
    ser = _open_raw(port, baud); ser.reset_input_buffer()
    end = time.monotonic() + secs; last = 0.0; total = bytearray()
    while time.monotonic() < end:
        now = time.monotonic()
        if now - last > 0.2:
            ser.write(bytes([0x80])); ser.flush(); last = now
        chunk = ser.read(64)
        if chunk:
            total += chunk; print(f"  <- {chunk.hex()}")
    ser.close()
    if total:
        print(f"  PASS -- {len(total)} byte(s) came back; the DTM's TX reaches the host."
              + ("  (saw 0x80 = the auto-baud echo -- very close!)" if 0x80 in total else ""))
        return 0
    print("  FAIL -- total silence: nothing from the DTM (TX wiring / DEBUG_EN / wrong transport).")
    return 1


def mode_scan(port):
    print(f"# BAUD SCAN on {port} (auto-baud should make this irrelevant)\n")
    hit = False
    for b in (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600):
        try:
            ser = _open_raw(port, b)
        except Exception as exc:  # noqa: BLE001
            print(f"  {b:>7}: open failed ({exc})"); continue
        ser.reset_input_buffer(); ser.write(bytes([0x80])); ser.flush(); time.sleep(0.15)
        got = ser.read(4); ser.close()
        mark = " <- 0x80 echo!" if got and got[0] == 0x80 else ""
        print(f"  {b:>7}: {got.hex() or '<silence>'}{mark}"); hit = hit or bool(mark)
    print("\n  " + ("PASS -- got an echo; link alive." if hit else "FAIL -- no echo at any baud."))
    return 0 if hit else 1


# -- default: full layered link check -----------------------------------------
def full_check(args):
    from arvern_debug.target import Target
    from arvern_debug.ports import autodetect_port, ftdi_url_for_device
    from arvern_debug.errors import ArvernDebugError

    d = Diag(f"UART diagnostic (baud {args.baud})")
    adapter = resolve_adapter(d, "uart", args.adapter)
    if adapter is None:
        return d.done()
    try:
        port = args.port or autodetect_port(adapter)
        d.ok("serial port", port)
    except ArvernDebugError as exc:
        d.fail("serial port", str(exc), "pass -p <port>"); return d.done()

    if adapter == "usb-iss":
        if not usb_iss_present(d, port):
            return d.done()
    else:
        d.ok("FTDI fast mode",
             "available (libusb)" if ftdi_url_for_device(port)
             else "n/a -- plain serial, standard driver")

    try:
        t = Target.open_uart(port, baud=args.baud, adapter=adapter, log=lambda _m: None)
        d.ok("link up (auto-baud handshake)")
    except (ArvernDebugError, OSError, ValueError) as exc:
        d.fail("link up (auto-baud handshake)", str(exc),
               "check TX->DTM RX / RX<-DTM TX / GND, DEBUG_EN=1, DTM_TYPE=1; "
               "bisect with --loopback / --sniff / --scan")
        return d.done()
    try:
        check_dm(d, t, args.sba_addr)
    finally:
        t.close()
    return d.done()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--port", default=None, help="serial port (default: auto-detect)")
    ap.add_argument("--adapter", default="auto", choices=("auto", "generic", "usb-iss"))
    ap.add_argument("-b", "--baud", type=int, default=115200)
    ap.add_argument("--sba-addr", type=lambda s: int(s, 0), default=0x20000000,
                    help="address for the SBA read check (default 0x20000000)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--loopback", action="store_true", help="byte-level loopback test")
    g.add_argument("--sniff", type=float, metavar="SECS", help="listen for DTM bytes")
    g.add_argument("--scan", action="store_true", help="try 0x80 across bauds")
    a = ap.parse_args()

    if a.baud <= 0:
        ap.error(f"-b/--baud must be positive, got {a.baud}")
    if a.loopback or a.sniff is not None or a.scan:
        from arvern_debug.ports import autodetect_port
        from arvern_debug.errors import ArvernDebugError
        try:
            port = a.port or autodetect_port()
            if a.loopback:
                return mode_loopback(port, a.baud)
            if a.sniff is not None:
                return mode_sniff(port, a.baud, a.sniff)
            return mode_scan(port)
        except (ArvernDebugError, OSError, ValueError) as exc:  # no port / open failed / unplugged
            print(f"  FAIL -- {exc}")
            return 1
    return full_check(a)


if __name__ == "__main__":
    raise SystemExit(main())
