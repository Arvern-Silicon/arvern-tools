# SPDX-License-Identifier: BSD-3-Clause
"""Regression tests for transport / port / target / CLI review fixes (no hardware).

JTAG burst/sticky fixes live in test_jtag.py (they share its RTL-faithful fake).
"""

import os
import subprocess
import sys

import pytest
import serial

from arvern_debug import cli
from arvern_debug.errors import SyncError, TransportError
from arvern_debug.transport.uart import SYNC_CHAR, UartTransport

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# --- T4/T5: UART late reply after a timeout, and I/O error wrapping -----------

class _LateDtmSer:
    """Serial double for a UART DTM. A 7-byte request gets a 5-byte response
    ``[0, a, a, a, a]`` (a = DMI address). With ``late_next`` the response is
    withheld and only shows up when the host next writes anything (a reply that
    missed the read deadline). A break (0x00 at the break baud) aborts the DTM,
    dropping a pending reply; 0x80 echoes."""

    def __init__(self, break_baud=300):
        self.baudrate = 115200
        self.break_baud = break_baud
        self._out = bytearray()
        self._late = b""
        self.late_next = False
        self.raise_on_write = False
        self.breaks = 0

    def reset_input_buffer(self):
        self._out.clear()

    def reset_output_buffer(self):
        pass

    def write(self, data):
        if self.raise_on_write:
            raise serial.SerialException("device disconnected")
        if data == b"\x00" and self.baudrate == self.break_baud:
            self._late = b""            # abort: the DTM drops its pending reply
            self.breaks += 1
            return
        self._out += self._late         # the late reply finally arrives
        self._late = b""
        if data == bytes([SYNC_CHAR]):
            self._out += data
            return
        for i in range(0, len(data) - 6, 7):        # one or more request frames
            frame = data[i:i + 7]
            if frame[0] != 0x55:
                continue
            resp = bytes([0, frame[1], frame[1], frame[1], frame[1]])
            if self.late_next:
                self.late_next = False
                self._late = resp
            else:
                self._out += resp

    def flush(self):
        pass

    def read(self, n):
        b = bytes(self._out[:n])
        del self._out[:n]
        return b


def _uart():
    t = UartTransport("/dev/fake", read_timeout=0.02, sync_attempts=2, baud_sweep=())
    t._ser = _LateDtmSer()
    t.open = lambda: None
    t.connect()
    return t


def _dmi_req(addr):
    return bytes([0x55, addr, 0, 0, 0, 0, 1])


def test_uart_late_reply_not_read_as_next_response():
    t = _uart()
    t._ser.late_next = True
    with pytest.raises(TransportError, match="short"):
        t.transact(_dmi_req(0x11), 5)
    # Next op must get ITS response (0x22), not the stale 0x11 reply.
    assert t.transact(_dmi_req(0x22), 5) == bytes([0, 0x22, 0x22, 0x22, 0x22])
    assert t._ser.breaks >= 2               # connect + the re-sync


def test_uart_batch_late_reply_resyncs():
    t = _uart()
    t._ser.late_next = True
    with pytest.raises(TransportError, match="short"):
        t.transact_many([_dmi_req(0x11)], 5)
    assert t.transact_many([_dmi_req(0x22), _dmi_req(0x23)], 5) == [
        bytes([0, 0x22, 0x22, 0x22, 0x22]), bytes([0, 0x23, 0x23, 0x23, 0x23])]


def test_uart_hot_path_does_not_resync():
    t = _uart()
    n = t._ser.breaks
    for a in (1, 2, 3):
        t.transact(_dmi_req(a), 5)
    assert t._ser.breaks == n


def test_uart_serial_exception_wrapped():
    t = _uart()
    t._ser.raise_on_write = True
    with pytest.raises(TransportError, match="disconnected"):
        t.transact(_dmi_req(0x11), 5)


def test_uart_rejects_zero_baud():
    with pytest.raises(ValueError, match="positive"):
        UartTransport("/dev/fake", baud=0)


# --- T4/T5/T9: USB-ISS serial (UART) ------------------------------------------

