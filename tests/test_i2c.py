# SPDX-License-Identifier: BSD-3-Clause
"""I2C transport tests against the in-process mock DM (no adapter, no hardware).

The DMI codec is shared with UART, so these check the I2C-specific layer: a DMI
transaction = one combined write-then-read to the target address, wrong address
NACKs, and the full DM/Target stack works over I2C exactly as over UART.
"""

import pytest

from arvern_debug.dm import DebugModule
from arvern_debug.errors import TransportError
from arvern_debug.mock import MockDm
from arvern_debug.target import Target
from arvern_debug.transport.base import Transport
from arvern_debug.transport.i2c import I2cTransport, MockI2cBackend


def _target(mem=None, addr=0x30):
    dm_model = MockDm(mem)
    transport = I2cTransport(MockI2cBackend(dm_model, target_addr=addr), target_addr=addr)
    dm = DebugModule.over(transport)
    dm.connect()
    return Target(dm), dm_model


def test_dm_stack_works_over_i2c():
    t, _ = _target()
    assert t.dm.dm_version() == 3
    t.halt()
    assert t.is_halted()
    t.write_reg(10, 0x600DF00D)
    assert t.read_reg(10) == 0x600DF00D
    t.write_word(0x80000000, 0xABCD1234)          # SBA write/read
    assert t.read_word(0x80000000) == 0xABCD1234
    t.resume()
    assert not t.is_halted()


def test_transact_is_one_write_then_read():
    # Each DMI transaction is exactly one combined write-then-read to the target;
    # spy on the backend to confirm the request frame and response length.
    calls = []
    dm_model = MockDm()
    backend = MockI2cBackend(dm_model, target_addr=0x30)
    real = backend.write_read
    backend.write_read = lambda a, o, n: calls.append((a, bytes(o), n)) or real(a, o, n)
    dm = DebugModule.over(I2cTransport(backend, target_addr=0x30))
    dm.connect()
    calls.clear()
    dm.dmstatus()                                  # one DMI read
    assert len(calls) == 1
    addr, out, nread = calls[0]
    assert addr == 0x30
    assert out[0] == 0x55 and len(out) == 7        # SYNC + 7-byte request frame
    assert nread == 5                              # 5-byte response


def test_wrong_target_address_nacks():
    # The mock backend answers only its target address; the DM sees a NACK as a
    # TransportError (no silent wrong-device reads).
    backend = MockI2cBackend(MockDm(), target_addr=0x30)
    dm = DebugModule.over(I2cTransport(backend, target_addr=0x22))  # mismatched
    with pytest.raises(TransportError):
        dm.connect()                               # first DMI access NACKs


def test_i2c_does_not_pipeline():
    # I2C must use the base (un-pipelined) transact_many -- overriding it would
    # overrun the DTM (the cmd FSM can't process the next request mid-write).
    assert I2cTransport.transact_many is Transport.transact_many


# -- USB-ISS backend ----------------------------------------------------------
def test_usb_iss_direct_sequence():
    from arvern_debug.transport.usb_iss import direct_write_read_seq
    out = bytes([0x55, 0x11, 0xDE, 0xAD, 0xBE, 0xEF, 0x02])   # 7-byte DMI request
    seq = direct_write_read_seq(0x30, out, 5)
    assert seq == bytes([
        0x57,                                   # I2C_DIRECT
        0x01, 0x37, 0x60, *out,                 # START, WRITE8, addr<<1|0, request
        0x02, 0x30, 0x61,                       # RESTART, WRITE1, addr<<1|1
        0x23, 0x04, 0x20,                       # READ4 (ACK), NACK, READ1 (NACK)
        0x03,                                   # STOP
    ])


class _FakeIssSerial:
    """Minimal USB-ISS serial double: answers VERSION/MODE, and a DIRECT command
    with a 2-byte OK status + the mock DM's 5-byte response."""
    def __init__(self, dm):
        self.dm = dm
        self._out = b""
        self._in = b""

    def write(self, data):
        self._in += data
        # dispatch on the leading command byte
        if self._in[:2] == bytes([0x5A, 0x01]):          # ISS_VERSION
            self._out += bytes([0x07, 0x09, 0x60]); self._in = b""
        elif self._in[:2] == bytes([0x5A, 0x02]) and len(self._in) >= 4:  # ISS_MODE
            self._out += bytes([0xFF, 0x00]); self._in = b""
        elif self._in[:1] == bytes([0x57]):              # I2C_DIRECT
            # extract the 7 request bytes: after [57,01,WRITE8,addrW] come 7 bytes
            req = self._in[4:11]
            resp = self.dm.transact(req)                 # 5-byte DMI response
            # I2C_DIRECT reply = [0xff success][byte_count] then the data
            self._out += bytes([0xFF, len(resp)]) + resp
            self._in = b""

    def flush(self):
        pass

    def read(self, n):
        b, self._out = self._out[:n], self._out[n:]
        return b

    def close(self):
        pass


def test_usb_iss_backend_over_fake_serial():
    from arvern_debug.transport import usb_iss
    dm_model = MockDm()
    backend = usb_iss.UsbIssI2cBackend("/dev/fake")
    backend._ser = _FakeIssSerial(dm_model)          # inject fake, skip real open()
    backend._check_version()
    backend._set_mode()
    dm = DebugModule.over(I2cTransport(backend, target_addr=0x30))
    dm.connect()
    assert dm.dm_version() == 3
    dm.halt()
    dm.write_gpr(11, 0x1234ABCD)
    assert dm.read_gpr(11) == 0x1234ABCD
