#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""I2C link diagnostic for the aRVern I2C DTM (DTM_TYPE=2).

Auto-detects the host adapter -- a USB-ISS (serial-port command protocol) or an
FT232H MPSSE breakout (libusb/pyftdi) -- and walks the link layer by layer,
reporting PASS/FAIL and a fix hint at each step (adapter -> DTM ACK -> DM / SBA).
Exit code 0 = healthy.

    python diagnostics/i2c_diag.py                       # auto-detect, full check
    python diagnostics/i2c_diag.py --i2c-addr 0x30 --i2c-speed 400k
    python diagnostics/i2c_diag.py --adapter usb-iss -p /dev/cu.usbmodemXXXX
    python diagnostics/i2c_diag.py --adapter ft232h --url ftdi://ftdi:232h/1

Wiring: SDA/SCL to the DTM's I2C pins, common GND, and pull-ups to 3V3 (the
FT232H breakout has none of its own).
"""
import argparse

from _common import Diag, check_dm, resolve_adapter, usb_iss_present


def full_check(args):
    from arvern_debug.target import Target
    from arvern_debug.errors import ArvernDebugError

    d = Diag(f"I2C diagnostic (addr 0x{args.i2c_addr:02x}, speed {args.i2c_speed})")
    adapter = resolve_adapter(d, "i2c", args.adapter)
    if adapter is None:
        return d.done()

    if adapter == "usb-iss":
        from arvern_debug.ports import autodetect_port
        try:
            endpoint = args.port or autodetect_port("usb-iss")
            d.ok("serial port", endpoint)
        except ArvernDebugError as exc:
            d.fail("serial port", str(exc), "pass -p <port>")
            return d.done()
        if not usb_iss_present(d, endpoint):
            return d.done()
    else:  # ft232h
        from arvern_debug.transport.ft232h import DEFAULT_URL, speed_to_hz
        endpoint = args.url or DEFAULT_URL
        try:
            from pyftdi.i2c import I2cController
            ctrl = I2cController()
            ctrl.configure(endpoint, frequency=speed_to_hz(args.i2c_speed),
                           clockstretching=True)
            ctrl.terminate()
            d.ok("FT232H I2C open (pyftdi)",
                 f"{endpoint} @ {speed_to_hz(args.i2c_speed)} Hz")
        except Exception as exc:  # noqa: BLE001
            d.fail("FT232H I2C open (pyftdi)", str(exc),
                   "check libusb access (macOS out-of-box, Linux udev, Windows Zadig) "
                   "and the --url; clock stretching also needs AD7 jumpered to AD0 "
                   "(SCL feedback)")
            return d.done()

    try:
        t = Target.open_i2c(endpoint, target_addr=args.i2c_addr, adapter=adapter,
                            speed=args.i2c_speed, log=lambda _m: None)
        d.ok("link up (DTM ACK)", f"addr 0x{args.i2c_addr:02x}")
    except (ArvernDebugError, OSError, ValueError) as exc:
        d.fail("link up (DTM ACK)", str(exc),
               "check SDA/SCL wiring + pull-ups + common GND, DTM_TYPE=2, and that "
               "--i2c-addr matches the DTM's I2C_ADDR (arv_dtm default 0x30)"
               + ("; on an FT232H, clock stretching needs AD7 jumpered to AD0 "
                  "(without it SCL-hold is ignored and reads return garbage)"
                  if adapter == "ft232h" else ""))
        return d.done()
    try:
        check_dm(d, t, args.sba_addr)
    finally:
        t.close()
    return d.done()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--adapter", default="auto", choices=("auto", "usb-iss", "ft232h"))
    ap.add_argument("-p", "--port", default=None,
                    help="USB-ISS serial port (default: auto-detect)")
    ap.add_argument("--url", default=None,
                    help="FT232H pyftdi URL (default: first FT232H)")
    ap.add_argument("--i2c-addr", type=lambda s: int(s, 0), default=0x30,
                    help="DTM 7-bit target address (default 0x30)")
    ap.add_argument("--i2c-speed", default="400k", choices=("100k", "400k", "1000k"))
    ap.add_argument("--sba-addr", type=lambda s: int(s, 0), default=0x20000000,
                    help="address for the SBA read check (default 0x20000000)")
    return full_check(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