from test_usb_iss_uart import FakeUsbIss  # noqa: E402
from arvern_debug.transport.usb_iss_uart import UsbIssUartTransport  # noqa: E402


class _LateIssDtm:
    """on_tx for FakeUsbIss: answers DMI requests, can make one reply late (it
    is delivered with the NEXT exchange), echoes 0x80, and a break (0x00) drops
    a pending late reply."""

    def __init__(self):
        self.late_next = False
        self._late = b""

    def __call__(self, tx):
        if not tx:
            return b""                      # bare poll: the late reply is not here yet
        out, self._late = self._late, b""
        if tx == b"\x00":
            return b""                      # break: DTM aborts, late reply lost
        if tx == bytes([SYNC_CHAR]):
            return out + tx
        if len(tx) == 7:
            resp = bytes([0, tx[1], tx[1], tx[1], tx[1]])
            if self.late_next:
                self.late_next = False
                self._late = resp
                return out
            return out + resp
        return out


def test_usb_iss_uart_late_reply_resyncs(monkeypatch):
    dtm = _LateIssDtm()
    fake = FakeUsbIss(on_tx=dtm)
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: fake)
    monkeypatch.setattr("time.sleep", lambda s: None)
    t = UsbIssUartTransport("/dev/fake", baud=115200, read_timeout=0.02)
    t.connect()
    dtm.late_next = True
    with pytest.raises(TransportError, match="short"):
        t.transact(_dmi_req(0x11), 5)
    assert t.transact(_dmi_req(0x22), 5) == bytes([0, 0x22, 0x22, 0x22, 0x22])


def test_usb_iss_uart_bad_baud_is_value_error():
    with pytest.raises(ValueError):
        UsbIssUartTransport("/dev/fake", baud=40)
    with pytest.raises(ValueError):
        UsbIssUartTransport("/dev/fake", baud=0)


class _DeadIss:
    """Opens, but never answers ISS_VERSION."""

    def __init__(self):
        self.closed = False

    def write(self, d): pass
    def flush(self): pass
    def read(self, n): return b""
    def reset_input_buffer(self): pass

    def close(self):
        self.closed = True


def test_usb_iss_uart_failed_setup_releases_port(monkeypatch):
    dead = _DeadIss()
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: dead)
    t = UsbIssUartTransport("/dev/fake")
    with pytest.raises(TransportError, match="not detected"):
        t.open()
    assert dead.closed and t._ser is None


def test_usb_iss_i2c_failed_setup_releases_port(monkeypatch):
    from arvern_debug.transport.usb_iss import UsbIssI2cBackend
    dead = _DeadIss()
    monkeypatch.setattr(serial, "Serial", lambda *a, **k: dead)
    b = UsbIssI2cBackend("/dev/fake")
    with pytest.raises(TransportError, match="not detected"):
        b.open()
    assert dead.closed and b._ser is None


# --- T4: USB-ISS I2C header validation + flush after a bad reply --------------

class _IssI2cSer:
    def __init__(self, replies):
        self.replies = list(replies)
        self._out = bytearray()
        self.flushes = 0

    def write(self, d):
        self._out += self.replies.pop(0)

    def flush(self): pass

    def read(self, n):
        b = bytes(self._out[:n])
        del self._out[:n]
        return b

    def reset_input_buffer(self):
        self.flushes += 1
        self._out.clear()


def _iss_backend(replies):
    from arvern_debug.transport.usb_iss import UsbIssI2cBackend
    b = UsbIssI2cBackend("/dev/fake")
    b._ser = _IssI2cSer(replies)
    return b


@pytest.mark.parametrize("header", [b"\x01\x05", b"\x00\x02", b"\xff\x03", b"\xff"])
def test_usb_iss_i2c_rejects_bad_header(header):
    b = _iss_backend([header + b"\xAA" * 5])
    with pytest.raises(TransportError):
        b.write_read(0x30, b"\x55" + b"\x00" * 6, 5)


