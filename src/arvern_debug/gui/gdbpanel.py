# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.gui.gdbpanel
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Mini control GUI for ``arvern-gdbserver`` (the ``--gui`` mode).

A small panel to pick the serial link + GDB listen port, Start/Stop the RSP
server, and watch the log -- the same headless :class:`~arvern_debug.gdbserver.
GdbServer` core the CLI uses, run on a worker thread so the UI stays live.
"""

from __future__ import annotations

import html
import threading

from PySide6.QtCore import QObject, QSettings, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..gdbserver import DEFAULT_PORT, DEFAULT_RTT_PORT, GdbServer, RttServer
from ..ports import describe_port, list_serial_ports
from ..target import Target
from . import theme
from .links import LINKS, combo_port, link_key, link_port, split_link_key
from .threads import THREAD_STOP_MS, keep_until_finished

MOCK_PORT = "mock"


def _fit_combo_popup(combo, pad=44):
    """Widen a combo's drop-down *popup* to fit its widest item. AdjustToContents
    only sizes the closed box; on macOS the popup keeps the box width and the
    checkmark indent then clips the item text. Sizing the view fixes that."""
    fm = combo.fontMetrics()
    w = max((fm.horizontalAdvance(combo.itemText(i)) for i in range(combo.count())),
            default=0)
    combo.view().setMinimumWidth(w + pad)   # pad: checkmark indent + margins + scrollbar


class _ServerWorker(QObject):
    """Opens the link and runs the RSP server on its own thread."""

    log_line = Signal(str)
    trace_line = Signal(str)
    started = Signal()
    stopped = Signal()
    rtt_detached = Signal()       # a detach (sync or background) has completed

    def __init__(self, serial_port, baud, host, tcp_port, trace=False, fast=True,
                 transport="uart", i2c_addr=0x30, i2c_speed="400k",
                 adapter="auto", jtag_freq=1_000_000, memory_map=None,
                 break_baud=300):
        super().__init__()
        self._memory_map = memory_map
        self._break_baud = break_baud
        self._serial_port = serial_port
        self._baud = baud
        self._jtag_freq = jtag_freq
        self._host = host
        self._tcp_port = tcp_port
        self._fast = fast
        self._transport = transport
        self._i2c_addr = i2c_addr
        self._i2c_speed = i2c_speed
        self._adapter = adapter
        self._server = None
        self._rtt = None
        self._target = None
        # attach/detach is driven from the GUI thread: this worker's event loop
        # is blocked inside serve_forever(), so a queued slot would never run
        # (the same reason set_trace uses a threading.Event). Guard the shared
        # _rtt/_target refs instead.
        self._rtt_guard = threading.Lock()
        self._detach_thread = None     # background RTT stop, joined before close
        # Stop can be pressed while run() is still opening the link, before the
        # GdbServer exists to be told: remember it and honour it once it does.
        self._stop_req = threading.Event()
        # threading.Event so the checkbox can flip tracing live from the GUI
        # thread while the server runs on this worker thread.
        self.trace_on = threading.Event()
        if trace:
            self.trace_on.set()

    def _emit_trace(self, line):
        if self.trace_on.is_set():
            self.trace_line.emit(line)

    def set_trace(self, on):
        self.trace_on.set() if on else self.trace_on.clear()

    @Slot()
    def run(self):
        target = None
        try:
            if self._serial_port == MOCK_PORT:
                target = Target.open_mock()
                self.log_line.emit("connected to in-process mock DTM")
            elif self._transport == "i2c":
                i2c_adapter = (self._adapter if self._adapter in ("usb-iss", "ft232h")
                               else "usb-iss")
                target = Target.open_i2c(self._serial_port, target_addr=self._i2c_addr,
                                         adapter=i2c_adapter, speed=self._i2c_speed,
                                         log=self.log_line.emit)
                where = ("FT232H" if i2c_adapter == "ft232h"
                         else f"USB-ISS on {self._serial_port}")
                self.log_line.emit(f"connected: I2C ({where}), "
                                   f"target 0x{self._i2c_addr:02x} @ {self._i2c_speed}Hz")
            elif self._transport == "jtag":
                # JTAG is libusb MPSSE: an ftdi:// URL in the port, else the first
                # FT232H. pipeline=False: the interactive gdbserver must use the
                # per-op path (batching is only safe for controlled bulk transfers).
                target = Target.open_jtag(url=self._serial_port or None,
                                          frequency=self._jtag_freq,
                                          pipeline=False, log=self.log_line.emit)
                self.log_line.emit(f"connected: JTAG (FT232H) @ "
                                   f"{self._jtag_freq/1e6:g} MHz TCK")
            else:
                target = Target.open_uart(self._serial_port, baud=self._baud,
                                          break_baud=self._break_baud,
                                          fast=("auto" if self._fast else "off"),
                                          adapter=self._adapter,
                                          log=self.log_line.emit)
                desc = "UART via USB-ISS" if self._adapter == "usb-iss" else "UART"
                self.log_line.emit(f"connected: {desc} on {self._serial_port} @ {self._baud} baud")
            self._server = GdbServer(target, self._host, self._tcp_port,
                                     log=self.log_line.emit, trace=self._emit_trace,
                                     memory_map=self._memory_map)
            with self._rtt_guard:
                self._target = target
            # NO auto-attach here. Headless (`--rtt-port`) starts RTT itself
            # because there is nobody to press a button; in the GUI there is, so
            # --rtt-port only pre-fills the field and Attach stays deliberate.
            # Auto-attaching also made a remembered port silently mean "always
            # on", since the field is persisted between launches.
            self.started.emit()
            # A stop that arrived while connecting found no server to stop. One
            # arriving after this check sees self._server and stops it directly.
            if not self._stop_req.is_set():
                self._server.serve_forever()
        except Exception as exc:  # noqa: BLE001 - surface, never crash the thread
            self.log_line.emit(f"error: {exc}")
        finally:
            # Stop the RTT poller first: it must not wake to a closed transport.
            self.detach_rtt()
            with self._rtt_guard:
                dt = self._detach_thread
            if dt is not None:
                dt.join()                        # a GUI-started detach still running
            with self._rtt_guard:
                self._target = None
            if target is not None:
                try:
                    target.close()
                except Exception:  # noqa: BLE001
                    pass
            self.stopped.emit()

    def attach_rtt(self, port: int, addr=None, poll_ms: int = 50,
                   host: str = "localhost") -> bool:
        """Start the RTT server on ``host:port``. Safe to call from the GUI thread.

        ``host`` is the RTT bind address, independent of the GDB listen host:
        exposing GDB on the network must not silently expose the console too."""
        with self._rtt_guard:
            if self._rtt is not None:
                return True                      # already attached
            if self._target is None:
                self.log_line.emit("RTT: not connected")
                return False
            try:
                rtt = RttServer(self._target, host=host, port=port,
                                cb_addr=addr, log=self.log_line.emit,
                                poll_s=max(poll_ms, 1) / 1000.0)
                rtt.start()
            except OSError as exc:               # port in use, bad address ...
                self.log_line.emit(f"RTT: cannot listen on {port}: {exc}")
                return False
            self._rtt = rtt
            return True

    def detach_rtt(self) -> None:
        """Stop the RTT server, blocking until its poller has exited."""
        with self._rtt_guard:
            rtt, self._rtt = self._rtt, None
        if rtt is not None:
            self._stop_rtt(rtt)

    def detach_rtt_async(self) -> None:
        """Stop the RTT server off the calling (GUI) thread.

        ``RttServer.stop()`` joins its poller, which can sit waiting on the
        target lock behind a long GDB packet -- seconds of frozen window if done
        on the GUI thread. Completion is reported via ``rtt_detached``.
        """
        with self._rtt_guard:
            rtt, self._rtt = self._rtt, None
            if rtt is not None:
                # Started under the lock: run()'s teardown reads _detach_thread
                # under it too, so it never sees an assigned-but-unstarted thread.
                t = threading.Thread(target=self._stop_rtt, args=(rtt,),
                                     name="rtt-detach", daemon=True)
                t.start()
                self._detach_thread = t
        if rtt is None:
            self.rtt_detached.emit()

    def _stop_rtt(self, rtt) -> None:
        try:
            rtt.stop()                           # joins its poller thread
        except Exception:  # noqa: BLE001
            pass
        self.log_line.emit("RTT: detached")
        self.rtt_detached.emit()

    @property
    def rtt_attached(self) -> bool:
        with self._rtt_guard:
            return self._rtt is not None

    def stop(self):
        """Ask the server to stop (any thread, any time -- even mid-connect)."""
        self._stop_req.set()
        if self._server is not None:
            self._server.stop()


class GdbPanel(QMainWindow):
    def __init__(self, args=None):
        super().__init__()
        self.setWindowTitle(f"aRVern gdbserver {__version__}")
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(theme.stylesheet())
            app.setFont(theme.mono_font(12))
        self.setWindowIcon(theme.logo_icon())

        self._thread = None
        self._worker = None
        self._rtt_host = "localhost"   # RTT bind host (--rtt-port HOST:PORT)
        self._memory_map = None        # --memory-map regions (no field; CLI only)
        self._break_baud = 300         # --break-baud (no field; CLI only)
        self._settings = QSettings("aRVern", "gdbserver")

        root = QWidget()
        col = QVBoxLayout(root)
        col.addWidget(self._build_header())
        col.addWidget(self._build_config())
        col.addWidget(self._build_log(), stretch=1)
        self.setCentralWidget(root)

        self._refresh_ports()
        self._load_settings()       # restore last-used port/baud/listen/trace
        self._apply_args(args)      # explicit CLI args override the saved values
        self._set_running(False)

    # -- persisted settings ----------------------------------------------------
    def _load_settings(self):
        s = self._settings
        # Default baud 500000: the aRVern reference boards' known-good rate (the
        # apps' Makefile default). The DTM auto-baud can miss a cold 115200 lock.
        self.baud_combo.setEditText(str(s.value("baud", "500000")))
        listen = s.value("listen")
        if listen:
            self.listen_edit.setText(str(listen))
        rtt_port = self._settings.value("rtt_port")
        if rtt_port is not None:
            self.rtt_edit.setText(str(rtt_port))
        rtt_addr = self._settings.value("rtt_addr")
        if rtt_addr is not None:
            self.rtt_addr_edit.setText(str(rtt_addr))
        rtt_poll = self._settings.value("rtt_poll")
        if rtt_poll is not None:
            self.rtt_poll_spin.setValue(int(rtt_poll))
        self.trace_cb.setChecked(s.value("trace", False, type=bool))
        self.fast_cb.setChecked(s.value("fast", True, type=bool))
        i = self.transport_combo.findData(s.value("transport", "uart"))
        if i >= 0:
            self.transport_combo.setCurrentIndex(i)
        addr = s.value("i2c_addr")
        if addr:
            self.i2c_addr_edit.setText(str(addr))
        self.i2c_speed_combo.setCurrentText(str(s.value("i2c_speed", "400k")))
        jf = s.value("jtag_freq")
        if jf:
            k = self.jtag_freq_combo.findData(int(jf))
            if k >= 0:
                self.jtag_freq_combo.setCurrentIndex(k)
        self._on_transport_changed()          # apply the restored transport's visibility
        port = s.value("port")
        if port:
            i = self.port_combo.findData(port)
            if i >= 0:
                self.port_combo.setCurrentIndex(i)

    def _save_settings(self):
        s = self._settings
        s.setValue("baud", self.baud_combo.currentText())
        s.setValue("listen", self.listen_edit.text())
        s.setValue("rtt_port", self.rtt_edit.text())
        s.setValue("rtt_addr", self.rtt_addr_edit.text())
        s.setValue("rtt_poll", self.rtt_poll_spin.value())
        s.setValue("trace", self.trace_cb.isChecked())
        s.setValue("fast", self.fast_cb.isChecked())
        s.setValue("port", self.port_combo.currentData())
        s.setValue("transport", self._transport())
        s.setValue("i2c_addr", self.i2c_addr_edit.text())
        s.setValue("i2c_speed", self.i2c_speed_combo.currentText())
        s.setValue("jtag_freq", self.jtag_freq_combo.currentData())

    # -- layout ---------------------------------------------------------------
    def _build_header(self) -> QWidget:
        w = QWidget()
        row = QHBoxLayout(w)
        row.setContentsMargins(4, 2, 4, 2)
        logo = QLabel()
        logo.setPixmap(theme.logo_pixmap(38))
        title = QLabel(
            f"aRVern <span style='color:{theme.ACCENT}'>gdbserver</span>"
            f" <span style='color:{theme.MUTED}; font-size:12px; font-weight:400'>"
            f"v{__version__}</span>")
        title.setStyleSheet("font-size: 19px; font-weight: 700;")
        sub = QLabel("GDB / IDE bridge over the aRVern debug link (UART / I2C / JTAG)")
        sub.setStyleSheet(f"color: {theme.MUTED};")
        text = QVBoxLayout()
        text.setSpacing(0)
        text.addWidget(title)
        text.addWidget(sub)
        row.addWidget(logo)
        row.addSpacing(8)
        row.addLayout(text)
        row.addStretch(1)
        self.state_dot = QLabel()
        self._set_dot(theme.MUTED)
        self.state_lbl = QLabel("stopped")
        self.state_lbl.setStyleSheet(f"color: {theme.MUTED};")
        row.addWidget(self.state_dot)
        row.addWidget(self.state_lbl)
        return w

    def _build_config(self) -> QGroupBox:
        box = QGroupBox("Server")
        outer = QVBoxLayout(box)
        outer.setSpacing(6)
        link_row = QHBoxLayout()      # transport + port + link-specific options
        srv_row = QHBoxLayout()       # listen address + run controls
        # RTT gets its own row: it is a separate service with its own lifecycle
        # (attach/detach independently of the GDB session), and folding it into
        # the server row pushed the window past 1000px just to fit one line.
        rtt_row = QHBoxLayout()
        outer.addLayout(link_row)
        outer.addLayout(srv_row)
        outer.addLayout(rtt_row)
        # Link picker: one item per (transport, adapter) pair -- see gui.links.
        self.transport_combo = QComboBox()
        for label, key, _transport, _adapter in LINKS:
            self.transport_combo.addItem(label, key)
        self.transport_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        _fit_combo_popup(self.transport_combo)
        self.transport_combo.setToolTip("DTM transport -- must match the build's "
                                        "DTM_TYPE (JTAG=0, UART=1, I2C=2)")
        self.transport_combo.currentIndexChanged.connect(self._on_transport_changed)
        self.port_combo = QComboBox()
        self.port_combo.setEditable(True)
        self.port_combo.setMinimumWidth(240)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self._refresh_ports)
        # -- UART-specific widgets (hidden in I2C mode) --
        self.baud_lbl = QLabel("Baud")
        self.baud_combo = QComboBox()
        self.baud_combo.setEditable(True)
        self.baud_combo.addItems(["115200", "230400", "460800", "500000",
                                  "921600", "1000000"])
        self.baud_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        _fit_combo_popup(self.baud_combo)
        self.fast_cb = QCheckBox("Fast")
        self.fast_cb.setToolTip("FTDI fast mode: drive the chip over libusb at "
                                "~1ms latency (needs the 'ftdi' extra). Falls "
                                "back to the standard driver if unavailable.")
        self.fast_cb.setChecked(True)
        # -- I2C-specific widgets (hidden in UART mode) --
        self.i2c_addr_lbl = QLabel("I2C addr")
        self.i2c_addr_edit = QLineEdit("0x30")
        self.i2c_addr_edit.setMaximumWidth(72)
        self.i2c_addr_edit.setToolTip("DTM 7-bit I2C target address (I2C_ADDR "
                                      "on arv_dtm; default 0x30)")
        self.i2c_speed_lbl = QLabel("Speed")
        self.i2c_speed_combo = QComboBox()
        self.i2c_speed_combo.addItems(["100k", "400k", "1000k"])
        self.i2c_speed_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        _fit_combo_popup(self.i2c_speed_combo)
        self.i2c_speed_combo.setToolTip("I2C SCL bus clock (higher = faster)")
        # -- JTAG-specific widgets --
        self.jtag_freq_lbl = QLabel("TCK")
        self.jtag_freq_combo = QComboBox()
        for _mhz in (1, 3, 6, 10, 15, 30):
            self.jtag_freq_combo.addItem(f"{_mhz} MHz", _mhz * 1_000_000)
        self.jtag_freq_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        _fit_combo_popup(self.jtag_freq_combo)
        self.jtag_freq_combo.setToolTip("JTAG TCK frequency (FT232H MPSSE)")
        self._uart_widgets = (self.baud_lbl, self.baud_combo, self.fast_cb)
        self._i2c_widgets = (self.i2c_addr_lbl, self.i2c_addr_edit,
                             self.i2c_speed_lbl, self.i2c_speed_combo)
        self._jtag_widgets = (self.jtag_freq_lbl, self.jtag_freq_combo)
        # -- shared --
        self.listen_edit = QLineEdit(f"localhost:{DEFAULT_PORT}")
        self.listen_edit.setMinimumWidth(160)
        # RTT terminal port. Empty/0 = off, which is the default: it costs a
        # thread and a socket and only helps firmware built against SEGGER RTT.
        self.rtt_edit = QLineEdit("")
        self.rtt_edit.setPlaceholderText(str(DEFAULT_RTT_PORT))
        # Fixed, not just capped: with only a maximum the layout squeezed these
        # to ~28px on a narrow window, too small to read a port number in.
        self.rtt_edit.setFixedWidth(
            self.rtt_edit.fontMetrics().horizontalAdvance("65535") + 22)
        self.rtt_edit.setToolTip(
            f"Also serve SEGGER RTT channel 0 on this TCP port (default {DEFAULT_RTT_PORT}).\n"
            "Lets a terminal read the firmware's printf while GDB holds the\n"
            "adapter -- otherwise nothing else can reach the board during a\n"
            f"debug session.  Connect with:  nc localhost {DEFAULT_RTT_PORT}")
        self.rtt_addr_edit = QLineEdit("")
        self.rtt_addr_edit.setPlaceholderText("scan")
        self.rtt_addr_edit.setFixedWidth(
            self.rtt_addr_edit.fontMetrics().horizontalAdvance("0x80000000") + 22)
        self.rtt_addr_edit.setToolTip(
            "RTT control-block address. Leave empty to scan SRAM for it.\n"
            "The server has no ELF to read _SEGGER_RTT from, and the address\n"
            "moves with build options -- an -O0 build can push it past the\n"
            "start of SRAM -- so scanning is the safe default.")
        self.rtt_poll_spin = QSpinBox()
        self.rtt_poll_spin.setRange(1, 2000)
        self.rtt_poll_spin.setSingleStep(10)
        self.rtt_poll_spin.setValue(100)
        self.rtt_poll_spin.setSuffix(" ms")
        self.rtt_poll_spin.setToolTip(
            "How often the ring buffer is drained.\n"
            "Channel 0 is NO_BLOCK_SKIP: if it fills between polls the TARGET\n"
            "drops the text rather than stalling, so polling too slowly loses\n"
            "output. Lower this for a chatty target, raise it to spend less\n"
            "bus time competing with GDB.")
        self.rtt_btn = QPushButton("Attach RTT")
        self.rtt_btn.setEnabled(False)          # needs a running server
        self.rtt_btn.setToolTip(
            "Start/stop the RTT terminal without restarting the GDB server,\n"
            "so the port or address can be changed mid-session.")
        self.rtt_btn.clicked.connect(self._on_rtt_clicked)
        self.rtt_hint_lbl = QLabel("")
        self.rtt_hint_lbl.setStyleSheet(f"color: {theme.MUTED};")
        self.trace_cb = QCheckBox("Trace RSP")
        self.trace_cb.setToolTip("Print the GDB ↔ server packet traffic in "
                                 "the log (toggles live)")
        self.trace_cb.toggled.connect(self._on_trace_toggled)
        self.start_btn = QPushButton("  Start")
        self.start_btn.setProperty("go", True)          # green: the safe action
        self.start_btn.setIcon(theme.run_icons()["resume"])
        self.start_btn.setToolTip("Open the link and start serving GDB")
        self.start_btn.clicked.connect(self._on_start)
        self.stop_btn = QPushButton("  Stop")
        self.stop_btn.setProperty("danger", True)       # red: drops the session
        self.stop_btn.setIcon(theme.run_icons()["halt"])
        self.stop_btn.setToolTip("Stop the server and close the link")
        self.stop_btn.clicked.connect(self._on_stop)
        # Row 1: the link (transport / port / link-specific knobs).
        link_row.addWidget(QLabel("Link"))
        link_row.addWidget(self.transport_combo)
        link_row.addSpacing(8)
        link_row.addWidget(QLabel("Port"))
        link_row.addWidget(self.port_combo, stretch=1)
        link_row.addWidget(self.refresh_btn)
        link_row.addSpacing(8)
        link_row.addWidget(self.baud_lbl)
        link_row.addWidget(self.baud_combo)
        link_row.addWidget(self.fast_cb)
        link_row.addWidget(self.i2c_addr_lbl)
        link_row.addWidget(self.i2c_addr_edit)
        link_row.addWidget(self.i2c_speed_lbl)
        link_row.addWidget(self.i2c_speed_combo)
        link_row.addWidget(self.jtag_freq_lbl)
        link_row.addWidget(self.jtag_freq_combo)
        # Row 2: the server (listen address + run controls).
        srv_row.addWidget(QLabel("Listen"))
        srv_row.addWidget(self.listen_edit)
        srv_row.addWidget(self.trace_cb)
        srv_row.addStretch(1)
        srv_row.addWidget(self.start_btn)
        srv_row.addWidget(self.stop_btn)

        rtt_row.addWidget(QLabel("RTT"))
        rtt_row.addWidget(QLabel("port"))
        rtt_row.addWidget(self.rtt_edit)
        rtt_row.addSpacing(8)
        rtt_row.addWidget(QLabel("addr"))
        rtt_row.addWidget(self.rtt_addr_edit)
        rtt_row.addSpacing(8)
        rtt_row.addWidget(QLabel("poll"))
        rtt_row.addWidget(self.rtt_poll_spin)
        rtt_row.addSpacing(8)
        rtt_row.addWidget(self.rtt_btn)
        rtt_row.addWidget(self.rtt_hint_lbl)
        rtt_row.addStretch(1)
        self._on_transport_changed()          # set initial visibility
        return box

    def _transport(self) -> str:
        return self.transport_combo.currentData() or "uart"

    def _on_transport_changed(self, *_):
        transport, _adapter = split_link_key(self._transport())
        for w in self._uart_widgets:
            w.setVisible(transport == "uart")              # baud is UART-only
        for w in self._i2c_widgets:
            w.setVisible(transport == "i2c")
        for w in self._jtag_widgets:
            w.setVisible(transport == "jtag")              # TCK rate (no port/baud)

    def _build_log(self) -> QGroupBox:
        box = QGroupBox("Log")
        col = QVBoxLayout(box)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(1000)
        col.addWidget(self.log_view)
        btns = QHBoxLayout()
        btns.addStretch(1)
        self.copy_btn = QPushButton("Copy")
        self.copy_btn.setToolTip("Copy the whole log to the clipboard")
        self.copy_btn.clicked.connect(self._copy_log)
        self.clear_btn = QPushButton("Clear")
        self.clear_btn.setToolTip("Clear the log")
        self.clear_btn.clicked.connect(self.log_view.clear)
        btns.addWidget(self.copy_btn)
        btns.addWidget(self.clear_btn)
        col.addLayout(btns)
        return box

    def _copy_log(self):
        app = QApplication.instance()
        if app is not None:
            app.clipboard().setText(self.log_view.toPlainText())

    # -- helpers --------------------------------------------------------------
    def _set_dot(self, color: str):
        self.state_dot.setPixmap(theme.dot_icon(color).pixmap(12, 12))

    def _refresh_ports(self):
        prev = self.port_combo.currentData()
        self.port_combo.clear()
        real = list_serial_ports(usb_only=True)
        for p in real:
            self.port_combo.addItem(describe_port(p), p.device)
        self.port_combo.addItem("mock (no hardware)", MOCK_PORT)
        # Selection priority: keep a still-present REAL port the user had chosen;
        # otherwise, if a real port is now available (e.g. a dongle was just
        # plugged in and Refresh clicked), select it instead of stubbornly
        # re-selecting 'mock'; else fall back to 'mock'. This is what makes
        # "attach dongle -> Refresh" actually pick up the new device.
        idx = self.port_combo.findData(prev)
        if idx >= 0 and prev not in (None, MOCK_PORT):
            self.port_combo.setCurrentIndex(idx)                 # keep real selection
        elif real:
            self.port_combo.setCurrentIndex(0)                   # first real port
        else:
            self.port_combo.setCurrentIndex(self.port_combo.findData(MOCK_PORT))

    def _selected_port(self):
        return combo_port(self.port_combo)

    def _apply_args(self, args):
        if args is None:
            return
        if getattr(args, "serial_port", None) not in (None, "", "auto"):
            i = self.port_combo.findData(args.serial_port)
            self.port_combo.setCurrentIndex(i) if i >= 0 else \
                self.port_combo.setEditText(args.serial_port)
        if getattr(args, "baud", None):
            self.baud_combo.setEditText(str(args.baud))
        if getattr(args, "listen", None):
            self.listen_edit.setText(args.listen)
        if getattr(args, "slow", False):
            self.fast_cb.setChecked(False)   # --slow forces standard driver
        tr = link_key(getattr(args, "transport", None), getattr(args, "adapter", None))
        if tr:
            i = self.transport_combo.findData(tr)
            if i >= 0:
                self.transport_combo.setCurrentIndex(i)
        if getattr(args, "i2c_addr", None) is not None:
            self.i2c_addr_edit.setText(f"0x{args.i2c_addr:02x}")
        if getattr(args, "i2c_speed", None):
            self.i2c_speed_combo.setCurrentText(args.i2c_speed)
        # --rtt-port / --rtt-addr prefill the fields rather than bypassing them,
        # so what the server does is always what the panel shows -- and both stay
        # editable once it is up.
        if getattr(args, "rtt_port", 0):
            self.rtt_edit.setText(str(args.rtt_port))
        if getattr(args, "rtt_host", None):
            self._rtt_host = args.rtt_host
        # --memory-map has no field: it describes the SoC, not a session, so it
        # is taken from the command line as given and applies to every Start.
        self._memory_map = getattr(args, "memory_map", None)
        self._break_baud = getattr(args, "break_baud", None) or 300
        if getattr(args, "rtt_addr", None) is not None:
            self.rtt_addr_edit.setText(f"0x{args.rtt_addr:08x}")
        if getattr(args, "rtt_poll", None):
            self.rtt_poll_spin.setValue(int(args.rtt_poll))

    def _log(self, msg: str):
        self.log_view.appendHtml(
            f'<span style="color:{theme.log_color(msg)}">{html.escape(msg)}</span>')
        low = msg.lower()
        if "listening" in low:
            self._set_dot(theme.AMBER)
            self.state_lbl.setText("listening for GDB")
        elif "connection from" in low:
            self._set_dot(theme.GREEN)
            self.state_lbl.setText("GDB connected")
        elif "disconnected" in low:
            self._set_dot(theme.AMBER)
            self.state_lbl.setText("listening for GDB")

    def _trace_log(self, line: str):
        # rx (from GDB) in blue, tx (to GDB) muted; monospace preserves arrows.
        color = theme.ACCENT2 if line.startswith("<==") else theme.MUTED
        self.log_view.appendHtml(
            f'<span style="color:{color}">{html.escape(line)}</span>')

    def _on_trace_toggled(self, on: bool):
        if self._worker is not None:
            self._worker.set_trace(on)

    def _set_running(self, running: bool):
        self.start_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        for w in (self.transport_combo, self.port_combo, self.baud_combo,
                  self.listen_edit, self.refresh_btn, self.fast_cb,
                  self.i2c_addr_edit, self.i2c_speed_combo):
            w.setEnabled(not running)
        # The RTT fields are deliberately NOT in that list: the whole point of
        # the Attach button is retargeting the terminal without bouncing the GDB
        # session. They lock only while actually attached (see _set_rtt_ui).
        self.rtt_btn.setEnabled(running)
        if not running:
            self._set_rtt_ui(False)
        if not running:
            self._set_dot(theme.MUTED)
            self.state_lbl.setText("stopped")

    # -- start / stop ---------------------------------------------------------
    def _on_start(self):
        host, _, port = self.listen_edit.text().partition(":")
        # The picker key folds the host adapter in (e.g. "uart-usbiss" is UART
        # over a USB-ISS in serial mode, "i2c-ft232h" I2C over an FT232H).
        key = self._transport()
        transport, adapter = split_link_key(key)
        try:
            tcp_port = int(port or DEFAULT_PORT)
            baud = int(self.baud_combo.currentText()) if transport == "uart" else 0
            i2c_addr = int(self.i2c_addr_edit.text(), 0) if transport == "i2c" else 0x30
        except ValueError:
            self._log("error: baud / listen port / I2C addr must be integers")
            return
        self._save_settings()       # remember what worked for next launch
        self._set_running(True)
        self._thread = QThread(self)
        self._worker = _ServerWorker(link_port(key, self._selected_port()), baud,
                                     host or "localhost", tcp_port,
                                     trace=self.trace_cb.isChecked(),
                                     fast=self.fast_cb.isChecked(),
                                     transport=transport, i2c_addr=i2c_addr,
                                     i2c_speed=self.i2c_speed_combo.currentText(),
                                     adapter=adapter,
                                     jtag_freq=int(self.jtag_freq_combo.currentData() or 1_000_000),
                                     memory_map=self._memory_map,
                                     break_baud=self._break_baud)
        self._worker.moveToThread(self._thread)
        self._wire_worker()

        self._thread.started.connect(self._worker.run)
        self._thread.start()

    def _set_rtt_ui(self, attached: bool) -> None:
        self.rtt_btn.setText("Detach RTT" if attached else "Attach RTT")
        self.rtt_edit.setEnabled(not attached)
        self.rtt_addr_edit.setEnabled(not attached)
        self.rtt_poll_spin.setEnabled(not attached)
        # Kept short on purpose: the startup width is derived from sizeHint, so a
        # chatty label here widens the whole window for no benefit.
        port = self.rtt_edit.text().strip()
        self.rtt_hint_lbl.setText(
            f"nc {self._rtt_host} {port}" if attached else "firmware printf, no halt")

    def _wire_worker(self):
        """Connect the worker's signals to this panel.

        Every target here MUST be a bound method of this QObject, never a
        lambda. These signals are emitted from the worker thread; a lambda has
        no receiver QObject for Qt to take thread affinity from, so it runs as a
        DIRECT connection in the *emitting* thread. Updating widgets from there
        aborted the process with SIGTRAP on macOS. Bound methods are queued onto
        the GUI thread instead.
        """
        self._worker.log_line.connect(self._log)
        self._worker.trace_line.connect(self._trace_log)
        self._worker.stopped.connect(self._on_worker_stopped)
        self._worker.rtt_detached.connect(self._on_rtt_detached)
        # The worker may auto-attach RTT (a port was set before Start), which
        # happens on its thread -- sync the button once it reports ready.
        self._worker.started.connect(self._on_worker_started)

    def _on_worker_started(self):
        """Runs on the GUI thread (queued from the worker's `started`)."""
        self._set_rtt_ui(self._worker is not None and self._worker.rtt_attached)

    def _on_rtt_clicked(self):
        if self._worker is None:
            return
        if self._worker.rtt_attached:
            # Off the GUI thread (the stop can wait on the target lock); the
            # button stays disabled until rtt_detached confirms.
            self.rtt_btn.setEnabled(False)
            self._worker.detach_rtt_async()
            return
        try:
            port = int(self.rtt_edit.text() or 0)
            addr = int(self.rtt_addr_edit.text(), 0) if self.rtt_addr_edit.text().strip() else None
        except ValueError:
            self._log("error: RTT port / address must be integers")
            return
        if not port:
            # Blank means "not configured", not "user error". Fall back to the
            # conventional RTT port and write it into the field, so the value in
            # use is visible and gets persisted. The service still never starts
            # unless asked -- pressing Attach IS the ask.
            port = DEFAULT_RTT_PORT
            self.rtt_edit.setText(str(port))
        if self._worker.attach_rtt(port, addr, self.rtt_poll_spin.value(),
                                   host=self._rtt_host):
            self._set_rtt_ui(True)

    @Slot()
    def _on_rtt_detached(self):
        """Runs on the GUI thread (queued from the worker's `rtt_detached`)."""
        self._set_rtt_ui(False)
        self.rtt_btn.setEnabled(self._worker is not None)

    def _on_stop(self):
        if self._worker is not None:
            self._log("stopping …")
            self._worker.stop()

    @Slot()
    def _on_worker_stopped(self):
        # run() has returned (stopped is its last act), so the thread's loop
        # exits at once on quit(). Still never let a running QThread be
        # destroyed (Qt aborts the process): past the bound, keep it alive.
        thread = self._thread
        if thread is not None:
            thread.quit()
            if thread.wait(THREAD_STOP_MS):
                thread.deleteLater()
            else:
                keep_until_finished(thread, self._worker)
        self._thread = None
        self._worker = None
        self._set_running(False)

    def closeEvent(self, event):
        self._save_settings()
        worker, thread = self._worker, self._thread
        if worker is not None:
            worker.stop()                        # also ends an active GDB session
        if thread is not None:
            # run() blocks the thread's event loop, so quit() only lands once it
            # returns -- after closing the link. Wait for that, bounded; past the
            # bound keep the thread alive rather than destroy it while running.
            thread.quit()
            if not thread.wait(THREAD_STOP_MS):
                keep_until_finished(thread, worker)
        super().closeEvent(event)


def run_gui(args=None) -> int:
    app = QApplication.instance() or QApplication([])
    panel = GdbPanel(args)
    # Open at the layout's own preferred size, not a hardcoded guess: the server
    # row has grown (RTT port, address, Attach) and a fixed 760 left the port
    # picker and both RTT fields visibly squeezed. sizeHint() is what the widgets
    # actually want, and it tracks any future row without another magic number.
    hint = panel.sizeHint()
    panel.resize(max(hint.width(), 760), max(hint.height(), 460))
    panel.show()
    return app.exec()
