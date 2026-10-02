# SPDX-License-Identifier: BSD-3-Clause
"""gdbserver GUI (GdbPanel) tests -- persistence + port refresh, headless.

No display, no hardware. Skips cleanly where PySide6 is not installed.
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QSettings          # noqa: E402
from PySide6.QtWidgets import QApplication    # noqa: E402

from arvern_debug.gui.gdbpanel import GdbPanel, MOCK_PORT  # noqa: E402
from arvern_debug.gdbserver import build_parser            # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _isolate_settings():
    QSettings("aRVern", "gdbserver").clear()
    yield
    QSettings("aRVern", "gdbserver").clear()


def test_settings_survive_relaunch_via_gui_flag(qapp):
    # Regression: launching `arvern-gdbserver --gui` used to clobber the saved
    # link config because the CLI defaults (uart / 115200 / 0x30 / 400k) were
    # applied over the restored QSettings. The parser now defaults those to None,
    # so an argless relaunch must preserve what the last session saved.
    a = GdbPanel(None)
    a.transport_combo.setCurrentIndex(a.transport_combo.findData("i2c"))
    a.baud_combo.setEditText("921600")
    a.i2c_speed_combo.setCurrentText("1000k")
    a.listen_edit.setText("localhost:9999")
    a._save_settings()

    args = build_parser().parse_args([])          # `--gui` with no other flags
    b = GdbPanel(args)
    assert b._transport() == "i2c"
    assert b.baud_combo.currentText() == "921600"
    assert b.i2c_speed_combo.currentText() == "1000k"
    assert b.listen_edit.text() == "localhost:9999"


def test_explicit_cli_arg_still_overrides_saved(qapp):
    # ...but an *explicit* flag must still win over the saved value.
    a = GdbPanel(None)
    a.transport_combo.setCurrentIndex(a.transport_combo.findData("uart"))
    a._save_settings()
    args = build_parser().parse_args(["--transport", "i2c"])
    b = GdbPanel(args)
    assert b._transport() == "i2c"


def test_refresh_selects_newly_attached_port(qapp, monkeypatch):
    # Regression: attaching a dongle then clicking Refresh left the combo stuck on
    # 'mock'. Refresh must select a real port that just appeared.
    import arvern_debug.gui.gdbpanel as gp

    monkeypatch.setattr(gp, "list_serial_ports", lambda usb_only=True: [])
    panel = GdbPanel(None)                          # no hardware -> only 'mock'
    assert panel.port_combo.currentData() == MOCK_PORT

    class _P:                                        # minimal ListPortInfo stand-in
        device = "/dev/cu.usbmodemTEST"
    monkeypatch.setattr(gp, "list_serial_ports", lambda usb_only=True: [_P()])
    monkeypatch.setattr(gp, "describe_port", lambda p: p.device)
    panel._refresh_ports()                           # <- the "attach + Refresh" moment
    assert panel.port_combo.currentData() == "/dev/cu.usbmodemTEST"


def test_refresh_keeps_real_selection(qapp, monkeypatch):
    # A real port the user chose must survive a Refresh that still sees it.
    import arvern_debug.gui.gdbpanel as gp

    class _P:
        def __init__(self, dev): self.device = dev
    ports = [_P("/dev/ttyA"), _P("/dev/ttyB")]
    monkeypatch.setattr(gp, "list_serial_ports", lambda usb_only=True: ports)
    monkeypatch.setattr(gp, "describe_port", lambda p: p.device)
    panel = GdbPanel(None)
    i = panel.port_combo.findData("/dev/ttyB")
    panel.port_combo.setCurrentIndex(i)
    panel._refresh_ports()
    assert panel.port_combo.currentData() == "/dev/ttyB"


def test_adapter_flag_preselects_i2c_ft232h(qapp):
    # --adapter is honoured, not ignored: i2c + ft232h selects the FT232H item.
    args = build_parser().parse_args(["--gui", "--transport", "i2c", "--adapter", "ft232h"])
    panel = GdbPanel(args)
    assert panel._transport() == "i2c-ft232h"
    args = build_parser().parse_args(["--gui", "--transport", "uart", "--adapter", "usb-iss"])
    assert GdbPanel(args)._transport() == "uart-usbiss"


def test_worker_opens_i2c_over_ft232h(qapp, monkeypatch):
    import arvern_debug.gui.gdbpanel as gp
    from arvern_debug.target import Target

    seen = {}

    def fake_open_i2c(port, target_addr=0x30, adapter="usb-iss", **kw):
        seen.update(port=port, adapter=adapter)
        return Target.open_mock()

    class _Srv:
        def __init__(self, *a, **k):
            pass

        def serve_forever(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(gp.Target, "open_i2c", staticmethod(fake_open_i2c))
    monkeypatch.setattr(gp, "GdbServer", _Srv)
    w = gp._ServerWorker("", 0, "127.0.0.1", 0, transport="i2c", adapter="ft232h")
    logs = []
    w.log_line.connect(logs.append)
    w.run()
    assert seen == {"port": "", "adapter": "ft232h"}
    assert any("I2C (FT232H)" in line for line in logs)
    assert not any(line.startswith("error") for line in logs)


def test_port_auto_keeps_the_detected_selection(qapp):
    args = build_parser().parse_args(["--gui", "-p", "auto"])
    panel = GdbPanel(args)
    assert panel.port_combo.currentText() != "auto"
    assert panel._selected_port() != "auto"