def test_usb_iss_i2c_flushes_after_bad_reply():
    good = b"\xff\x05" + bytes([0, 1, 2, 3, 4])
    b = _iss_backend([b"\xff\x03\x09\x09\x09", good])
    with pytest.raises(TransportError):
        b.write_read(0x30, b"\x55" + b"\x00" * 6, 5)
    assert b.write_read(0x30, b"\x55" + b"\x00" * 6, 5) == bytes([0, 1, 2, 3, 4])
    assert b._ser.flushes == 1


def test_usb_iss_i2c_good_reply_no_flush():
    good = b"\xff\x05" + bytes([0, 1, 2, 3, 4])
    b = _iss_backend([good, good])
    b.write_read(0x30, b"\x55" + b"\x00" * 6, 5)
    b.write_read(0x30, b"\x55" + b"\x00" * 6, 5)
    assert b._ser.flushes == 0


def test_i2c_transport_rejects_8bit_address():
    from arvern_debug.transport.i2c import I2cTransport, MockI2cBackend
    with pytest.raises(ValueError, match="7-bit"):
        I2cTransport(MockI2cBackend(), target_addr=0xA0)


# --- T6: FTDI interface on multi-channel parts --------------------------------

class _PI:
    def __init__(self, device, pid, serial_number=None, location=None):
        self.device, self.vid, self.pid = device, 0x0403, pid
        self.serial_number, self.location = serial_number, location


def _ports(monkeypatch, plist):
    monkeypatch.setattr("serial.tools.list_ports.comports", lambda: plist)


def test_ftdi_url_linux_location_picks_interface(monkeypatch):
    from arvern_debug import ports
    _ports(monkeypatch, [_PI("/dev/ttyUSB1", 0x6010, "FT1234", "1-1.2:1.1")])
    assert ports.ftdi_url_for_device("/dev/ttyUSB1") == "ftdi://0x0403:0x6010:FT1234/2"


def test_ftdi_url_macos_name_picks_interface(monkeypatch):
    from arvern_debug import ports
    _ports(monkeypatch, [_PI("/dev/cu.usbserial-FT1234B", 0x6011, "FT1234", "20-1")])
    assert ports.ftdi_url_for_device("/dev/cu.usbserial-FT1234B") == \
        "ftdi://0x0403:0x6011:FT1234/2"


def test_ftdi_url_unknown_channel_skips_fast_mode(monkeypatch):
    from arvern_debug import ports
    _ports(monkeypatch, [_PI("/dev/cu.usbserial-0001", 0x6010, "FT1234", "20-1")])
    monkeypatch.setattr(sys, "platform", "darwin")
    assert ports.ftdi_url_for_device("/dev/cu.usbserial-0001") is None


def test_ftdi_url_single_interface_unchanged(monkeypatch):
    from arvern_debug import ports
    _ports(monkeypatch, [_PI("/dev/cu.usbserial-FTX", 0x6001, "FTX", "20-1")])
    assert ports.ftdi_url_for_device("/dev/cu.usbserial-FTX") == "ftdi://0x0403:0x6001:FTX/1"


# --- T9: transport closed when DM bring-up fails ------------------------------

def test_open_uart_closes_transport_when_dm_connect_fails(monkeypatch):
    from arvern_debug.target import Target
    from arvern_debug.dm import DebugModule
    closed = []

    class _T:
        def close(self):
            closed.append(True)

    monkeypatch.setattr(Target, "_make_uart_transport",
                        staticmethod(lambda *a, **k: _T()))

    def _boom(self):
        raise SyncError("no echo")

    monkeypatch.setattr(DebugModule, "connect", _boom)
    with pytest.raises(SyncError):
        Target.open_uart("/dev/fake", adapter="generic")
    assert closed == [True]


# --- D9: RMW only the unaligned edge words ------------------------------------

