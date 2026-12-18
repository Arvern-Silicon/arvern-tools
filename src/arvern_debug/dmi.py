# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.dmi
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""DMI-over-serial codec.

One DMI transaction is a fixed-length byte frame, identical for every serial
transport (UART and I2C share it):

    Request  (host -> DTM):  [0x55][addr][d31:24][d23:16][d15:8][d7:0][op]
    Response (DTM -> host):  [status][d31:24][d23:16][d15:8][d7:0]

* ``0x55`` is the per-request SYNC delimiter (the interpreter re-syncs after a
  lost byte).
* ``addr`` is the 7-bit DMI register index, zero-padded to a byte.
* Data is 32-bit, **big-endian / MSB-first**.
* ``op``: 0=nop, 1=read, 2=write, 3=dmihardreset (low 2 bits).
* ``status``: 0=success, 2=failed, 3=busy. Over serial the DTM **holds** its
  response until the DMI access completes, so ``busy`` is never seen -- the host
  only observes 0 or 2. A failed DMI op still returns status=2.

This maps 1:1 to ``uart_tasks.v::dmi_uart`` / ``debug_dtm_uart_tasks.v`` in the
RTL bench -- that BFM is the executable ground truth for this codec.
"""

from __future__ import annotations

from .errors import DmiError

# -- wire constants -----------------------------------------------------------
SYNC = 0x55
REQUEST_LEN = 7
RESPONSE_LEN = 5

OP_NOP = 0
OP_READ = 1
OP_WRITE = 2
OP_HARDRESET = 3

STATUS_SUCCESS = 0
STATUS_FAILED = 2
STATUS_BUSY = 3  # never observed over serial (response is held)

ADDR_MASK = 0x7F  # DMI address width is fixed at 7 in the DTM


def encode_request(addr: int, op: int, data: int = 0) -> bytes:
    """Build the 7-byte DMI request frame."""
    a = addr & ADDR_MASK
    d = data & 0xFFFFFFFF
    return bytes(
        [
            SYNC,
            a,
            (d >> 24) & 0xFF,
            (d >> 16) & 0xFF,
            (d >> 8) & 0xFF,
            d & 0xFF,
            op & 0x03,
        ]
    )


def decode_response(resp: bytes):
    """Parse a 5-byte response into ``(status, data)``."""
    if len(resp) != RESPONSE_LEN:
        raise DmiError(f"response frame must be {RESPONSE_LEN} bytes, got {len(resp)}")
    status = resp[0] & 0x03
    data = (resp[1] << 24) | (resp[2] << 16) | (resp[3] << 8) | resp[4]
    return status, data


class Dmi:
    """DMI register access over a :class:`~arvern_debug.transport.base.Transport`."""

    def __init__(self, transport):
        self.transport = transport

    # -- session convenience ---------------------------------------------------
    def connect(self) -> None:
        """Bring the underlying transport link up (auto-baud for UART)."""
        self.transport.connect()

    def close(self) -> None:
        self.transport.close()

    # -- raw transaction -------------------------------------------------------
    def xfer(self, addr: int, op: int, data: int = 0):
        """Run one DMI transaction; return ``(status, rdata)`` unchecked."""
        req = encode_request(addr, op, data)
        resp = self.transport.transact(req, RESPONSE_LEN)
        status, rdata = decode_response(resp)
        return status, rdata

    def xfer_many(self, specs):
        """Run a *pipelined batch* of DMI transactions in one shot.

        ``specs`` is a sequence of ``(addr, op, data)`` tuples (``data`` optional,
        default 0). All request frames are handed to the transport together via
        :meth:`~arvern_debug.transport.base.Transport.transact_many`, which streams
        them back-to-back to defeat per-round-trip link latency. Returns a list of
        ``(status, rdata)`` in the same order.

        Raises :class:`DmiError` if *any* transaction reports failed status --
        preserving the safety contract of the per-op :meth:`read`/:meth:`write`
        (a status=2 here is a real DMI/link failure; SBA bus errors surface
        separately in SBCS.sberror, not in the DMI status).

        The caller must keep ``len(specs)`` within the DTM's advertised pipeline
        window so the device RX FIFO cannot overrun.
        """
        specs = [tuple(s) for s in specs]
        reqs = [encode_request(s[0], s[1], s[2] if len(s) > 2 else 0) for s in specs]
        resps = self.transport.transact_many(reqs, RESPONSE_LEN)
        out = []
        for (spec, resp) in zip(specs, resps):
            status, rdata = decode_response(resp)
            if status == STATUS_FAILED:
                # Resync BEFORE raising. The sticky error would otherwise fail
                # every subsequent op -- that is why a failed load is followed by
                # a failed core-info read rather than a usable session. Cleanup
                # only: a batch retry is unsafe (sbautoincrement is stateful), so
                # the caller re-runs the whole transfer if it wants one.
                self.transport.recover_link()
                raise DmiError(
                    f"DMI batch op on 0x{spec[0]:02x} (op={spec[1]}) failed "
                    "(status=2); link resynced -- retry the operation",
                    addr=spec[0], op=spec[1], status=status,
                )
            out.append((status, rdata))
        return out

    # -- checked register access ----------------------------------------------
    def _recover(self) -> None:
        recover = getattr(self.transport, "recover_link", None)
        if recover is not None:
            recover()

    def read(self, addr: int) -> int:
        """Read DMI register ``addr``; raise :class:`DmiError` on failure.

        Like :meth:`xfer_many`, a failed status first calls the transport's
        ``recover_link()`` (cleanup only -- the op is NOT retried) so one failure
        does not poison every later op through a sticky DMI error."""
        status, rdata = self.xfer(addr, OP_READ)
        if status == STATUS_FAILED:
            self._recover()                 # clear the sticky error; never retry
            raise DmiError(
                f"DMI read of 0x{addr:02x} failed (status=2)",
                addr=addr, op=OP_READ, status=status,
            )
        return rdata

    def write(self, addr: int, data: int) -> None:
        """Write ``data`` to DMI register ``addr``; raise on failure."""
        status, _ = self.xfer(addr, OP_WRITE, data)
        if status == STATUS_FAILED:
            self._recover()                 # clear the sticky error; never retry
            raise DmiError(
                f"DMI write of 0x{data:08x} to 0x{addr:02x} failed (status=2)",
                addr=addr, op=OP_WRITE, status=status,
            )

    def hardreset(self) -> None:
        """Issue ``dmihardreset`` (op=3) -- resets the DTM's DMI link state."""
        self.xfer(0, OP_HARDRESET)

    def __repr__(self) -> str:
        return f"Dmi(transport={self.transport!r})"
