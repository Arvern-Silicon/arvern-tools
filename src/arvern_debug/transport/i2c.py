# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.transport.i2c
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""I2C transport for the aRVern ``arv_dtm_i2c`` DTM.

The DMI wire frame is identical to UART (``arv_dtm_cmd`` is shared) -- what
changes is only how the bytes move. One DMI transaction is **one combined I2C
write-then-read** to the DTM's 7-bit target address (see ``arv_dtm_i2c.v`` /
``bench/verilog/i2c_tasks.v``):

    START, addr<<1|0 (write) :  0x55  dmi_addr  d31:24 d23:16 d15:8 d7:0  op   (7B request)
    repeated-START, addr<<1|1 (read):  status  d31:24 d23:16 d15:8 d7:0        (5B response)

Two properties the host adapter MUST honour:

* **Repeated-START** between the write and the read (not STOP-then-START) --
  matches the bench's proven sequence.
* **Clock stretching** -- ``ST_READ_LOAD`` holds SCL low until the DMI op
  completes, which is how "busy" is hidden. An adapter that ignores stretching
  reads back garbage.

Unlike UART, I2C is **not pipelined**: the ``arv_dtm_cmd`` FSM stalls in S_RESP
(waiting on the read phase) and cannot process the next request while the host is
still writing, so streaming N requests would overrun the RX FIFO and only clock
out one response. We therefore keep the base-class (un-pipelined) ``transact_many``
-- one write-then-read per DMI transaction.

The physical adapter (USB-ISS, FT232H/pyftdi, ...) is a pluggable
:class:`I2cBackend`; :class:`I2cTransport` is adapter-agnostic.
"""

from __future__ import annotations

import abc

from ..errors import TransportError
from .base import Transport


class I2cBackend(abc.ABC):
    """A host-side I2C master. One method does the DTM's combined transaction."""

    #: Human-readable adapter name (e.g. "usb-iss", "ft232h", "mock").
    name = "abstract"

    def open(self) -> None:
        """Open/configure the adapter (default no-op)."""

    def close(self) -> None:
        """Release the adapter (default no-op)."""

    @abc.abstractmethod
    def write_read(self, addr7: int, out: bytes, read_len: int) -> bytes:
        """Combined I2C write-then-read to 7-bit target ``addr7``.

        Writes ``out``, issues a **repeated START**, then reads ``read_len``
        bytes (NACK the last, then STOP), honouring **clock stretching**. Returns
        the read bytes. Raises on NACK (no device at ``addr7``) or bus error.
        """


class I2cTransport(Transport):
    """DMI-over-I2C transport over a pluggable :class:`I2cBackend`."""

    kind = "i2c"

    def __init__(self, backend: I2cBackend, target_addr: int = 0x30,
                 read_timeout: float = 1.0):
        self.backend = backend
        if not 0 <= int(target_addr) <= 0x7F:
            # Masking would silently talk to a different device (0xA0 -> 0x20).
            raise ValueError(f"I2C target address 0x{int(target_addr):x} is not a "
                             "7-bit address (0x00..0x7f)")
        self.target_addr = int(target_addr)
        self.read_timeout = float(read_timeout)

    def open(self) -> None:
        self.backend.open()

    def connect(self) -> None:
        """Bring the link up. I2C has no auto-baud handshake -- opening the
        adapter is enough; the first DMI access (the DM's DTMSTS/dmstatus read)
        validates that the target ACKs at ``target_addr``."""
        self.open()

    def transact(self, request: bytes, response_len: int) -> bytes:
        try:
            resp = self.backend.write_read(self.target_addr, request, response_len)
        except TransportError:
            raise
        except Exception as exc:  # adapter-specific errors -> uniform TransportError
            raise TransportError(
                f"I2C transaction to 0x{self.target_addr:02x} failed: {exc}"
            ) from exc
        if len(resp) != response_len:
            raise TransportError(
                f"short I2C response from 0x{self.target_addr:02x}: got "
                f"{len(resp)}/{response_len} bytes ({resp.hex() or '<none>'})"
            )
        return resp

    # NOTE: deliberately NO transact_many override -- I2C cannot pipeline (the
    # cmd FSM stalls in S_RESP), so the base-class un-pipelined loop is correct.

    def close(self) -> None:
        self.backend.close()

    def __repr__(self) -> str:
        return (f"I2cTransport(backend={self.backend.name}, "
                f"target=0x{self.target_addr:02x})")


class MockI2cBackend(I2cBackend):
    """In-process I2C master onto a :class:`~arvern_debug.mock.dm_model.MockDm`.

    Models the DTM's combined write-then-read: a write-then-read to the matching
    7-bit address hands the request straight to the mock DM and returns its
    response; any other address NACKs. Headless-testable, no hardware."""

    name = "mock"

    def __init__(self, dm=None, target_addr: int = 0x30):
        from ..mock.dm_model import MockDm
        self.dm = dm if dm is not None else MockDm()
        self.target_addr = target_addr & 0x7F

    def write_read(self, addr7: int, out: bytes, read_len: int) -> bytes:
        if (addr7 & 0x7F) != self.target_addr:
            raise TransportError(f"no I2C ACK at 0x{addr7:02x} (target is "
                                 f"0x{self.target_addr:02x})")
        resp = self.dm.transact(out)          # 7B request -> 5B response
        return resp[:read_len]
