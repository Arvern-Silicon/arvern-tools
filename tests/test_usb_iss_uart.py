# SPDX-License-Identifier: BSD-3-Clause
"""UART-over-USB-ISS transport tests against a fake USB-ISS serial device.

No hardware: a small fake models the USB-ISS serial-mode protocol (0x5A version/
mode + the 0x62 [ACK][TxCount][RxCount]<rx> exchange) so the transport's framing,
RX accumulation, auto-baud and NACK handling are all exercised headless.
"""

import pytest

import serial  # pyserial (a core dep)

from arvern_debug.errors import SyncError, TransportError
from arvern_debug.transport.usb_iss_uart import UsbIssUartTransport, baud_to_divisor


class FakeUsbIss:
    """Minimal USB-ISS serial-mode device. ``on_tx(tx)->bytes`` yields the 'DTM'
    bytes queued for return; ``drip`` returns at most that many RX bytes per 0x62
    (to exercise accumulate-across-polls); ``nack`` forces every 0x62 to NACK."""

    def __init__(self, on_tx=None, drip=None, nack=False):
        self.baudrate = 115200
        self._out = bytearray()          # device -> host
        self._dtm_rx = bytearray()       # serial RX waiting to return
        self._in = bytearray()
        self._on_tx = on_tx or (lambda tx: b"")
        self._drip = drip
        self._nack = nack

    def write(self, data):
        self._in.extend(data)
        self._parse()

    def _parse(self):
        b = self._in
        while b:
            if b[0] == 0x5A:                         # ISS command
                if len(b) < 2:
                    return
                if b[1] == 0x01:                     # ISS_VERSION
                    del b[:2]; self._out += bytes([0x07, 0x02, 0x00])
                elif b[1] == 0x02:                   # ISS_MODE serial: 5 bytes
                    if len(b) < 5:
                        return
                    del b[:5]; self._out += bytes([0xFF, 0x00])
                else:
                    del b[:2]
            elif b[0] == 0x62:                       # SERIAL_IO: 0x62 + tx
                tx = bytes(b[1:]); del b[:]          # one exchange per write
                self._dtm_rx += self._on_tx(tx)
                if self._drip is not None:
                    rx = bytes(self._dtm_rx[:self._drip]); del self._dtm_rx[:self._drip]
                else:
                    rx = bytes(self._dtm_rx); self._dtm_rx.clear()
                ack = 0x00 if self._nack else 0xFF
                self._out += bytes([ack, len(self._dtm_rx) & 0xFF, len(rx)]) + rx
            else:
                del b[:1]

    def flush(self):
        pass

    def read(self, n):
        chunk = bytes(self._out[:n]); del self._out[:n]; return chunk

    def reset_input_buffer(self):
        self._out.clear(); self._in.clear()

    def close(self):
        pass


def _transport(monkeypatch, fake, **kw):
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: fake)
    return UsbIssUartTransport("/dev/fake", baud=115200, **kw)


REQ = bytes([0x55, 1, 2, 3, 4, 5, 0])       # a 7-byte DMI request shape


def test_baud_to_divisor():
    assert baud_to_divisor(115200) == 0x0019    # 25, per the vendor table
    assert baud_to_divisor(19200) == 0x009B     # 155
    assert baud_to_divisor(1_000_000) == 2
    with pytest.raises(ValueError):
        baud_to_divisor(1)                       # divisor > 0xFFFF


def test_open_checks_version_and_sets_mode(monkeypatch):
    fake = FakeUsbIss()
    t = _transport(monkeypatch, fake)
    t.open()                                     # version + serial-mode must ACK
    assert t._ser is fake


def test_connect_auto_baud_echo(monkeypatch):
    # DTM echoes 0x80 -> connect() locks without raising.
    fake = FakeUsbIss(on_tx=lambda tx: b"\x80" if 0x80 in tx else b"")
    t = _transport(monkeypatch, fake)
    t.connect()


def test_connect_no_echo_raises(monkeypatch):
    fake = FakeUsbIss(on_tx=lambda tx: b"")      # nothing ever comes back
    t = _transport(monkeypatch, fake, sync_attempts=2)
    with pytest.raises(SyncError):
        t.connect()


def test_connect_recovers_via_break_when_dtm_locked(monkeypatch):
    # A DTM whose auto-baud is already LOCKED won't re-echo 0x80 until a 0x00
    # break re-arms it. connect() must send 0x80 (miss), break, then 0x80 echoes.
    # (Regression: the break used to be truncated by the immediate baud switch,
    # so a locked DTM never unlocked and reconnect failed.)
    import arvern_debug.transport.usb_iss_uart as mod
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)     # skip the break's TX wait
    st = {"locked": True}

    def dtm(tx):
        if 0x00 in tx:                           # break byte -> unlock
            st["locked"] = False
            return b""
        if 0x80 in tx and not st["locked"]:
            return b"\x80"                       # unlocked -> echo the sync
        return b""                               # locked / bare poll -> nothing

    fake = FakeUsbIss(on_tx=dtm)
    t = _transport(monkeypatch, fake, sync_attempts=3, read_timeout=0.05)
    t.connect()                                  # succeeds only if the break re-armed the DTM
    assert st["locked"] is False                 # the break byte actually reached the DTM


def test_transact_returns_response(monkeypatch):
    resp = bytes([0xA1, 0xB2, 0xC3, 0xD4, 0xE5])
    fake = FakeUsbIss(on_tx=lambda tx: resp if len(tx) >= 5 else b"")
    t = _transport(monkeypatch, fake)
    t.open()
    assert t.transact(REQ, 5) == resp


def test_transact_accumulates_across_polls(monkeypatch):
    resp = bytes(range(5))
    fake = FakeUsbIss(on_tx=lambda tx: resp if len(tx) >= 5 else b"", drip=2)
    t = _transport(monkeypatch, fake)
    t.open()
    assert t.transact(REQ, 5) == resp            # 2+2+1 dripped over three 0x62s


def test_transact_tx_nack_raises(monkeypatch):
    fake = FakeUsbIss(nack=True)
    t = _transport(monkeypatch, fake)
    t.open()
    with pytest.raises(TransportError):
        t.transact(REQ, 5)
