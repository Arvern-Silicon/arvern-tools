# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.mock
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Pure-Python fake DTM for headless testing (no serial port, no hardware)."""

from .dm_model import MockDm
from .transport import LoopbackTransport

__all__ = ["MockDm", "LoopbackTransport"]

# MockDtmServer is POSIX-only (os.openpty); import lazily so the package stays
# importable on Windows.
try:
    from .pty_server import MockDtmServer  # noqa: F401

    __all__.append("MockDtmServer")
except ImportError:  # pragma: no cover
    pass
