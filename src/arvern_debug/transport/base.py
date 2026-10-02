# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.transport.base
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Transport abstraction for "DMI over serial".

A :class:`Transport` moves opaque byte frames between the host and the aRVern
DTM. It is deliberately thin and knows *nothing* about the DMI wire format --
that lives one layer up in :mod:`arvern_debug.dmi`. This mirrors the RTL, where
``arv_dtm_cmd`` and ``arv_dtm_dmi_master`` are shared and only the PHY
(``arv_dtm_uart`` / ``arv_dtm_i2c`` / ``arv_dtm_jtag``) differs per transport --
so adding I2C later is a new Transport subclass and nothing else changes.

The contract is two methods:

* :meth:`connect` -- open a session (for UART this is the ``0x80`` auto-baud
  handshake; for I2C an address probe). Idempotent-ish: safe to call to
  (re)establish the link.
* :meth:`transact` -- send one request frame and read a fixed-length response
  frame back, as a single logical exchange. The DTM holds its response until the
  DMI access completes, so the response is never "busy"; a slow reply just
  arrives late, which is why every read carries a wall-clock timeout.
"""

from __future__ import annotations

import abc


class Transport(abc.ABC):
    """Byte-frame transport to an aRVern DTM."""

    #: Human-readable name of the physical layer (e.g. "uart", "i2c", "mock").
    kind: str = "abstract"

    @abc.abstractmethod
    def connect(self) -> None:
        """Open/(re)establish the debug session.

        Raises:
            SyncError: the link could not be brought up (e.g. no auto-baud echo).
        """

    @abc.abstractmethod
    def transact(self, request: bytes, response_len: int) -> bytes:
        """Send ``request`` and return exactly ``response_len`` bytes.

        Args:
            request: the fully-framed request bytes to transmit.
            response_len: number of response bytes to read back.

        Returns:
            The ``response_len`` response bytes.

        Raises:
            TransportError: on timeout / short read / closed link.
        """

    def transact_many(self, requests, response_len: int):
        """Send several request frames and return their response frames in order.

        The default is an un-pipelined loop (one full round-trip per request) --
        correct for any transport. A transport with per-round-trip latency (e.g.
        a USB-serial link with a latency timer) overrides this to stream all the
        requests out first and then read the responses back in bulk, so the
        latency is paid once for the batch instead of once per request. Callers
        MUST bound ``len(requests)`` to the DTM's advertised pipeline window so
        the device-side RX FIFO cannot overrun.
        """
        return [self.transact(r, response_len) for r in requests]

    def recover_link(self) -> None:
        """Resynchronise the link and clear any sticky DMI error.

        Called after a transaction reports failed status. A sticky error latches
        in the DTM and makes EVERY later op fail too, so without this one desync
        kills the whole session -- the load fails, then core-info, then anything
        else. Default is a no-op for transports with no sticky state.

        This only cleans up; it must NOT retry. SBA block transfers chain on
        ``sbautoincrement``, so re-running a partially-completed batch would
        double-advance the address and write to the wrong place.
        """

    def close(self) -> None:
        """Release the underlying resource. Default is a no-op."""

    # -- context-manager sugar -------------------------------------------------
    def __enter__(self) -> "Transport":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
