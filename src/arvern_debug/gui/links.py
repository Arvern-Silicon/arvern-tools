# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.gui.links
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""The GUIs' link picker: one item per (transport, host adapter) pair.

Qt-free, so the mapping is shared by ``arvern-minidebug`` and the gdbserver
panel and unit-testable without PySide6. A picker key is what the combo box
stores (and what QSettings persists); :func:`split_link_key` turns it into the
``(transport, adapter)`` pair the :class:`~arvern_debug.target.Target` openers
take, and :func:`link_key` folds the command-line ``--transport``/``--adapter``
flags back into a key for pre-selection.
"""

from __future__ import annotations

#: (label, key, transport, adapter) in picker order. ``"auto"`` on the plain
#: UART item means a direct serial port (FTDI fast mode where available).
LINKS = (
    ("UART",           "uart",        "uart", "auto"),
    ("UART (USB-ISS)", "uart-usbiss", "uart", "usb-iss"),
    ("I2C (USB-ISS)",  "i2c",         "i2c",  "usb-iss"),
    ("I2C (FT232H)",   "i2c-ft232h",  "i2c",  "ft232h"),
    ("JTAG (FT232H)",  "jtag",        "jtag", "ft232h"),
)

_BY_KEY = {key: (transport, adapter) for _label, key, transport, adapter in LINKS}

#: Keys whose adapter is an FT232H driven over libusb: no serial port is used.
LIBUSB_KEYS = tuple(key for _l, key, _t, adapter in LINKS if adapter == "ft232h")


def split_link_key(key):
    """Return ``(transport, adapter)`` for a picker key (unknown -> plain UART)."""
    return _BY_KEY.get(key or "uart", _BY_KEY["uart"])


def link_key(transport, adapter=None):
    """Fold ``--transport`` / ``--adapter`` into a picker key.

    Returns ``None`` when ``transport`` is not given. An adapter that does not
    name a specific item for that transport (``auto``, ``generic``, or none)
    selects the transport's default item.
    """
    if not transport:
        return None
    if transport in _BY_KEY and transport not in ("uart", "i2c", "jtag"):
        return transport                     # already a picker key
    for _label, key, kt, ka in LINKS:
        if kt == transport and ka == adapter:
            return key
    return transport                         # the transport's default item


def link_port(key, selected):
    """The port to hand the connect path for picker ``key``.

    The FT232H links (JTAG, I2C over an FT232H) are libusb devices found by USB
    id, so the port box only matters if it holds a pyftdi ``ftdi://`` URL; any
    other entry -- a serial device, or the ``mock`` item that the box falls back
    to when no serial port exists -- is dropped, so the link opens the first
    FT232H instead of silently connecting somewhere else.
    """
    if key in LIBUSB_KEYS:
        return selected if str(selected or "").startswith("ftdi://") else ""
    return selected


def combo_port(combo):
    """The port an editable port combo box stands for.

    Text the user typed (or a launch pre-fill that matched no listed device)
    leaves the current item selected, so the item's data would win. The typed
    text is used whenever it differs from the current item's label; otherwise
    the item's data (the device path, or ``mock``).
    """
    text = combo.currentText().strip()
    i = combo.currentIndex()
    if i >= 0 and text == combo.itemText(i).strip():
        data = combo.itemData(i)
        return data if data is not None else text
    return text
