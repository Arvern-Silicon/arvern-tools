# SPDX-License-Identifier: BSD-3-Clause
"""DMI codec + Dmi-over-loopback tests (no serial port, no hardware)."""

import pytest

from arvern_debug.dmi import (
    OP_READ,
    OP_WRITE,
    RESPONSE_LEN,
    Dmi,
    decode_response,
    encode_request,
)
from arvern_debug.errors import DmiError
from arvern_debug.mock import LoopbackTransport, MockDm


def test_encode_request_frame():
    # addr=0x11, op=read, data=0 -> matches uart_tasks.v dmi_uart layout
    assert encode_request(0x11, OP_READ, 0) == bytes([0x55, 0x11, 0, 0, 0, 0, OP_READ])
    # 32-bit data is big-endian / MSB-first
    assert encode_request(0x3C, OP_WRITE, 0xDEADBEEF) == bytes(
        [0x55, 0x3C, 0xDE, 0xAD, 0xBE, 0xEF, OP_WRITE]
    )
    # addr masked to 7 bits, op to 2 bits
    assert encode_request(0xFF, 0xFF, 0)[1] == 0x7F
    assert encode_request(0x00, 0xFF, 0)[6] == 0x03


def test_decode_response():
    status, data = decode_response(bytes([0x00, 0x12, 0x34, 0x56, 0x78]))
    assert status == 0
    assert data == 0x12345678
    # only low 2 bits of the status byte are significant
    status, _ = decode_response(bytes([0xF2, 0, 0, 0, 0]))
    assert status == 2


def test_decode_response_bad_length():
    with pytest.raises(DmiError):
        decode_response(bytes([0, 0, 0, 0]))  # 4 != RESPONSE_LEN


def test_dmi_over_loopback_roundtrip():
    dmi = Dmi(LoopbackTransport(MockDm()))
    dmi.connect()
    dmi.write(0x10, 0x00000001)  # dmcontrol.dmactive
    # dmstatus version field is 3 (Debug Spec 1.0)
    assert dmi.read(0x11) & 0xF == 3


def test_response_len_constant():
    assert RESPONSE_LEN == 5


def test_xfer_many_batches_and_orders():
    # A batch of writes followed by a batch of reads must round-trip in order.
    dmi = Dmi(LoopbackTransport(MockDm()))
    dmi.connect()
    dmi.write(0x10, 0x00000001)  # dmactive so SBA/regs are live isn't needed here
    # Use SBA scratch memory to prove ordered, distinct payloads survive a batch.
    # (Halt first so SBA is serviced.)
    dmi.write(0x10, 0x80000001)  # haltreq | dmactive
    dmi.read(0x11)
    # Write four distinct words at increasing addresses via a batched xfer.
    dmi.write(0x38, (2 << 17) | (1 << 16))  # sbcs: 32-bit, autoincrement
    dmi.write(0x39, 0x1000)                  # sbaddress0
    stats = dmi.xfer_many([(0x3C, OP_WRITE, 0xA0 + i) for i in range(4)])
    assert [s for (s, _d) in stats] == [0, 0, 0, 0]
    # Read them back with a batched read chain.
    dmi.write(0x38, (1 << 20) | (1 << 15) | (2 << 17) | (1 << 16))  # readonaddr+readondata+autoincr
    dmi.write(0x39, 0x1000)                  # triggers fetch of word0
    resps = dmi.xfer_many([(0x3C, OP_READ)] * 4)
    assert [d for (_s, d) in resps] == [0xA0, 0xA1, 0xA2, 0xA3]


def test_xfer_many_raises_on_failed_status():
    # A malformed frame makes the mock report failed status; xfer_many must raise.
    class _BadTransport(LoopbackTransport):
        def transact_many(self, requests, response_len):
            # Corrupt the SYNC byte of the 2nd request so the model fails it.
            out = []
            for i, r in enumerate(requests):
                r2 = bytes([0x00]) + r[1:] if i == 1 else r
                out.append(self.transact(r2, response_len))
            return out

    dmi = Dmi(_BadTransport(MockDm()))
    dmi.connect()
    with pytest.raises(DmiError):
        dmi.xfer_many([(0x10, OP_READ), (0x11, OP_READ), (0x12, OP_READ)])


def test_xfer_many_empty():
    dmi = Dmi(LoopbackTransport(MockDm()))
    dmi.connect()
    assert dmi.xfer_many([]) == []


def test_batch_failure_resyncs_link_before_raising():
    """A sticky DMI error must be cleared even though the op still fails.

    Without this the failure cascades: the load raises, the sticky error stays
    latched in the DTM, and every later op (core-info, register reads) fails
    with the same status=2 -- a dead session from one transient desync.
    """
    import pytest
    from arvern_debug.dmi import Dmi, OP_WRITE, DmiError

    class FailingTransport:
        def __init__(self):
            self.recovered = 0
        def transact_many(self, requests, response_len):
            # status=2 (FAILED) on the single op in the batch
            return [bytes([2, 0, 0, 0, 0]) for _ in requests]
        def recover_link(self):
            self.recovered += 1

    t = FailingTransport()
    dmi = Dmi(t)
    with pytest.raises(DmiError) as ei:
        dmi.xfer_many([(0x3C, OP_WRITE, 0xDEAD), (0x3C, OP_WRITE, 0xBEEF)])
    assert t.recovered == 1, "sticky DMI error left set -> next op would also fail"
    assert "resynced" in str(ei.value)
