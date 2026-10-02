# SPDX-License-Identifier: BSD-3-Clause
"""Shared helpers for the per-interface link diagnostics (uart/i2c/jtag).

The diagnostics are layered: an *adapter-level* check (does the USB bridge itself
respond?), a *link-level* check (does the DTM answer over the wire?), and a
*DM-level* check (dmstatus / a System Bus read). Each layer isolates a class of
failure, so a FAIL tells you roughly where the problem is.
"""

import os
import sys

# Allow `python diagnostics/x_diag.py` from a source checkout even without an
# install (the venv install already has arvern_debug on the path; this is a
# harmless fallback that adds ../src).
_SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)


class Diag:
    """A tiny step runner: prints ``[n] label ........ PASS/FAIL  detail`` and an
    optional ``-> hint`` on failure, and tracks an overall pass/fail for the exit
    code (0 = healthy, 1 = something failed)."""

    def __init__(self, title):
        print(f"# {title}\n")
        self._n = 0
        self.failed = False

    def _line(self, verdict, label, detail):
        self._n += 1
        print(f"[{self._n}] {label:<40} {verdict}" + (f"  {detail}" if detail else ""))

    def ok(self, label, detail=""):
        self._line("PASS", label, detail)

    def warn(self, label, detail=""):
        self._line("warn", label, detail)

    def fail(self, label, detail="", hint=""):
        self.failed = True
        self._line("FAIL", label, detail)
        if hint:
            print(f"       -> {hint}")

    def note(self, msg):
        print(f"       {msg}")

    def done(self):
        print()
        print("=> link healthy" if not self.failed
              else "=> problems found -- see the FAIL line(s) above")
        return 1 if self.failed else 0


def resolve_adapter(diag, transport, adapter):
    """Return the adapter to use -- an explicit one, or auto-detected from the
    connected USB devices. Records the step; returns None (and marks a FAIL) if
    detection finds nothing suitable or is ambiguous."""
    from arvern_debug.ports import detect_adapter
    from arvern_debug.errors import ArvernDebugError
    if adapter and adapter != "auto":
        diag.ok("adapter (forced)", adapter)
        return adapter
    try:
        found = detect_adapter(transport)
        diag.ok("adapter (auto-detected)", found)
        return found
    except ArvernDebugError as exc:
        diag.fail("adapter auto-detect", str(exc),
                  "connect the adapter, or force it with --adapter")
        return None


def usb_iss_present(diag, port):
    """Adapter-level check: does the USB-ISS itself answer ISS_VERSION? Isolates
    'adapter present' from 'DTM responds'. Returns True/False and records a step."""
    import serial
    from arvern_debug.transport import usb_iss
    try:
        ser = serial.Serial(port, 115200, timeout=1.0)
    except Exception as exc:  # noqa: BLE001
        diag.fail("open USB-ISS port", str(exc), "check the port (-p)")
        return False
    try:
        ser.write(bytes([usb_iss.ISS_CMD, usb_iss.ISS_VERSION]))
        ser.flush()
        ver = ser.read(3)
    finally:
        ser.close()
    if len(ver) == 3 and ver[0] == usb_iss.ISS_MODULE_ID:
        diag.ok("USB-ISS present (ISS_VERSION)", f"fw=0x{ver[1]:02x}")
        return True
    diag.fail("USB-ISS present (ISS_VERSION)", ver.hex() or "<nothing>",
              "not a USB-ISS on this port, or wrong -p")
    return False


def check_dm(diag, target, sba_addr):
    """DM-level checks shared by all transports: read dmstatus (proves the DMI
    round-trips) and one System Bus read at ``sba_addr`` (proves SBA works).

    aRVern is frozen-hart: the SBA master is muxed onto the hart's data port, so
    a bus access is serviced only while the hart is halted (a trigger while the
    hart runs reports sberror=7). Halt before the SBA read, then restore the
    hart's prior run state.
    """
    status = target.dm.dmstatus()
    diag.ok("dmstatus", f"0x{status:08x} (DM version={status & 0xF})")
    was_halted = target.dm.is_halted()
    try:
        if not was_halted:
            target.dm.halt()
        word = target.dm.sba_read32(sba_addr)
        diag.ok(f"SBA read @ 0x{sba_addr:08x}", f"0x{word:08x}")
    except Exception as exc:  # noqa: BLE001
        diag.fail(f"SBA read @ 0x{sba_addr:08x}", str(exc),
                  "check the address is mapped; try --sba-addr <mapped addr>")
    finally:
        if not was_halted:
            try:
                target.dm.resume()
            except Exception:  # noqa: BLE001
                pass
