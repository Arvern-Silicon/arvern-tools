# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.errors
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Exception hierarchy for the aRVern debug host stack.

The layers raise progressively more specific errors so a front-end can catch at
the granularity it cares about:

    ArvernDebugError
      +- TransportError        raw link problem (timeout, port, framing)
      |    +- SyncError        auto-baud handshake failed / no echo
      +- DmiError              a DMI op returned status=failed (2)
      +- DmError               a Debug-Module operation failed (halt/SBA/abstract)
      |    +- SbaError         System Bus Access error (sbcs.sberror != 0)
      |    +- AbstractError    abstract command error (abstractcs.cmderr != 0)
      +- ImageError            a firmware image could not be parsed (ELF/binary)
"""


class ArvernDebugError(Exception):
    """Base class for every error raised by this package."""


class TransportError(ArvernDebugError):
    """Raw transport failure: timeout, closed port, short read, bad framing."""


class SyncError(TransportError):
    """The auto-baud sync handshake did not complete (no/garbled 0x80 echo)."""


class DmiError(ArvernDebugError):
    """A DMI transaction returned status=failed (2).

    Attributes:
        addr:   the 7-bit DMI register address involved.
        op:     the DMI op (1=read, 2=write, 3=hardreset).
        status: the raw status code returned by the DTM.
    """

    def __init__(self, message, addr=None, op=None, status=None):
        super().__init__(message)
        self.addr = addr
        self.op = op
        self.status = status


class DmError(ArvernDebugError):
    """A higher-level Debug-Module operation failed (e.g. hart did not halt)."""


class SbaError(DmError):
    """A System Bus Access failed; ``sberror`` holds sbcs.sberror[14:12]."""

    def __init__(self, message, sberror=None):
        super().__init__(message)
        self.sberror = sberror


class AbstractError(DmError):
    """An abstract command failed; ``cmderr`` holds abstractcs.cmderr[10:8]."""

    def __init__(self, message, cmderr=None):
        super().__init__(message)
        self.cmderr = cmderr


class ImageError(ArvernDebugError):
    """A firmware image could not be parsed (bad ELF, wrong arch, missing dep)."""
