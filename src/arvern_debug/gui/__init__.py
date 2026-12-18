# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.gui
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""PySide6 desktop front-end for the aRVern debug stack.

A thin GUI over :class:`arvern_debug.target.Target`: run control, register and
memory views, and firmware loading. The debug link is driven entirely from a
worker thread (see :class:`~arvern_debug.gui.controller.DebugController`) so the
window stays responsive during blocking serial I/O.

Launch with the ``arvern-minidebug`` console script, or ``python -m arvern_debug.gui``.
"""

from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    """Entry point for the ``arvern-minidebug`` console script.

    Optional args let a Makefile / launcher pre-fill the window: an ``elf``
    (or binary) opens the window on the Load tab with the file already filled
    in, and ``-p``/``-b`` pre-select the port and baud.
    """
    parser = argparse.ArgumentParser(
        prog="arvern-minidebug", description="aRVern mini-debug GUI")
    parser.add_argument("image", nargs="?",
                        help="ELF/binary to pre-fill in the Load tab")
    parser.add_argument("-v", "--verbose", action="count", default=0,
                        help="-v info, -vv debug (per-DMI-op trace, as arvern-cli)")
    parser.add_argument("--transport", default=None, metavar="LINK",
                        choices=("uart", "uart-usbiss", "i2c", "jtag"),
                        help="pre-select the link (must match the build's DTM_TYPE: "
                             "jtag=0, uart=1, i2c=2)")
    parser.add_argument("--adapter", default=None,
                        choices=("auto", "generic", "usb-iss", "ft232h"),
                        help="host bridge, folded into the pre-selected link: "
                             "uart + usb-iss -> 'UART (USB-ISS)', i2c + ft232h -> "
                             "'I2C (FT232H)', i2c + usb-iss -> 'I2C (USB-ISS)'")
    parser.add_argument("-p", "--port", default=None,
                        help="pre-select this serial port")
    parser.add_argument("-b", "--baud", type=int, default=None,
                        help="pre-select this baud")
    parser.add_argument("--i2c-addr", type=lambda s: int(s, 0), default=None,
                        dest="i2c_addr", metavar="ADDR",
                        help="pre-select the I2C target address (for --transport i2c)")
    parser.add_argument("--i2c-speed", default=None, dest="i2c_speed",
                        choices=("100k", "400k", "1000k"),
                        help="pre-select the I2C bus speed (for --transport i2c)")
    parser.add_argument("--jtag-freq", type=lambda s: int(float(s)), default=None,
                        dest="jtag_freq", metavar="HZ",
                        help="pre-select the JTAG TCK frequency in Hz "
                             "(for --transport jtag; e.g. 15e6)")
    parser.add_argument("--break-baud", type=int, default=300, dest="break_baud",
                        metavar="BAUD",
                        help="baud of the auto-baud break on a UART link (the break "
                             "lasts 9/BAUD s; default 300, about 30 ms)")
    args = parser.parse_args(argv)

    import logging
    level = (logging.WARNING, logging.INFO, logging.DEBUG)[min(args.verbose, 2)]
    logging.basicConfig(level=level, format="%(name)s: %(message)s")

    # Imported lazily so a headless install without PySide6 still imports the
    # rest of the package; the GUI is the optional ``[gui]`` extra.
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        sys.stderr.write(
            "arvern-minidebug needs PySide6 -- install the GUI extra:\n"
            "    pip install '.[gui]' in the arvern-tools checkout\n"
        )
        return 1

    from .mainwindow import MainWindow

    app = QApplication(sys.argv[:1])  # our args are parsed above; keep Qt out of them
    app.setApplicationName("arvern-minidebug")
    # Fold the adapter into the picker key: each (transport, adapter) pair is
    # its own item.
    from .links import link_key
    transport = link_key(args.transport, args.adapter)
    win = MainWindow(image=args.image, port=args.port, baud=args.baud,
                     transport=transport, i2c_addr=args.i2c_addr,
                     i2c_speed=args.i2c_speed, jtag_freq=args.jtag_freq,
                     break_baud=args.break_baud)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
