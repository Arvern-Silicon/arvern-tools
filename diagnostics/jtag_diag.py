#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""JTAG link diagnostic for the aRVern standard RISC-V JTAG DTM (DTM_TYPE=0).

Drives the TAP through an FT232H MPSSE (libusb/pyftdi) and walks the link layer by
layer, reporting PASS/FAIL and a fix hint (adapter/IDCODE -> dtmcs -> sticky-busy
recovery -> DM / SBA). Exit code 0 = healthy.

    python diagnostics/jtag_diag.py                      # auto-detect, full check
    python diagnostics/jtag_diag.py --freq 2000000
    python diagnostics/jtag_diag.py --url ftdi://ftdi:232h/1

Wiring (FT232H): D0=TCK, D1=TDI, D2=TDO, D3=TMS, (D4=TRST optional), common GND.
"""
import argparse

from _common import Diag, check_dm, resolve_adapter


def full_check(args):
    from arvern_debug.dm import DMSTATUS
    from arvern_debug.target import Target
    from arvern_debug.transport.jtag import (
        DEFAULT_URL, DTMCS_DMIRESET, IR_DMI, JtagTransport, OP_READ, RESP_BUSY,
    )

    d = Diag(f"JTAG diagnostic (TCK {args.freq:.0f} Hz)")
    adapter = resolve_adapter(d, "jtag", args.adapter)
    if adapter is None:
        return d.done()
    url = args.url or DEFAULT_URL

    # 1. Open + IDCODE (scan chain alive?) ------------------------------------
    t = JtagTransport(url=url, frequency=args.freq)
    try:
        t.connect()
    except Exception as exc:  # noqa: BLE001
        d.fail("open + IDCODE", str(exc),
               "check libusb access (macOS out-of-box, Linux udev, Windows Zadig), "
               "the --url, and TCK/TDI/TDO/TMS + GND wiring")
        return d.done()
    d.ok("IDCODE (scan chain alive)", f"0x{t.idcode:08x}")

    # 2. dtmcs decode ---------------------------------------------------------
    dtmcs = t.dtmcs
    d.ok("dtmcs", f"0x{dtmcs:08x} (version={dtmcs & 0xF} "
                  f"abits={(dtmcs >> 4) & 0x3F} idle={(dtmcs >> 12) & 0x7})")

    # 3. Force sticky-busy, then recover via dmireset (the silicon-only path) --
    try:
        t._set_ir(IR_DMI)
        t._dmi_scan(DMSTATUS, OP_READ, 0)          # launch, NO idle cycles
        status, _ = t._dmi_collect()
        t._dtmcs_strobe(DTMCS_DMIRESET)
        t._idle(8)
        status2, _ = t._dmi_collect()
        if status2 == 0:
            d.ok("sticky-busy recovery (dmireset)",
                 "busy forced" if status == RESP_BUSY else "CDC fast, not busy")
        else:
            d.fail("sticky-busy recovery (dmireset)", f"op still {status2}",
                   "DMI stayed stuck after dmireset -- investigate the DTM/CDC")
    except Exception as exc:  # noqa: BLE001
        d.warn("sticky-busy recovery (dmireset)", f"skipped: {exc}")
    finally:
        t.close()

    # 4. End-to-end through the real Target -----------------------------------
    try:
        tg = Target.open_jtag(url=url, frequency=args.freq, log=lambda _m: None)
        d.ok("link up (Target.open_jtag)")
    except Exception as exc:  # noqa: BLE001
        d.fail("link up (Target.open_jtag)", str(exc))
        return d.done()
    try:
        check_dm(d, tg, args.sba_addr)
    finally:
        tg.close()
    return d.done()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--adapter", default="auto", choices=("auto", "ft232h"))
    ap.add_argument("--url", default=None, help="FT232H pyftdi URL (default: first FT232H)")
    ap.add_argument("--freq", type=float, default=1_000_000, help="TCK frequency, Hz")
    ap.add_argument("--sba-addr", type=lambda s: int(s, 0), default=0x20000000,
                    help="address for the SBA read check (default 0x20000000)")
    return full_check(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