class _MemDm:
    def __init__(self):
        self.mem = {}
        self.reads = []

    def read_mem_block(self, addr, n, progress=None):
        self.reads.append((addr, n))
        return [self.mem.get(addr + 4 * i, 0x11111111 * ((addr // 4 + i) % 15 + 1))
                for i in range(n)]


@pytest.mark.parametrize("addr,length", [(0x1000, 4001), (0x1001, 4000), (0x1003, 4),
                                         (0x1001, 2), (0x1000, 4096), (0x1002, 4093)])
def test_to_words_reads_only_edges(addr, length):
    from arvern_debug.target import Target
    dm = _MemDm()
    t = Target(dm)
    data = bytes((i * 7) & 0xFF for i in range(length))
    start, words = t._to_words(addr, data)
    assert all(n == 1 for _, n in dm.reads) and len(dm.reads) <= 2
    # Result equals a full-span read-modify-write.
    end = (addr + length + 3) & ~3
    full = bytearray(b"".join(w.to_bytes(4, "little")
                              for w in _MemDm().read_mem_block(start, (end - start) // 4)))
    full[addr - start:addr - start + length] = data
    assert words == [int.from_bytes(full[i:i + 4], "little") for i in range(0, len(full), 4)]


# --- T5/T10/T11b: CLI argument validation and error handling ------------------

@pytest.mark.parametrize("argv", [
    ["-b", "0", "info"],
    ["--i2c-addr", "0xA0", "info"],
    ["reg", "33", "5"],
    ["csr", "0x1300", "1"],
])
def test_cli_rejects_out_of_range(argv, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 2


def test_cli_reg_accepts_hex():
    args = cli.build_parser().parse_args(["reg", "0x1f"])
    assert args.n == 31
    args = cli.build_parser().parse_args(["csr", "0xfff"])
    assert args.addr == 0xFFF


def test_cli_load_missing_file_fails_before_connecting(monkeypatch, capsys):
    import arvern_debug.cli as c

    def _no_link(*a, **k):
        raise AssertionError("must not connect")

    monkeypatch.setattr(c, "resolve_link", _no_link)
    assert c.main(["-p", "/dev/fake", "load", "/nonexistent/fw.elf"]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_cli_value_error_is_reported(monkeypatch, capsys):
    import arvern_debug.cli as c
    monkeypatch.setattr(c, "resolve_link", lambda *a: ("/dev/fake", "usb-iss", False))

    def _open(*a, **k):
        raise ValueError("baud 40 out of USB-ISS serial range")

    monkeypatch.setattr(c.Target, "open_link", staticmethod(_open))
    assert c.main(["info"]) == 2
    assert "out of USB-ISS serial range" in capsys.readouterr().err


# --- T11c / T11d: diagnostics --------------------------------------------------

def test_uart_diag_loopback_bad_port_no_traceback():
    env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"))
    r = subprocess.run([sys.executable, os.path.join(ROOT, "diagnostics", "uart_diag.py"),
                        "--loopback", "-p", "/dev/does-not-exist-arvern"],
                       capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 1
    assert "Traceback" not in r.stderr
    assert "FAIL" in r.stdout


def test_check_dm_does_not_halt():
    sys.path.insert(0, os.path.join(ROOT, "diagnostics"))
    try:
        from _common import Diag, check_dm
    finally:
        sys.path.pop(0)
    calls = []

    class _Dm:
        def dmstatus(self): return 0x3
        def sba_read32(self, a): calls.append("sba"); return 0x1234
        def halt(self): calls.append("halt")
        def resume(self): calls.append("resume")
        def is_halted(self): return False

    class _T:
        dm = _Dm()

    d = Diag("t")
    check_dm(d, _T(), 0x20000000)
    assert calls == ["sba"] and not d.failed


def test_ftdi_url_windows_multi_channel_skips_fast_mode(monkeypatch):
    """FTDIBUS on Windows gives no location: never guess a channel from the
    serial number (a wrong guess opens the wrong channel with no fallback)."""
    from types import SimpleNamespace

    from serial.tools import list_ports

    from arvern_debug import ports
    monkeypatch.setattr(sys, "platform", "win32")
    port = SimpleNamespace(device="COM7", vid=0x0403, pid=0x6010,
                           serial_number="FT1234B", location=None)
    monkeypatch.setattr(list_ports, "comports", lambda: [port])
    assert ports.ftdi_url_for_device("COM7") is None
