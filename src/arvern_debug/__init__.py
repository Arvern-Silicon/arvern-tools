# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""aRVern debug host stack.

Layered, GUI-free, mirroring the RTL DTM decomposition (PHY -> cmd -> DMI master):

    transport   raw byte frames over a physical link   (UART; I2C later)
    dmi         [0x55][addr][data][op] / [status][data] codec
    dm          Debug-Module ops: halt/resume/step, SBA memory, abstract GPR/CSR
    target      high-level byte/register/image API for applications

Quick start::

    from arvern_debug import Target
    t = Target.open_uart("/dev/cu.usbserial-XXXX", baud=115200)
    t.halt()
    print(hex(t.read_word(0x20000000)))
    t.resume()
"""

from .dm import DebugModule
from .dmi import Dmi
from .errors import (
    AbstractError,
    ArvernDebugError,
    DmError,
    DmiError,
    SbaError,
    SyncError,
    TransportError,
)
from .target import Target
from .transport import Transport, UartTransport

__version__ = "1.1.0"

__all__ = [
    "Target",
    "DebugModule",
    "Dmi",
    "Transport",
    "UartTransport",
    "ArvernDebugError",
    "TransportError",
    "SyncError",
    "DmiError",
    "DmError",
    "SbaError",
    "AbstractError",
    "__version__",
]
