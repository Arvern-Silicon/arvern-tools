# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.ports
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Serial-port enumeration and adapter/port auto-detection for the DTM links.

pyserial does the heavy lifting (``serial.tools.list_ports``); this wraps it in
the policy the CLIs want: prefer real USB serial adapters (which have a VID),
auto-select when exactly one is present, and otherwise fail with an actionable
listing so the user can pick with ``-p/--port``.
"""

from __future__ import annotations

from .errors import ArvernDebugError

FTDI_VID = 0x0403  # Future Technology Devices Intl -- the chips with a settable
                   # latency timer we can drop to ~1ms via libusb (pyftdi).
FT232H_PID = 0x6014     # FTDI FT232H -- the MPSSE chip that drives I2C / JTAG
USB_ISS_VID = 0x04D8    # Microchip (the USB-ISS is a Microchip-CDC device)
USB_ISS_PID = 0xFFEE    # Devantech USB-ISS (product string "USB-ISS.")
#: Multi-interface FTDI parts (FT2232C/D/H, FT4232H, FT4232HA): each channel is a
#: separate serial port, so the pyftdi URL must name the right interface.
FTDI_MULTI_IF_PIDS = (0x6010, 0x6011, 0x6048)


def _is_usb_iss(p) -> bool:
    """True if a pyserial port looks like a Devantech USB-ISS (VID/PID, or the
    product string as a fallback)."""
    if getattr(p, "vid", None) == USB_ISS_VID and getattr(p, "pid", None) == USB_ISS_PID:
        return True
    text = (getattr(p, "product", None) or getattr(p, "description", None) or "")
    return text.upper().startswith("USB-ISS")


def _ft232h_present() -> bool:
    """True if an FTDI FT232H is attached -- checked both as a serial port and via
    pyftdi's libusb enumeration, so a Zadig/udev-claimed FT232H (which has no COM
    port) is still found."""
    from serial.tools import list_ports
    for p in list_ports.comports():
        if getattr(p, "vid", None) == FTDI_VID and getattr(p, "pid", None) == FT232H_PID:
            return True
    try:  # libusb view -- catches an MPSSE-claimed FT232H with no VCP
        from pyftdi.ftdi import Ftdi
        for desc, _ in Ftdi.list_devices():
            if getattr(desc, "vid", None) == FTDI_VID and getattr(desc, "pid", None) == FT232H_PID:
                return True
    except Exception:  # noqa: BLE001 -- pyftdi absent / no libusb access -> just skip
        pass
    return False


def detect_adapter(transport: str) -> str:
    """Identify the host bridge for ``transport`` from what's actually plugged in.

    Non-intrusive: keys off USB VID/PID (USB-ISS ``04d8:ffee``, FTDI ``0403``,
    FT232H ``0403:6014``) -- it never touches the wire. Returns one of
    ``"generic"`` (any plain USB-serial) / ``"usb-iss"`` / ``"ft232h"``, or raises
    :class:`~arvern_debug.errors.ArvernDebugError` when nothing suitable is
    connected or the choice is ambiguous (asking the user to pass ``--adapter``).
    Note it identifies the *adapter*, not the transport -- the chip's synthesized
    ``DTM_TYPE`` is invisible from the host, so ``--transport`` must still match.
    """
    from serial.tools import list_ports
    ports = [p for p in list_ports.comports() if getattr(p, "vid", None) is not None]
    usb_iss = any(_is_usb_iss(p) for p in ports)
    ft232h = _ft232h_present()

    if transport == "jtag":
        if ft232h:
            return "ft232h"
        raise ArvernDebugError(
            "no FT232H found to drive JTAG (need an FTDI FT232H for MPSSE JTAG, or "
            "use OpenOCD/J-Link externally). Force it with --adapter ft232h.")

    if transport == "i2c":
        if ft232h and usb_iss:
            raise ArvernDebugError(
                "ambiguous I2C adapter: both an FT232H and a USB-ISS are connected "
                "-- choose one with --adapter ft232h or --adapter usb-iss")
        if ft232h:
            return "ft232h"
        if usb_iss:
            return "usb-iss"
        raise ArvernDebugError(
            "no I2C adapter found (need a USB-ISS or an FT232H). "
            "Force it with --adapter.")

    if transport == "uart":
        direct = [p for p in ports if not _is_usb_iss(p)]   # any non-USB-ISS serial
        if usb_iss and direct:
            raise ArvernDebugError(
                "ambiguous UART adapter: a USB-ISS and a direct serial adapter are "
                "both connected -- choose one with --adapter usb-iss or --adapter generic")
        if usb_iss:
            return "usb-iss"
        return "generic"   # any plain USB-serial (FTDI fast where applicable; also
                           # CP210x/CH340). If nothing's plugged in, port auto-detect
                           # reports it clearly downstream.

    raise ArvernDebugError(f"cannot auto-detect an adapter for transport {transport!r}")


def _ftdi_channel(p):
    """``(interface, usb_serial)`` for the serial port ``p`` on a multi-interface
    FTDI chip, or ``None`` if the channel can't be told reliably.

    ``interface`` is pyftdi's 1-based number; ``usb_serial`` the serial number
    pyftdi matches on. Sources, most reliable first:

    * pyserial ``location`` with a USB interface suffix (Linux ``1-1.2:1.N``,
      N 0-based);
    * the macOS device name, which the driver forms as the USB serial plus the
      channel letter (``/dev/cu.usbserial-FT1234A`` / ``...B``).

    Windows (FTDIBUS) reports no location, and a trailing A-D on the serial
    number can't be told apart from a serial that simply ends in that letter, so
    no channel is guessed there: a wrong guess would open the wrong channel
    without falling back.
    """
    import re
    serial = getattr(p, "serial_number", None) or None
    loc = getattr(p, "location", None) or ""
    m = re.search(r":\w*\.(\d+)$", loc)
    if m:
        return int(m.group(1)) + 1, serial
    dev = str(getattr(p, "device", "") or "")
    if serial:
        m = re.search(re.escape(serial) + r"([A-D])$", dev)
        if m:
            return "ABCD".index(m.group(1)) + 1, serial
    return None


def ftdi_url_for_device(device: str):
    """Return a pyftdi ``ftdi://`` URL for ``device`` if it is an FTDI USB serial
    port, else ``None``. Used to decide whether the fast (libusb, low-latency)
    transport applies to the selected port.

    Single-interface chips (FT232R/FT232H/FT230X...) are always interface 1. On
    a multi-interface chip (FT2232/FT4232) the interface is derived from the port
    (:func:`_ftdi_channel`); if it can't be determined, ``None`` is returned so
    the standard driver is used rather than opening the wrong channel."""
    from serial.tools import list_ports

    for p in list_ports.comports():
        if p.device == device and getattr(p, "vid", None) == FTDI_VID:
            pid = getattr(p, "pid", None) or 0
            serial = getattr(p, "serial_number", None)
            iface = 1
            if pid in FTDI_MULTI_IF_PIDS:
                chan = _ftdi_channel(p)
                if chan is None:
                    return None
                iface, serial = chan
            if serial:
                return f"ftdi://0x{FTDI_VID:04x}:0x{pid:04x}:{serial}/{iface}"
            return f"ftdi://0x{FTDI_VID:04x}:0x{pid:04x}/{iface}"
    return None


def adapter_for_port(transport: str, port):
    """Infer the host adapter from an explicitly given ``port``, or ``None``.

    An explicit port already identifies its adapter, so auto-detection must not
    scan the bus (where a second, unrelated adapter would make it "ambiguous"):
    a pyftdi ``ftdi://`` URL is an FT232H (MPSSE); a serial device is matched by
    its USB VID/PID -- a USB-ISS is ``usb-iss``, an FT232H port is ``ft232h`` for
    I2C, any other serial port is ``generic`` for UART / ``usb-iss`` for I2C (the
    only serial-port I2C bridge). JTAG has a single adapter. Returns ``None`` when
    no port is given, so the caller falls back to :func:`detect_adapter`.
    """
    if port in (None, "", "auto"):
        return None
    if transport == "jtag":
        return "ft232h"
    if str(port).startswith("ftdi://"):
        return "ft232h" if transport == "i2c" else None
    info = None
    try:
        from serial.tools import list_ports
        info = next((p for p in list_ports.comports() if p.device == port), None)
    except Exception:  # noqa: BLE001 -- enumeration unavailable: use the defaults
        pass
    if transport == "uart":
        return "usb-iss" if (info is not None and _is_usb_iss(info)) else "generic"
    if transport == "i2c":
        if info is not None and getattr(info, "vid", None) == FTDI_VID \
                and getattr(info, "pid", None) == FT232H_PID:
            return "ft232h"
        return "usb-iss"
    return None


def list_serial_ports(usb_only: bool = True):
    """Return detected serial ports (pyserial ``ListPortInfo``), device-sorted.

    With ``usb_only`` (default) only ports carrying a USB VID are returned,
    which drops host built-ins like macOS ``Bluetooth-Incoming-Port`` /
    ``debug-console`` that are never a DTM link.
    """
    from serial.tools import list_ports

    ports = list(list_ports.comports())
    if usb_only:
        ports = [p for p in ports if getattr(p, "vid", None) is not None]
    return sorted(ports, key=lambda p: p.device)


def describe_port(p) -> str:
    """One-line human description of a pyserial ``ListPortInfo``."""
    parts = [p.device]
    desc = getattr(p, "description", None)
    if desc and desc != "n/a":
        parts.append(desc)
    vid, pid = getattr(p, "vid", None), getattr(p, "pid", None)
    if vid is not None and pid is not None:
        parts.append(f"[{vid:04x}:{pid:04x}]")
    return "  ".join(parts)


def autodetect_port(adapter=None) -> str:
    """Return the sole USB serial port, or raise with a listing.

    - exactly one USB serial port -> its device path
    - none                        -> error (plus any non-USB ports, for context)
    - more than one               -> error listing the candidates

    ``adapter="usb-iss"`` only considers USB-ISS ports, and ``"generic"`` only
    the others, so the adapter the user asked for is found even when another
    USB serial device is plugged in.
    """
    cands = list_serial_ports(usb_only=True)
    if adapter == "usb-iss":
        cands = [p for p in cands if _is_usb_iss(p)]
    elif adapter == "generic":
        cands = [p for p in cands if not _is_usb_iss(p)]
    if len(cands) == 1:
        return cands[0].device

    if not cands:
        others = list_serial_ports(usb_only=False)
        msg = "no USB serial ports detected; connect the board or pass -p/--port"
        if others:
            listing = "\n  ".join(describe_port(p) for p in others)
            msg += "\ndetected (non-USB) ports:\n  " + listing
        raise ArvernDebugError(msg)

    listing = "\n  ".join(describe_port(p) for p in cands)
    raise ArvernDebugError(
        "multiple serial ports detected; select one with -p/--port:\n  " + listing
    )


def resolve_link(transport: str, port=None, adapter="auto"):
    """Resolve the ``-p/--port`` and ``--adapter`` flags of a front-end.

    Returns ``(port, adapter, autodetected)``. The policy every command-line
    front-end shares:

    - an explicit port (anything but ``None``/``"auto"``) is used as given;
    - JTAG and I2C over an FT232H are libusb MPSSE links, addressed by a pyftdi
      ``ftdi://`` URL rather than a serial port: the port stays ``None`` and the
      transport opens the first FT232H;
    - I2C with ``adapter="auto"`` detects the adapter first (so an FT232H needs
      no serial port), and returns the detected name so it is not re-detected;
    - UART and I2C over a USB-ISS use the sole USB serial port
      (:func:`autodetect_port`);
    - any other transport name returns ``None`` and is left to
      :meth:`~arvern_debug.target.Target.open_link` to report.

    Raises :class:`~arvern_debug.errors.ArvernDebugError` when no port (or no
    adapter) can be chosen.
    """
    adapter = adapter or "auto"
    if port not in (None, "auto"):
        return port, adapter, False
    if transport == "i2c" and adapter == "auto":
        adapter = detect_adapter("i2c")
    if transport == "jtag" or (transport == "i2c" and adapter == "ft232h"):
        return None, adapter, False
    if transport not in ("uart", "i2c"):
        return None, adapter, False
    return autodetect_port(adapter if adapter != "auto" else None), adapter, True
