# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.gui.mainwindow
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Main window: connection, run control, register view, and log.

Owns the worker thread and the :class:`~arvern_debug.gui.controller.DebugController`
moved onto it. Actions leave the UI as queued signals into the controller; the
controller's result signals drive every widget update. The window itself does no
serial I/O, so it never blocks.
"""

from __future__ import annotations

import logging
import platform
import time

import os

from PySide6.QtCore import QMetaObject, Qt, QSettings, QThread, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QIcon,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..csr import (CSR_SECTIONS, CSRS, READ_ONLY_CSRS, csr_in_build, id_text,
                   misa_fields, mimpid_fields, marv_cfg_fields)
from ..csr import decode as csr_decode
from ..disasm import DisasmUnavailable, disassemble, disassemble_elf
from ..ports import describe_port, list_serial_ports
from ..source import SourceMap
from ..symbols import SymbolTable, VariableTable
from .. import __version__
from . import theme
from .controller import MOCK_PORT, DebugController
from .links import LIBUSB_KEYS, LINKS, combo_port, link_port, split_link_key
from .threads import THREAD_STOP_MS, keep_until_finished

_BAUDS = ["9600", "57600", "115200", "230400", "460800", "921600", "1000000"]


def _fit_combo_popup(combo, pad=44):
    """Widen a combo's drop-down *popup* to fit its widest item. AdjustToContents
    only sizes the closed box; on macOS the popup keeps the box width and the
    checkmark indent then clips the item text. Sizing the view fixes that."""
    fm = combo.fontMetrics()
    w = max((fm.horizontalAdvance(combo.itemText(i)) for i in range(combo.count())),
            default=0)
    combo.view().setMinimumWidth(w + pad)   # pad: checkmark indent + margins + scrollbar


_GPRS = 32  # x0..x31
# Register-table display order: pc FIRST, then x0..x31. Row of x<N> is N+1, pc is 0.
_REG_ROWS = ("pc",) + tuple(f"x{i}" for i in range(_GPRS))
_CODE_WINDOW = 128  # bytes of code read around pc for the disassembly view
_PC_COLOR = theme.C_PC             # highlight for the current-pc line
_PC_FG = theme.C_PC_FG             # text on the pc highlight
_SRC_COLOR = theme.C_SRC           # C source header lines in the C&Assembler view
_SYM_COLOR = theme.C_SYM           # function-label lines in the disassembly
_CHANGED_COLOR = theme.C_CHANGED   # register values that changed since last halt
_CHANGED_ALT = theme.C_CHANGED2    # alternate shade, so a fast value pulses
_WP_FADE_S = 1.2                   # how long a changed live value stays lit


def _dot_icon(color: QColor) -> QIcon:
    """A small filled-circle icon (breakpoint marker)."""
    pm = QPixmap(12, 12)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(color)
    p.setPen(Qt.NoPen)
    p.drawEllipse(2, 2, 8, 8)
    p.end()
    return QIcon(pm)

# RISC-V integer-register ABI names (x0..x31), shown beside the numeric names.
_ABI = (
    "zero", "ra", "sp", "gp", "tp", "t0", "t1", "t2",
    "s0", "s1", "a0", "a1", "a2", "a3", "a4", "a5",
    "a6", "a7", "s2", "s3", "s4", "s5", "s6", "s7",
    "s8", "s9", "s10", "s11", "t3", "t4", "t5", "t6",
)


def _parse_hex_bytes(text: str):
    """Parse ``"deadbeef"`` or ``"de ad be ef"`` into bytes; ``None`` if invalid."""
    s = text.strip().replace("0x", "").replace(" ", "").replace("_", "")
    if not s:
        return b""
    if len(s) % 2:
        return None
    try:
        return bytes.fromhex(s)
    except ValueError:
        return None


def _hexdump(addr: int, data: bytes, width: int = 1) -> str:
    """Classic ``offset  hex...  ascii`` dump, 16 bytes per line.

    ``width`` is the display word size in bytes (1, 2 or 4). Multi-byte words are
    grouped little-endian (RISC-V byte order), so a word reads the way the core
    sees it. The ASCII column is unaffected by grouping.
    """
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off:off + 16]
        cells = []
        for i in range(0, 16, width):
            word = chunk[i:i + width]
            if word:
                val = int.from_bytes(word, "little")
                cells.append(f"{val:0{len(word) * 2}x}")
        hexs = " ".join(cells)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{addr + off:08x}  {hexs:<47}  {asc}")
    return "\n".join(lines)


_SCALAR_SIZES = (1, 2, 4, 8)


def _fmt_var_value(size: int, value) -> str:
    """Render an ELF variable's value for the memory-view table.

    Scalars (size 1/2/4/8) show as a fixed-width little-endian hex word; a
    zero-size symbol has nothing to read; aggregates (arrays/structs, size > 8)
    just show their byte count -- double-click hexdumps the bytes instead of
    cramming a giant int into the cell.
    """
    if size == 0:
        return "—"                       # em dash: nothing to read
    if size in _SCALAR_SIZES:
        return "n/a" if value is None else f"0x{value:0{size * 2}x}"
    return f"{size} B"                         # aggregate -- inspect via hexdump


def _esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _val_html(v: str) -> str:
    """Render a field value, turning yes/no into coloured ✓/✗ (incl. a/b/c combos)."""
    parts = [p.strip() for p in v.split("/")]
    out = []
    for p in parts:
        if p == "yes":
            out.append('<span style="color:#22c55e;">&#10003;</span>')
        elif p == "no":
            out.append('<span style="color:#9ca3af;">&#10007;</span>')
        else:
            out.append(_esc(p))
    return " / ".join(out)


def _id_fields(info: dict) -> list:
    """The "IDs & debug" rows; the JTAG IDCODE only when the link is JTAG."""
    rows = [
        ("Vendor (mvendorid)", id_text("mvendorid", info.get("mvendorid"))),
        ("Arch (marchid)", id_text("marchid", info.get("marchid"))),
        ("Hart (mhartid)", "n/a" if info.get("mhartid") is None
                           else f"0x{info['mhartid']:08x}"),
    ]
    if info.get("idcode") is not None:
        rows.append(("JTAG IDCODE", id_text("idcode", info["idcode"])))
    rows += [
        ("DM version", f"{info.get('dm_version', '?')} (RISC-V Debug 1.0)"),
        ("HW breakpoints", f"{info.get('triggers', 0)} Sdtrig trigger(s)"),
    ]
    return rows


def _coreinfo_text(info: dict, env: list | None = None) -> str:
    """The core-info dialog as plain text, for pasting into a bug report.

    Deliberately not a copy of the rendered HTML: no markup, ``yes``/``no`` kept
    as words rather than the ✓/✗ glyphs (which paste badly and are ambiguous in
    a monospace terminal), and the raw CSR values always shown alongside the
    decoded fields -- the raw value is what someone debugging a decode mismatch
    actually needs. Fed from the same ``*_fields`` helpers as the HTML, so the
    two cannot drift.
    """
    def hx(v):
        return "n/a" if v is None else f"0x{v:08x}"

    misa = info.get("misa")
    isa_short = (csr_decode(0x301, misa) if misa else "") or "unknown"
    out = [f"aRVern core info -- {isa_short}"]
    out += env or []

    def section(title, sub, fields):
        out.append("")
        out.append(f"{title}{f'  ({sub})' if sub else ''}")
        width = max((len(label) for label, _ in fields), default=0)
        for label, val in fields:
            out.append(f"  {label.ljust(width)}  {val}")

    section("ISA", f"misa = {hx(misa)}", misa_fields(misa))
    section("Implementation", f"mimpid = {hx(info.get('mimpid'))}",
            mimpid_fields(info.get("mimpid")))
    section("Build config", f"marv_cfg = {hx(info.get('marv_cfg'))}",
            marv_cfg_fields(info.get("marv_cfg")))
    section("IDs & debug", "", _id_fields(info))
    return "\n".join(out) + "\n"


def _coreinfo_html(info: dict) -> str:
    """A styled HTML rendering of the core-info dialog."""
    def hx(v):
        return "n/a" if v is None else f"0x{v:08x}"

    def section(title, sub, fields):
        rows = "".join(
            f'<tr><td style="color:#9a9a9a; padding-right:16px;">{_esc(label)}</td>'
            f'<td style="font-weight:600;">{_val_html(val)}</td></tr>'
            for label, val in fields
        )
        subhtml = (f'&nbsp;&nbsp;<span style="color:#9a9a9a; font-family:monospace;">'
                   f'{_esc(sub)}</span>' if sub else "")
        return (f'<p style="margin-top:14px; margin-bottom:2px;">'
                f'<span style="color:#f97316; font-weight:700;">{title}</span>{subhtml}</p>'
                f'<table cellspacing="0" cellpadding="1">{rows}</table>')

    misa = info.get("misa")
    isa_short = (csr_decode(0x301, misa) if misa else "") or "unknown"
    return (
        '<div style="font-family:-apple-system,Helvetica,sans-serif; font-size:10.5pt;">'
        '<span style="color:#c2410c; font-size:17pt; font-weight:800;">aRVern</span>'
        f'&nbsp;&nbsp;<span style="font-family:monospace; font-size:13pt;">{_esc(isa_short)}</span>'
        + section("ISA", f"misa = {hx(misa)}", misa_fields(misa))
        + section("Implementation", f"mimpid = {hx(info.get('mimpid'))}",
                  mimpid_fields(info.get("mimpid")))
        + section("Build config", f"marv_cfg = {hx(info.get('marv_cfg'))}",
                  marv_cfg_fields(info.get("marv_cfg")))
        + section("IDs &amp; debug", "", _id_fields(info))
        + "</div>"
    )


# Watch-table columns. Named because a bare index shifts every time a column is
# added, and the Live/Value handlers key off them.
WP_ADDR, WP_NAME, WP_SIZE, WP_BREAK, WP_LIVE, WP_VALUE = range(6)


class _LogBridge(logging.Handler):
    """Forward Python logging records into the GUI's own Log pane.

    Module-level logging normally goes to stderr, which is invisible unless the
    GUI was launched from a terminal with -vv. That is exactly how the JTAG load
    failure hid for so long: the transport logs the underlying exception with
    ``_log.debug(..., exc_info=True)``, the burst then falls back, and only a
    downstream symptom ever reached the user. With this attached, the traceback
    lands in the window next to the error it caused.
    """

    def __init__(self, sink):
        super().__init__()
        self._sink = sink                      # a bound Qt Signal.emit
        self.setFormatter(logging.Formatter("%(name)s: %(message)s"))

    def emit(self, record):                    # noqa: A003 - logging API
        try:
            self._sink(self.format(record))
        except Exception:                      # noqa: BLE001 - never kill the logger
            pass


class MainWindow(QMainWindow):
    """Top-level debugger window."""

    # UI -> controller (queued across the worker-thread boundary)
    sig_connect = Signal(str, int, str, int, str, str, int)  # port, baud, transport, i2c_addr, i2c_speed, adapter, jtag_freq
    sig_disconnect = Signal()
    sig_halt = Signal()
    sig_resume = Signal()
    sig_step = Signal()
    sig_reset = Signal(bool)   # halt_on_reset: True = reset-halt, False = reset & run
    sig_read_regs = Signal()
    # Addresses/register-values use `object`, NOT `int`: a Qt `int` is a 32-bit
    # SIGNED C++ int, so an address with bit 31 set (e.g. FPGA data at 0x80000000+)
    # would overflow to a negative value. `object` passes the Python int intact.
    sig_write_reg = Signal(int, object)         # (reg index, value)
    sig_write_pc = Signal(object)               # pc value -> dpc
    sig_read_coreinfo = Signal()
    sig_toggle_breakpoint = Signal(object)
    sig_toggle_watchpoint = Signal(object, int, str)  # (addr, size, access r/w/rw)
    sig_run_to = Signal(object)
    sig_poll_status = Signal()
    sig_read_mem = Signal(object, int)
    sig_write_mem = Signal(object, bytes)
    sig_read_code = Signal(object, int)
    sig_read_csrs = Signal(list)
    sig_write_csr = Signal(int, object)     # addr, value (object: 32-bit unsigned)
    sig_log_record = Signal(str)            # a Python logging record, for the Log pane
    sig_poll_watchpoints = Signal(bool, bool)  # quiet, all_rows
    sig_set_wp_mode = Signal(object, str)   # addr, 'off'|'r'|'w'|'rw'
    sig_set_wp_live = Signal(object, bool)  # addr, on -- toggle live polling
    sig_read_vars = Signal(object, bool)    # [(addr, size), ...], is_poll -- read ELF-variable values
    sig_load = Signal(str, object, bool, bool)   # path, addr (object: 32-bit), verify, run
    sig_rtt_attach = Signal(object)   # control-block address, or None to scan
    sig_rtt_detach = Signal()
    sig_rtt_poll = Signal()
    sig_rtt_send = Signal(str)

    def __init__(self, image=None, port=None, baud=None, transport=None,
                 i2c_addr=None, i2c_speed=None, jtag_freq=None,
                 break_baud=300) -> None:
        super().__init__()
        self.setWindowTitle(f"aRVern mini-debug {__version__}")
        self._connected = False
        self._connecting = False       # a connect is in flight (for the failed-connect UI)
        self._halted = False
        self._busy = False
        self._last_mem = None
        self._updating_regs = False
        self._pc = 0
        self._code_addr = 0
        self._code_data = b""
        self._code_mode = "asm"   # "none" | "asm" | "casm"
        self._smap = None
        self._symbols = None      # ELF function symbols for the disassembly
        self._variables = None    # ELF data symbols (globals/statics) for the memory view
        self._wp_can_arm = {}            # addr -> a trigger is available for this row
        self._wp_last_text = {}          # addr -> value text we set ourselves
        self._wp_changed_at = {}         # addr -> when its value last moved
        self._wp_flip = {}               # addr -> which highlight shade is next
        self._wp_render_sig = None       # last rendered structure; skips needless rebuilds
        self._updating_wp_table = False  # guard: suppress itemChanged during refills
        self._wp_poll_inflight = False    # a live sweep is out; don't stack another
        self._wp_live = {}                # addr -> live polling on
        self._wp_size = {}                # addr -> byte width, for rendering
        self._wp_vals = {}                # addr -> last polled value
        self._wp_live_timer = QTimer(self)
        self._wp_live_timer.setInterval(500)
        self._wp_live_timer.timeout.connect(self._on_wp_live_tick)
        # RTT terminal. 250 ms: an idle tick is two word reads, but a full 512-byte
        # span at 1 MHz TCK is ~90 ms, so polling much faster than this just queues
        # work the link cannot serve.
        self._rtt_attached = False
        self._rtt_poll_inflight = False   # one drain out at a time; skip, don't queue
        self._rtt_timer = QTimer(self)
        self._rtt_timer.setInterval(250)
        self._rtt_timer.timeout.connect(self._on_rtt_tick)
        self._prev_regs = {}      # last register snapshot (for change highlight)
        self._prog_insns = None   # whole-program disassembly from the loaded ELF
        self._code_rows = {}      # instruction addr -> its QListWidgetItem
        self._pc_item = None      # currently pc-highlighted item
        self._coreinfo = None     # cached ID/config CSRs + trigger count
        self._breakpoints = set()  # active code-breakpoint addresses
        self._watchpoints = set()  # active data-watchpoint addresses
        self._wp_access = {}       # addr -> "r"/"w"/"rw" for active watchpoints
        self._wp_enabled = {}      # addr -> bool (armed vs disabled-but-kept)
        self._bp_icon = _dot_icon(QColor(215, 45, 45))
        self._blank_icon = QIcon()
        # Poll dmstatus while running so a breakpoint-hit halt is noticed.
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(300)
        self._poll_timer.timeout.connect(self._on_status_tick)
        # One status poll out at a time. On a dead link each one blocks for the
        # transport timeout, so unthrottled ticks would queue without bound and
        # Disconnect would wait behind the whole backlog.
        self._status_poll_inflight = False
        self._closed = False

        # -- worker thread + controller ---------------------------------------
        self._thread = QThread(self)
        self._ctl = DebugController()
        self._ctl.break_baud = break_baud   # UART auto-baud break (--break-baud)
        self._ctl.moveToThread(self._thread)
        self._thread.start()
        self._wire_controller()

        # -- theme ------------------------------------------------------------
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(theme.stylesheet())
            app.setFont(theme.mono_font(12))
        self.setWindowIcon(theme.logo_icon())

        # -- widgets ----------------------------------------------------------
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.addWidget(self._build_header())
        layout.addWidget(self._build_connection_group())
        layout.addWidget(self._build_runcontrol_group())
        right = QTabWidget()
        self._load_tab = self._build_load_group()
        # Registers first: it used to own 25% of the window width in a fixed-ratio
        # QHBoxLayout that could not be shrunk, which is what made the window
        # unusable on a small screen. It sits next to CSRs -- same class of thing --
        # and `pc` stays in the header so stepping never needs a tab switch.
        right.addTab(self._build_registers_group(), theme.glyph_icon("🧮"), "Registers")
        # order: workhorse first, code-nav next to the code view, one-time Load last
        right.addTab(self._build_memory_group(), theme.glyph_icon("📊"), "Memory")
        right.addTab(self._build_nav_group(), theme.glyph_icon("🧭"), "Navigate")
        right.addTab(self._build_csr_group(), theme.glyph_icon("🎛"), "CSRs")
        right.addTab(self._build_rtt_group(), theme.glyph_icon("🖥"), "RTT")
        right.addTab(self._load_tab, theme.glyph_icon("📥"), "Load")
        self._right_tabs = right
        # Splitter, not a fixed stretch ratio: the user can give either side the
        # room, collapse one entirely on a small screen, and the position sticks.
        # Code over Log on the left, so the tab stack on the right runs the full
        # height of the window instead of stopping above a full-width log strip.
        left_col = QSplitter(Qt.Vertical)
        left_col.addWidget(self._build_code_group())
        left_col.addWidget(self._build_log_group())
        left_col.setStretchFactor(0, 4)
        left_col.setStretchFactor(1, 1)
        self._left_split = left_col

        mid = QSplitter(Qt.Horizontal)
        mid.addWidget(left_col)
        mid.addWidget(right)
        mid.setStretchFactor(0, 5)
        mid.setStretchFactor(1, 4)
        mid.setChildrenCollapsible(True)
        self._mid_split = mid
        layout.addWidget(mid, stretch=1)
        self.setCentralWidget(root)

        # F9 toggles a breakpoint on the selected code row (IDE-standard).
        bp_shortcut = QShortcut(QKeySequence("F9"), self)
        bp_shortcut.activated.connect(self._toggle_bp_at_selection)

        self._log_bridge = None
        self._log_prev_level = logging.NOTSET
        self.sig_log_record.connect(self._log)
        self._settings = QSettings("aRVern", "minidebug")
        self._refresh_ports()
        self._load_settings()                 # restore last-used link/port/baud/addr
        for key, sp in (("mid_split", self._mid_split),
                        ("left_split", self._left_split)):
            st = self._settings.value(key)
            if st is not None:
                sp.restoreState(st)
        # Window geometry, like the splitters: resize it once and it stays put.
        # The default is a touch above the layout's own minimum so the code and
        # log panes open with usable room rather than at their smallest legal
        # size; Qt clamps it down on a screen too small for that.
        geo = self._settings.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        else:
            self.resize(1320, 780)
        self._on_transport_changed()          # set initial transport-field visibility
        self._update_enabled()
        # CLI args override saved values
        self._apply_preload(image, port, baud, transport, i2c_addr, i2c_speed,
                            jtag_freq)

    # -- persisted settings ----------------------------------------------------
    def _load_settings(self) -> None:
        s = self._settings
        i = self.transport_combo.findData(s.value("transport", "uart"))
        if i >= 0:
            self.transport_combo.setCurrentIndex(i)
        baud = s.value("baud")
        if baud:
            self.baud_combo.setCurrentText(str(baud))
        addr = s.value("i2c_addr")
        if addr:
            self.i2c_addr_edit.setText(str(addr))
        self.i2c_speed_combo.setCurrentText(str(s.value("i2c_speed", "400k")))
        jf = s.value("jtag_freq")
        if jf:
            k = self.jtag_freq_combo.findData(int(jf))
            if k >= 0:
                self.jtag_freq_combo.setCurrentIndex(k)
        port = s.value("port")
        if port:
            j = self.port_combo.findData(port)
            if j >= 0:
                self.port_combo.setCurrentIndex(j)

    def _save_settings(self) -> None:
        s = self._settings
        s.setValue("transport", self.transport_combo.currentData() or "uart")
        s.setValue("baud", self.baud_combo.currentText())
        s.setValue("i2c_addr", self.i2c_addr_edit.text())
        s.setValue("i2c_speed", self.i2c_speed_combo.currentText())
        s.setValue("jtag_freq", self.jtag_freq_combo.currentData())
        s.setValue("port", self.port_combo.currentData())
        s.setValue("mid_split", self._mid_split.saveState())
        s.setValue("left_split", self._left_split.saveState())
        s.setValue("geometry", self.saveGeometry())

    def _apply_preload(self, image, port, baud, transport=None, i2c_addr=None,
                       i2c_speed=None, jtag_freq=None) -> None:
        """Pre-fill the window from launch args (see ``arvern-minidebug`` main)."""
        if transport:
            i = self.transport_combo.findData(transport)
            if i >= 0:
                self.transport_combo.setCurrentIndex(i)
                self._on_transport_changed()
        if i2c_addr is not None:
            self.i2c_addr_edit.setText(f"0x{i2c_addr:02x}")
        if i2c_speed:
            self.i2c_speed_combo.setCurrentText(i2c_speed)
        if port and port != "auto":            # 'auto' = keep the detected selection
            idx = self.port_combo.findData(port)
            if idx >= 0:
                self.port_combo.setCurrentIndex(idx)
            else:
                self.port_combo.setEditText(port)
        if baud:
            self.baud_combo.setCurrentText(str(baud))
        if jtag_freq:
            k = self.jtag_freq_combo.findData(int(jtag_freq))
            if k >= 0:
                self.jtag_freq_combo.setCurrentIndex(k)
            else:                       # not one of the presets -- say so, don't ignore
                offered = ", ".join(f"{self.jtag_freq_combo.itemData(i) // 1_000_000} MHz"
                                    for i in range(self.jtag_freq_combo.count()))
                self._log(f"--jtag-freq {jtag_freq} is not offered; using "
                          f"{self.jtag_freq_combo.currentText()} (choose from {offered})")
        if image:
            self.load_file_edit.setText(image)
            self._right_tabs.setCurrentWidget(self._load_tab)

    # -- construction helpers -------------------------------------------------
    def _build_header(self) -> QWidget:
        w = QWidget()
        row = QHBoxLayout(w)
        row.setContentsMargins(4, 2, 4, 2)
        logo = QLabel()
        logo.setPixmap(theme.logo_pixmap(40))
        title = QLabel(
            f"aRVern <span style='color:{theme.ACCENT}'>mini-debug</span>"
            f" <span style='color:{theme.MUTED}; font-size:12px; font-weight:400'>"
            f"v{__version__}</span>")
        title.setStyleSheet("font-size: 20px; font-weight: 700;")
        subtitle = QLabel("RISC-V external-debug console")
        subtitle.setStyleSheet(f"color: {theme.MUTED};")
        text = QVBoxLayout()
        text.setSpacing(0)
        text.addWidget(title)
        text.addWidget(subtitle)
        row.addWidget(logo)
        row.addSpacing(8)
        row.addLayout(text)
        row.addStretch(1)
        # The header is identity only -- logo, name, version. `pc` used to live
        # here because tabbing the registers would otherwise have hidden it, but
        # live state does not belong in the masthead: it sits in Run control now,
        # beside the buttons that move it and above the code view that highlights
        # it.
        return w

    def _build_connection_group(self) -> QGroupBox:
        box = QGroupBox("Connection")
        row = QHBoxLayout(box)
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
        self.baud_lbl = QLabel("Baud")
        self.baud_combo = QComboBox()
        self.baud_combo.setEditable(True)
        self.baud_combo.addItems(_BAUDS)
        self.baud_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        _fit_combo_popup(self.baud_combo)
        self.i2c_addr_lbl = QLabel("I2C addr")
        self.i2c_addr_edit = QLineEdit("0x30")
        self.i2c_addr_edit.setMaximumWidth(64)
        self.i2c_addr_edit.setToolTip("DTM 7-bit I2C target address (I2C_ADDR "
                                      "on arv_dtm; default 0x30)")
        self.i2c_speed_lbl = QLabel("Speed")
        self.i2c_speed_combo = QComboBox()
        self.i2c_speed_combo.addItems(["100k", "400k", "1000k"])
        self.i2c_speed_combo.setCurrentText("400k")
        self.i2c_speed_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        _fit_combo_popup(self.i2c_speed_combo)
        self.i2c_speed_combo.setToolTip("I2C SCL bus clock (higher = faster)")
        self.jtag_freq_lbl = QLabel("TCK")
        self.jtag_freq_combo = QComboBox()
        for _mhz in (1, 3, 6, 10, 15, 30):
            self.jtag_freq_combo.addItem(f"{_mhz} MHz", _mhz * 1_000_000)
        self.jtag_freq_combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        _fit_combo_popup(self.jtag_freq_combo)
        self.jtag_freq_combo.setToolTip("JTAG TCK frequency (FT232H MPSSE)")
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self._refresh_ports)
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.clicked.connect(self._on_connect_clicked)
        self.conn_dot = QLabel()
        self.status_lbl = QLabel("not connected")
        self.status_lbl.setStyleSheet(f"color: {theme.MUTED};")
        self.hart_badge = QLabel("")
        self.hart_badge.setVisible(False)

        # Reserve the width of the WIDEST text each of these will ever hold, so
        # connecting cannot grow the window. Without this the row's minimum
        # jumps on connect ("Connect"->"Disconnect", "not connected"->"connected
        # · DM v3", ""->"● HALTED") and Qt enlarges the window to satisfy it --
        # which the user sees as the window resizing itself on every connect.
        # Calibrated by asking each widget what it would need for its longest
        # text, rather than guessing a padding constant: that accounts for the
        # style's own margins, the badge's bold weight, and DPI, and reserves not
        # one pixel more than necessary -- which matters on a small screen.
        def _reserve(widget, *texts):
            longest = max(texts, key=lambda t: widget.fontMetrics()
                          .horizontalAdvance(t))
            keep = widget.text()
            widget.setText(longest)
            need = widget.sizeHint()
            widget.setText(keep)
            widget.setMinimumWidth(need.width())
            return need

        _reserve(self.connect_btn, "Connect", "Disconnect")
        _reserve(self.status_lbl, "not connected", "connecting …",
                 "connection failed", "connected  ·  DM v15")
        # The badge is bold with stylesheet padding, and starts hidden. Measure
        # it wearing that style, and retain its space while hidden -- otherwise
        # the row still reflows the moment it first appears.
        self.hart_badge.setStyleSheet(
            "border-radius: 9px; padding: 2px 10px; font-weight: 700;")
        need = _reserve(self.hart_badge, "● HALTED", "▶ RUNNING")
        self.hart_badge.setMinimumHeight(need.height())
        sp = self.hart_badge.sizePolicy()
        sp.setRetainSizeWhenHidden(True)
        self.hart_badge.setSizePolicy(sp)
        self.halt_reason_lbl = QLabel("")
        self.halt_reason_lbl.setStyleSheet(f"color: {theme.MUTED};")
        self._set_conn_dot(theme.MUTED)
        row.addWidget(QLabel("Link"))
        row.addWidget(self.transport_combo)
        row.addWidget(QLabel("Port"))
        row.addWidget(self.port_combo, stretch=1)
        row.addWidget(self.refresh_btn)
        row.addWidget(self.baud_lbl)
        row.addWidget(self.baud_combo)
        row.addWidget(self.i2c_addr_lbl)
        row.addWidget(self.i2c_addr_edit)
        row.addWidget(self.i2c_speed_lbl)
        row.addWidget(self.i2c_speed_combo)
        row.addWidget(self.jtag_freq_lbl)
        row.addWidget(self.jtag_freq_combo)
        row.addWidget(self.connect_btn)
        row.addSpacing(10)
        row.addWidget(self.conn_dot)
        row.addWidget(self.status_lbl)
        row.addSpacing(8)
        row.addWidget(self.hart_badge)
        row.addWidget(self.halt_reason_lbl, stretch=1)
        return box

    def _set_conn_dot(self, color: str) -> None:
        self.conn_dot.setPixmap(theme.dot_icon(color).pixmap(12, 12))

    def _set_hart_badge(self, halted) -> None:
        if halted is None:
            self.hart_badge.setVisible(False)
            self.halt_reason_lbl.setText("")
            return
        self.hart_badge.setVisible(True)
        text, bg = ("● HALTED", theme.AMBER) if halted else ("▶ RUNNING", theme.GREEN)
        self.hart_badge.setText(text)
        self.hart_badge.setStyleSheet(
            f"background: {bg}; color: #12130f; border-radius: 9px; "
            f"padding: 2px 10px; font-weight: 700;")

    def _build_runcontrol_group(self) -> QGroupBox:
        box = QGroupBox("Run control")
        row = QHBoxLayout(box)
        self.halt_btn = QPushButton("Halt")
        self.resume_btn = QPushButton("Resume")
        self.step_btn = QPushButton("Step")
        self.reset_btn = QPushButton("Reset")
        self.halt_btn.clicked.connect(self.sig_halt)
        self.resume_btn.clicked.connect(self.sig_resume)
        self.step_btn.clicked.connect(self.sig_step)
        self.reset_btn.clicked.connect(self._on_reset_clicked)
        icons = theme.run_icons()
        for b, key, ic in ((self.resume_btn, "F5", "resume"), (self.halt_btn, "F6", "halt"),
                           (self.step_btn, "F10", "step"), (self.reset_btn, "Ctrl+R", "reset")):
            b.setShortcut(key)
            b.setToolTip(f"{b.text()} ({key})")
            b.setIcon(icons[ic])
        for b in (self.halt_btn, self.resume_btn, self.step_btn, self.reset_btn):
            row.addWidget(b)

        # `pc` belongs with the run controls: it is the value you watch while
        # stepping, next to the button doing the stepping, and one row above the
        # code view that highlights the same address. It stays out of the
        # Registers tab's way so stepping never needs a tab switch.
        # Monospace, and sized for the widest value up front -- a proportional
        # font would change width on every step and shuffle the row.
        self.pc_lbl = QLabel("pc --------")
        pc_mono = QFont("Menlo")
        pc_mono.setStyleHint(QFont.Monospace)
        self.pc_lbl.setFont(pc_mono)
        self.pc_lbl.setStyleSheet(f"color: {theme.MUTED}; font-weight: 600;")
        self.pc_lbl.setToolTip("Program counter (full register set: Registers tab)")
        self.pc_lbl.setMinimumWidth(
            self.pc_lbl.fontMetrics().horizontalAdvance("pc 88888888") + 8)
        row.addSpacing(12)
        row.addWidget(self.pc_lbl)
        row.addSpacing(4)

        self.halt_on_reset_cb = QCheckBox("Halt on reset")
        self.halt_on_reset_cb.setToolTip(
            "Reset halts the hart at its reset vector (debug from the first "
            "instruction) instead of letting it run")
        row.addWidget(self.halt_on_reset_cb)
        row.addStretch(1)
        self.coreinfo_btn = QPushButton("Core info…")
        self.coreinfo_btn.clicked.connect(self._on_coreinfo_clicked)
        row.addWidget(self.coreinfo_btn)
        return box

    def _build_registers_group(self) -> QGroupBox:
        box = QGroupBox("Registers")
        col = QVBoxLayout(box)
        self.reg_table = QTableWidget(_GPRS + 1, 2)
        self.reg_table.setHorizontalHeaderLabels(["Reg", "Value"])
        self.reg_table.verticalHeader().setVisible(False)
        self.reg_table.setAlternatingRowColors(True)
        self.reg_table.horizontalHeader().setStretchLastSection(True)
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)
        for row, key in enumerate(_REG_ROWS):
            name = "pc" if key == "pc" else f"{key} ({_ABI[int(key[1:])]})"
            name_item = QTableWidgetItem(name)
            name_item.setFlags(Qt.ItemIsEnabled)  # read-only label
            val_item = QTableWidgetItem("--------")
            val_item.setFont(mono)
            # Value cells are editable (a GPR write, or pc -> dpc); x0 is dropped
            # by HW so keeping it editable is harmless.
            self.reg_table.setItem(row, 0, name_item)
            self.reg_table.setItem(row, 1, val_item)
        self.reg_table.itemChanged.connect(self._on_reg_edited)
        col.addWidget(self.reg_table)
        self.reg_refresh_btn = QPushButton("Refresh")
        self.reg_refresh_btn.clicked.connect(self.sig_read_regs)
        col.addWidget(self.reg_refresh_btn)
        return box

    def _build_code_group(self) -> QGroupBox:
        box = QGroupBox("Code  (double-click a line to toggle a breakpoint)")
        col = QVBoxLayout(box)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("View:"))
        self.code_none_rb = QRadioButton("None")
        self.code_asm_rb = QRadioButton("Assembler")
        self.code_casm_rb = QRadioButton("C && Assembler")
        self.code_asm_rb.setChecked(True)
        self.code_mode_group = QButtonGroup(self)
        for rb in (self.code_none_rb, self.code_asm_rb, self.code_casm_rb):
            self.code_mode_group.addButton(rb)
            mode_row.addWidget(rb)
        self.code_mode_group.buttonClicked.connect(lambda _btn: self._set_code_mode())
        mode_row.addStretch(1)
        col.addLayout(mode_row)

        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("Find:"))
        self.code_search = QLineEdit()
        self.code_search.setPlaceholderText(
            "address / mnemonic / source text — Enter for next")
        self.code_search.returnPressed.connect(self._on_code_search)
        search_row.addWidget(self.code_search)
        col.addLayout(search_row)

        self.code_list = QListWidget()
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)
        self.code_list.setFont(mono)
        self.code_list.setUniformItemSizes(True)
        self.code_list.itemDoubleClicked.connect(self._on_code_double_clicked)
        self.code_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.code_list.customContextMenuRequested.connect(self._on_code_context_menu)
        col.addWidget(self.code_list)
        return box

    def _set_code_mode(self) -> None:
        if self.code_none_rb.isChecked():
            self._code_mode = "none"
        elif self.code_casm_rb.isChecked():
            self._code_mode = "casm"
        else:
            self._code_mode = "asm"
        self._rebuild_code()

    def _build_memory_group(self) -> QGroupBox:
        box = QGroupBox("Memory (SBA)")
        col = QVBoxLayout(box)
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)

        read_row = QHBoxLayout()
        self.mem_addr_edit = QLineEdit("0x20000000")
        self.mem_addr_edit.setFont(mono)
        self.mem_len_spin = QSpinBox()
        self.mem_len_spin.setRange(1, 4096)
        self.mem_len_spin.setValue(64)
        self.mem_read_btn = QPushButton("Read")
        self.mem_read_btn.clicked.connect(self._on_read_mem_clicked)
        self.mem_watch_btn = QPushButton("Add to watch list")
        self.mem_watch_btn.setToolTip(
            "Add the address above to the watch list (break off, live on) -- "
            "same as right-clicking a symbol in the Variables column")
        self.mem_watch_btn.clicked.connect(self._on_watch_clicked)
        read_row.addWidget(QLabel("Addr"))
        read_row.addWidget(self.mem_addr_edit, stretch=1)
        read_row.addWidget(self.mem_watch_btn)
        read_row.addWidget(QLabel("Len"))
        read_row.addWidget(self.mem_len_spin)
        read_row.addWidget(self.mem_read_btn)
        col.addLayout(read_row)

        width_row = QHBoxLayout()
        width_row.addWidget(QLabel("Word"))
        self.mem_w8_rb = QRadioButton("8-bit")
        self.mem_w16_rb = QRadioButton("16-bit")
        self.mem_w32_rb = QRadioButton("32-bit")
        self.mem_w8_rb.setChecked(True)
        self.mem_width_group = QButtonGroup(self)
        for rb, w in ((self.mem_w8_rb, 1), (self.mem_w16_rb, 2), (self.mem_w32_rb, 4)):
            self.mem_width_group.addButton(rb, w)
            width_row.addWidget(rb)
        self.mem_width_group.idClicked.connect(self._on_mem_width)
        # Data/Write shares the width row: every row of fixed-height chrome here
        # comes straight off the height of the lists below it.
        self.mem_data_edit = QLineEdit()
        self.mem_data_edit.setFont(mono)
        self.mem_data_edit.setPlaceholderText("hex bytes, e.g. de ad be ef")
        self.mem_write_btn = QPushButton("Write")
        self.mem_write_btn.clicked.connect(self._on_write_mem_clicked)
        width_row.addSpacing(12)
        width_row.addWidget(QLabel("Data"))
        width_row.addWidget(self.mem_data_edit, stretch=1)
        width_row.addWidget(self.mem_write_btn)
        col.addLayout(width_row)

        # A table, not a list: every row carries four independent facts (address,
        # symbol, break mode, live) plus a value. Encoding those as decorated text
        # made them unreadable and unclickable -- the break mode in particular is
        # a 4-way choice that belongs in a combo, not a context menu.
        self.wp_table = QTableWidget(0, 6)
        self.wp_table.setHorizontalHeaderLabels(
            ["Address", "Name", "Size", "Break on", "Live", "Value"])
        self.wp_table.verticalHeader().setVisible(False)
        self.wp_table.setAlternatingRowColors(True)
        self.wp_table.setFont(mono)
        self.wp_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.wp_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.wp_table.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.wp_table.setTextElideMode(Qt.ElideRight)   # long symbols truncate
        hdr = self.wp_table.horizontalHeader()
        hdr.setStretchLastSection(False)          # or Value gets squeezed to fit
        fm = self.wp_table.fontMetrics()
        pad = 24
        for cidx, sample, extra in ((WP_ADDR, "0x00000000", 0), (WP_SIZE, "Size", 0),
                                    (WP_BREAK, "read + write", 0), (WP_LIVE, "Live", 0),
                                    # Value gets extra margin: it is the column you
                                    # read constantly, and a digit touching the edge
                                    # is hard to scan.
                                    (WP_VALUE, "0x00000000", 24)):
            hdr.setSectionResizeMode(cidx, QHeaderView.Interactive)
            self.wp_table.setColumnWidth(cidx, fm.horizontalAdvance(sample) + pad + extra)
        self._wp_fit_digits = 8         # hex digits the Value column was sized for
        # Name absorbs the slack: Stretch never reports a content-based width, so
        # neither a long symbol nor a new row can push the window wider.
        hdr.setSectionResizeMode(WP_NAME, QHeaderView.Stretch)
        self.wp_table.setToolTip(
            "Break on -- costs one of the core's HW triggers, and halts the program.\n"
            "Live -- polls the address over SBA while the hart RUNS; needs no trigger.\n"
            "New rows start with break off and live on.")
        self.wp_table.itemChanged.connect(self._on_wp_item_changed)
        self.wp_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.wp_table.customContextMenuRequested.connect(self._on_watch_context_menu)

        self.mem_view = QPlainTextEdit()
        self.mem_view.setReadOnly(True)
        self.mem_view.setFont(mono)
        self.mem_view.setLineWrapMode(QPlainTextEdit.NoWrap)  # hexdump scrolls, not wraps
        self.mem_view.setPlaceholderText("(read to view memory)")

        # Watch list on top of the hexdump; the ELF picker is a narrow column
        # beside them. The picker is name-only, so it stays thin and tall while
        # the watch list -- the thing that actually shows values -- gets the room.
        left = QSplitter(Qt.Vertical)
        watch_box = QGroupBox("Watching")
        wl = QVBoxLayout(watch_box)
        wl.setContentsMargins(6, 4, 6, 4)
        wl.addWidget(self.wp_table)
        wp_btns = QHBoxLayout()
        self.wp_read_all_btn = QPushButton("Read all")
        self.wp_read_all_btn.setToolTip(
            "Read every row once, including rows that are not live")
        self.wp_read_all_btn.clicked.connect(
            lambda: self.sig_poll_watchpoints.emit(False, True))
        self.wp_remove_btn = QPushButton("Remove")
        self.wp_remove_btn.setToolTip("Remove the selected row")
        self.wp_remove_btn.clicked.connect(self._on_wp_remove_clicked)
        wp_btns.addWidget(self.wp_read_all_btn)
        wp_btns.addWidget(self.wp_remove_btn)
        wp_btns.addStretch(1)
        wp_btns.addWidget(QLabel("Live every"))
        self.wp_live_ms = QSpinBox()
        self.wp_live_ms.setRange(100, 5000); self.wp_live_ms.setSingleStep(100)
        self.wp_live_ms.setValue(500); self.wp_live_ms.setSuffix(" ms")
        self.wp_live_ms.valueChanged.connect(
            lambda ms: self._wp_live_timer.setInterval(ms))
        wp_btns.addWidget(self.wp_live_ms)
        wl.addLayout(wp_btns)
        left.addWidget(watch_box)
        hex_box = QGroupBox("Hex dump")
        hl = QVBoxLayout(hex_box)
        hl.setContentsMargins(6, 4, 6, 4)
        hl.addWidget(self.mem_view)
        left.addWidget(hex_box)
        left.setStretchFactor(0, 3)
        left.setStretchFactor(1, 2)

        split = QSplitter(Qt.Horizontal)
        split.addWidget(left)
        split.addWidget(self._build_variables_group(mono))
        split.setStretchFactor(0, 4)
        split.setStretchFactor(1, 1)
        self._mem_split = split
        col.addWidget(split, stretch=1)
        return box

    def _build_variables_group(self, mono) -> QGroupBox:
        """ELF symbols as a narrow name-only picker.

        Deliberately shows no value: it answers "what exists", not "what is it
        now". Everything about a value -- reading it, watching it live, breaking
        on it -- belongs to the watch list, which already owns that state. Two
        tables both showing name/address/value was the duplication that squeezed
        this one down to a few rows in the first place.
        """
        box = QGroupBox("Variables (ELF)")
        col = QVBoxLayout(box)
        col.setContentsMargins(6, 4, 6, 4)

        self.var_filter = QLineEdit()
        self.var_filter.setPlaceholderText("filter\u2026")
        self.var_filter.setClearButtonEnabled(True)
        self.var_filter.textChanged.connect(self._refresh_var_list)
        col.addWidget(self.var_filter)

        self.var_list = QListWidget()
        self.var_list.setFont(mono)
        self.var_list.setUniformItemSizes(True)
        self.var_list.setToolTip(
            "Right-click a name to add it to the watch list.\n"
            "Click to aim the Addr/Len fields at it; double-click to hex-dump it.")
        self.var_list.itemSelectionChanged.connect(self._on_var_selected)
        self.var_list.itemDoubleClicked.connect(self._on_var_double_clicked)
        self.var_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.var_list.customContextMenuRequested.connect(self._on_var_context_menu)
        col.addWidget(self.var_list, stretch=1)

        self.var_count_lbl = QLabel("")
        self.var_count_lbl.setStyleSheet(f"color: {theme.MUTED}; font-size: 11px;")
        col.addWidget(self.var_count_lbl)
        return box

    def _build_load_group(self) -> QGroupBox:
        box = QGroupBox("Load firmware")
        col = QVBoxLayout(box)
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)

        file_row = QHBoxLayout()
        self.load_file_edit = QLineEdit()
        self.load_file_edit.setPlaceholderText("ELF or raw binary ...")
        self.load_file_edit.textChanged.connect(self._sync_load_addr_enabled)
        self.load_browse_btn = QPushButton("Browse…")
        self.load_browse_btn.clicked.connect(self._on_browse_clicked)
        file_row.addWidget(QLabel("File"))
        file_row.addWidget(self.load_file_edit, stretch=1)
        file_row.addWidget(self.load_browse_btn)
        col.addLayout(file_row)

        addr_row = QHBoxLayout()
        self.load_addr_edit = QLineEdit("0x20000000")
        self.load_addr_edit.setFont(mono)
        self.load_addr_lbl = QLabel("Addr")
        self.load_addr_hint = QLabel("(raw binary only)")
        self.load_addr_hint.setStyleSheet(f"color: {theme.MUTED};")
        addr_row.addWidget(self.load_addr_lbl)
        addr_row.addWidget(self.load_addr_edit)
        addr_row.addWidget(self.load_addr_hint)
        addr_row.addStretch(1)
        col.addLayout(addr_row)

        opt_row = QHBoxLayout()
        self.load_verify_cb = QCheckBox("Verify")
        self.load_verify_cb.setChecked(True)
        self.load_run_cb = QCheckBox("Run after load")
        self.load_btn = QPushButton("  LOAD")
        self.load_btn.clicked.connect(self._on_load_clicked)
        # The one button on this tab you came to press -- style it like it.
        self.load_btn.setProperty("primary", True)
        self.load_btn.setIcon(theme.glyph_icon("\N{INBOX TRAY}", theme.ON_ACCENT, 18))
        self.load_btn.setMinimumHeight(36)
        self.load_btn.setCursor(Qt.PointingHandCursor)
        self.load_btn.setToolTip("Write the firmware to the target over SBA")
        f = self.load_btn.font(); f.setPointSize(f.pointSize() + 1)
        self.load_btn.setFont(f)
        opt_row.addWidget(self.load_verify_cb)
        opt_row.addWidget(self.load_run_cb)
        opt_row.addStretch(1)
        opt_row.addWidget(self.load_btn)
        col.addLayout(opt_row)

        prog_row = QHBoxLayout()
        self.load_bar = QProgressBar()
        self.load_phase_lbl = QLabel("")
        prog_row.addWidget(self.load_bar, stretch=1)
        prog_row.addWidget(self.load_phase_lbl)
        col.addLayout(prog_row)

        # Pack everything to the top. Without this the QVBoxLayout hands the spare
        # height to the rows themselves, so five short controls end up spread down
        # a full-height tab -- very visible now the tab runs to the window bottom.
        col.addStretch(1)
        return box

    def _build_csr_group(self) -> QGroupBox:
        """CSR browser: one header row per section, then its CSRs.

        After a read, rows the core does not implement are hidden (their abstract
        read fails), as are PMP / Zihpm slots beyond the build's count, which read
        zero instead. Double-clicking a value writes it (hart halted)."""
        box = QGroupBox("CSRs")
        col = QVBoxLayout(box)
        nrows = len(CSRS) + len(CSR_SECTIONS)
        self.csr_table = QTableWidget(nrows, 4)
        self.csr_table.setHorizontalHeaderLabels(["CSR", "Addr", "Value", "Decode"])
        self.csr_table.verticalHeader().setVisible(False)
        self.csr_table.setAlternatingRowColors(True)
        self.csr_table.horizontalHeader().setStretchLastSection(True)
        self.csr_table.setEditTriggers(QAbstractItemView.DoubleClicked)
        self.csr_table.setToolTip("Double-click a value to write it (hart halted); "
                                  "greyed values are read-only")
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)
        bold = QFont()
        bold.setBold(True)
        self._csr_row = {}                 # addr -> table row
        self._csr_addr_at = {}             # table row -> addr
        self._csr_sections = []            # (header row, [csr rows])
        self._csr_values = {}              # last value shown per addr (None = absent)
        self._csr_updating = False         # programmatic edits must not write
        row = 0
        for title, entries in CSR_SECTIONS:
            self.csr_table.setSpan(row, 0, 1, 4)
            head = QTableWidgetItem(title)
            head.setFlags(Qt.ItemIsEnabled)
            head.setFont(bold)
            self.csr_table.setItem(row, 0, head)
            section_rows, head_row = [], row
            row += 1
            for addr, name in entries:
                cells = [
                    QTableWidgetItem(name),
                    QTableWidgetItem(f"0x{addr:03x}"),
                    QTableWidgetItem("--------"),
                    QTableWidgetItem(""),
                ]
                for c, item in enumerate(cells):
                    editable = c == 2 and addr not in READ_ONLY_CSRS
                    item.setFlags(Qt.ItemIsEnabled
                                  | (Qt.ItemIsEditable if editable else Qt.NoItemFlags))
                    if c in (1, 2):
                        item.setFont(mono)
                    if c == 2 and not editable:
                        item.setForeground(QBrush(theme.C_DISABLED))
                        item.setToolTip("read-only")
                    self.csr_table.setItem(row, c, item)
                self._csr_row[addr] = row
                self._csr_addr_at[row] = addr
                section_rows.append(row)
                row += 1
            self._csr_sections.append((head_row, section_rows))
        self.csr_table.itemChanged.connect(self._on_csr_edited)
        col.addWidget(self.csr_table)
        self.csr_read_btn = QPushButton("Read CSRs")
        self.csr_read_btn.clicked.connect(
            lambda: self.sig_read_csrs.emit([addr for addr, _ in CSRS]))
        col.addWidget(self.csr_read_btn)
        return box

    def _on_csr_edited(self, item) -> None:
        if self._csr_updating or item.column() != 2:
            return
        addr = self._csr_addr_at.get(item.row())
        if addr is None:
            return
        text = item.text().strip().replace("_", "")
        try:
            value = int(text, 0) if text.lower().startswith("0x") else int(text, 16)
            if not 0 <= value <= 0xFFFFFFFF:
                raise ValueError
        except ValueError:
            self._log(f"ERROR: CSR 0x{addr:03x}: '{item.text()}' is not a 32-bit hex value")
            self._show_csr(addr, self._csr_values.get(addr))
            return
        self.sig_write_csr.emit(addr, value)

    def _show_csr(self, addr: int, value) -> None:
        row = self._csr_row[addr]
        self._csr_updating = True
        try:
            self.csr_table.item(row, 2).setText("n/a" if value is None else f"0x{value:08x}")
            self.csr_table.item(row, 3).setText(csr_decode(addr, value))
        finally:
            self._csr_updating = False

    def _build_rtt_group(self) -> QGroupBox:
        """SEGGER RTT terminal: the firmware's printf, with the hart running.

        Everything here goes over SBA, which arbitrates for the data AHB port --
        so this reads the target's console without halting it. That is the whole
        point: halting to read a light show's log would stop the light show.
        """
        box = QGroupBox("RTT terminal  (SEGGER, channel 0 -- no halt required)")
        col = QVBoxLayout(box)
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)

        row = QHBoxLayout()
        self.rtt_attach_btn = QPushButton("Attach")
        self.rtt_attach_btn.setToolTip(
            "Find the RTT control block and start polling.\n"
            "The firmware must already be RUNNING: SEGGER_RTT_Init() fills the\n"
            "block in at runtime, so a loaded-but-not-run image has nothing to find.")
        self.rtt_attach_btn.clicked.connect(self._on_rtt_attach_clicked)
        row.addWidget(self.rtt_attach_btn)

        self.rtt_addr_edit = QLineEdit()
        self.rtt_addr_edit.setFont(mono)
        self.rtt_addr_edit.setPlaceholderText("auto (_SEGGER_RTT, else scan)")
        self.rtt_addr_edit.setToolTip(
            "Control-block address. Left empty, the ELF's _SEGGER_RTT symbol is\n"
            "used when one was loaded, otherwise SRAM is scanned for the ID string.")
        self.rtt_addr_edit.setMaximumWidth(200)
        row.addWidget(self.rtt_addr_edit, stretch=1)

        row.addWidget(QLabel("poll"))
        self.rtt_poll_ms = QSpinBox()
        self.rtt_poll_ms.setRange(50, 5000)
        self.rtt_poll_ms.setSingleStep(50)
        self.rtt_poll_ms.setValue(250)
        self.rtt_poll_ms.setSuffix(" ms")
        self.rtt_poll_ms.valueChanged.connect(self._rtt_timer.setInterval)
        row.addWidget(self.rtt_poll_ms)

        self.rtt_clear_btn = QPushButton("Clear")
        self.rtt_clear_btn.clicked.connect(lambda: self.rtt_out.clear())
        row.addWidget(self.rtt_clear_btn)
        col.addLayout(row)

        self.rtt_out = QPlainTextEdit()
        self.rtt_out.setReadOnly(True)
        self.rtt_out.setFont(mono)
        # This is a stream, not a document: cap it so a chatty target cannot grow
        # the widget without bound.
        self.rtt_out.setMaximumBlockCount(5000)
        self.rtt_out.setPlaceholderText(
            "Not attached.\n\n"
            "  1. Load and run the firmware (it must reach its first RTT write)\n"
            "  2. press Attach\n\n"
            "Output appears here as the target prints it, without halting the hart.")
        col.addWidget(self.rtt_out, stretch=1)

        send_row = QHBoxLayout()
        self.rtt_in = QLineEdit()
        self.rtt_in.setFont(mono)
        self.rtt_in.setPlaceholderText("send to target (down-channel 0) ...")
        self.rtt_in.returnPressed.connect(self._on_rtt_send)
        send_row.addWidget(self.rtt_in, stretch=1)
        self.rtt_send_btn = QPushButton("Send")
        self.rtt_send_btn.clicked.connect(self._on_rtt_send)
        send_row.addWidget(self.rtt_send_btn)
        col.addLayout(send_row)

        self.rtt_status_lbl = QLabel("not attached")
        self.rtt_status_lbl.setProperty("hint", True)
        col.addWidget(self.rtt_status_lbl)

        self._set_rtt_attached(False)
        return box

    def _build_nav_group(self) -> QGroupBox:
        box = QGroupBox("Navigate  (click to jump the code view)")
        col = QVBoxLayout(box)
        mono = QFont("Menlo")
        mono.setStyleHint(QFont.Monospace)

        col.addWidget(QLabel("Breakpoints"))
        self.nav_bp_list = QListWidget()
        self.nav_bp_list.setFont(mono)
        self.nav_bp_list.setMaximumHeight(150)
        self.nav_bp_list.itemClicked.connect(self._on_nav_clicked)
        col.addWidget(self.nav_bp_list)

        fn_row = QHBoxLayout()
        fn_row.addWidget(QLabel("Functions"))
        self.nav_fn_filter = QLineEdit()
        self.nav_fn_filter.setPlaceholderText("filter…")
        self.nav_fn_filter.textChanged.connect(self._refresh_nav_functions)
        fn_row.addWidget(self.nav_fn_filter)
        col.addLayout(fn_row)

        self.nav_fn_list = QListWidget()
        self.nav_fn_list.setFont(mono)
        self.nav_fn_list.itemClicked.connect(self._on_nav_clicked)
        col.addWidget(self.nav_fn_list, stretch=1)
        return box

    def _build_log_group(self) -> QGroupBox:
        box = QGroupBox("Log")
        col = QVBoxLayout(box)
        row = QHBoxLayout()
        self.log_debug_chk = QCheckBox("Debug log (tracebacks, per-DMI-op trace)")
        self.log_debug_chk.setToolTip(
            "Route arvern_debug's own logging into this pane at DEBUG level.\n"
            "Includes the traceback behind an error -- the same detail as\n"
            "launching with -vv, without needing a terminal.")
        self.log_debug_chk.toggled.connect(self._on_log_debug_toggled)
        row.addWidget(self.log_debug_chk)
        row.addStretch(1)
        col.addLayout(row)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(500)
        self.log_view.setMinimumHeight(60)
        col.addWidget(self.log_view)
        return box

    # -- controller wiring ----------------------------------------------------
    def _wire_controller(self) -> None:
        c = self._ctl
        # UI -> controller
        self.sig_connect.connect(c.do_connect)
        self.sig_disconnect.connect(c.do_disconnect)
        self.sig_halt.connect(c.do_halt)
        self.sig_resume.connect(c.do_resume)
        self.sig_step.connect(c.do_step)
        self.sig_reset.connect(c.do_reset)
        self.sig_read_regs.connect(c.do_read_regs)
        self.sig_write_reg.connect(c.do_write_reg)
        self.sig_write_pc.connect(c.do_write_pc)
        self.sig_read_coreinfo.connect(c.do_read_coreinfo)
        self.sig_toggle_breakpoint.connect(c.do_toggle_breakpoint)
        self.sig_toggle_watchpoint.connect(c.do_toggle_watchpoint)
        self.sig_run_to.connect(c.do_run_to)
        self.sig_poll_status.connect(c.do_poll_status)
        self.sig_read_mem.connect(c.do_read_mem)
        self.sig_write_mem.connect(c.do_write_mem)
        self.sig_read_code.connect(c.do_read_code)
        self.sig_read_csrs.connect(c.do_read_csrs)
        self.sig_write_csr.connect(c.do_write_csr)
        self.sig_read_vars.connect(c.do_read_vars)
        self.sig_poll_watchpoints.connect(c.do_poll_watchpoints)
        self.sig_set_wp_mode.connect(c.do_set_watchpoint_mode)
        self.sig_set_wp_live.connect(c.do_set_watchpoint_live)
        self.sig_load.connect(c.do_load)
        self.sig_rtt_attach.connect(c.do_rtt_attach)
        self.sig_rtt_detach.connect(c.do_rtt_detach)
        self.sig_rtt_poll.connect(c.do_rtt_poll)
        self.sig_rtt_send.connect(c.do_rtt_send)
        # controller -> UI
        c.connected.connect(self._on_connected)
        c.disconnected.connect(self._on_disconnected)
        c.hart_state.connect(self._on_hart_state)
        c.registers.connect(self._on_registers)
        c.coreinfo.connect(self._on_coreinfo)
        c.breakpoints.connect(self._on_breakpoints)
        c.watchpoints.connect(self._on_watchpoints)
        c.halt_cause.connect(self._on_halt_cause)
        c.status_polled.connect(self._on_status_polled)
        c.wp_values.connect(self._on_wp_values)
        c.memory.connect(self._on_memory)
        c.code.connect(self._on_code)
        c.csrs.connect(self._on_csrs)
        c.rtt_text.connect(self._on_rtt_text)
        c.rtt_status.connect(self._on_rtt_status)
        c.loaded.connect(self._on_loaded)
        c.load_progress.connect(self._on_load_progress)
        c.busy.connect(self._on_busy)
        c.error.connect(self._on_error)
        c.log.connect(self._log)

    # -- port list ------------------------------------------------------------
    def _refresh_ports(self) -> None:
        prev = self.port_combo.currentData()   # preserve selection across a refresh
        self.port_combo.clear()
        real = list_serial_ports(usb_only=True)
        for p in real:
            self.port_combo.addItem(describe_port(p), p.device)
        self.port_combo.addItem("mock (no hardware)", MOCK_PORT)
        # Keep a still-present REAL selection; otherwise prefer a real port that
        # just appeared (attach dongle -> Refresh should pick it up) over stubbornly
        # re-selecting 'mock'; else fall back to 'mock'.
        idx = self.port_combo.findData(prev)
        if idx >= 0 and prev not in (None, MOCK_PORT):
            self.port_combo.setCurrentIndex(idx)
        elif real:
            self.port_combo.setCurrentIndex(0)
        else:
            self.port_combo.setCurrentIndex(self.port_combo.findData(MOCK_PORT))

    def _selected_port(self) -> str:
        return combo_port(self.port_combo)

    # -- action handlers ------------------------------------------------------
    def _on_connect_clicked(self) -> None:
        if self._connected:
            self.sig_disconnect.emit()
            return
        # The picker key folds the host adapter in (e.g. "uart-usbiss" is UART
        # over a USB-ISS in serial mode, "i2c-ft232h" I2C over an FT232H).
        key = self.transport_combo.currentData() or "uart"
        transport, adapter = split_link_key(key)
        try:
            baud = int(self.baud_combo.currentText()) if transport == "uart" else 0
            i2c_addr = int(self.i2c_addr_edit.text(), 0) if transport == "i2c" else 0x30
        except ValueError:
            self._on_error("baud / I2C address must be an integer")
            return
        self._save_settings()          # remember this link config for next launch
        self._connecting = True
        self.status_lbl.setText("connecting …")
        self._set_conn_dot(theme.AMBER)
        jtag_freq = int(self.jtag_freq_combo.currentData() or 1_000_000)
        self.sig_connect.emit(link_port(key, self._selected_port()), baud,
                              transport, i2c_addr,
                              self.i2c_speed_combo.currentText(), adapter,
                              jtag_freq)

    def _on_transport_changed(self, *_):
        transport, _adapter = split_link_key(self.transport_combo.currentData())
        for w in (self.baud_lbl, self.baud_combo):
            w.setVisible(transport == "uart")   # baud is a UART-only notion
        for w in (self.i2c_addr_lbl, self.i2c_addr_edit,
                  self.i2c_speed_lbl, self.i2c_speed_combo):
            w.setVisible(transport == "i2c")
        for w in (self.jtag_freq_lbl, self.jtag_freq_combo):
            w.setVisible(transport == "jtag")   # TCK rate; jtag needs no port/baud

    def _on_reg_edited(self, item: QTableWidgetItem) -> None:
        if self._updating_regs or item.column() != 1:
            return
        key = _REG_ROWS[item.row()]
        try:
            value = int(item.text(), 0) & 0xFFFFFFFF
        except ValueError:
            self._on_error(f"{key}: '{item.text()}' is not a valid integer")
            self.sig_read_regs.emit()  # restore the displayed value
            return
        if key == "pc":                 # pc edit -> write dpc (takes effect on resume/step)
            self.sig_write_pc.emit(value)
        else:
            self.sig_write_reg.emit(int(key[1:]), value)

    def _on_read_mem_clicked(self) -> None:
        try:
            addr = int(self.mem_addr_edit.text(), 0)
        except ValueError:
            self._on_error("memory address must be a hex/int value")
            return
        self.sig_read_mem.emit(addr, self.mem_len_spin.value())

    def _on_write_mem_clicked(self) -> None:
        try:
            addr = int(self.mem_addr_edit.text(), 0)
        except ValueError:
            self._on_error("memory address must be a hex/int value")
            return
        data = _parse_hex_bytes(self.mem_data_edit.text())
        if data is None:
            self._on_error("data must be an even number of hex digits, e.g. 'de ad be ef'")
            return
        if not data:
            self._on_error("no data to write")
            return
        self.sig_write_mem.emit(addr, data)

    def _sync_load_addr_enabled(self) -> None:
        """Grey the load address out for an ELF -- it is genuinely ignored there.

        ``do_load`` sniffs the ELF magic and calls ``load_elf()``, which places
        each segment at its program-header address; the field is used only for a
        raw binary, which carries no addresses of its own. Leaving it live for an
        ELF suggests it decides where the firmware lands, and it does not.
        """
        path = self.load_file_edit.text().strip()
        is_elf = False
        try:
            with open(path, "rb") as fh:
                is_elf = fh.read(4) == b"\x7fELF"
        except OSError:
            pass                      # no file yet / unreadable -> leave it usable
        self.load_addr_edit.setEnabled(not is_elf)
        self.load_addr_lbl.setEnabled(not is_elf)
        self.load_addr_hint.setText(
            "(ELF: addresses come from its program headers)" if is_elf
            else "(raw binary only)")
        self.load_addr_edit.setToolTip(
            "ignored for an ELF -- its segments carry their own addresses" if is_elf
            else "where a raw binary is written")

    def _on_browse_clicked(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Select firmware image", "",
            "Firmware (*.elf *.bin);;All files (*)")
        if path:
            self.load_file_edit.setText(path)

    def _on_load_clicked(self) -> None:
        path = self.load_file_edit.text().strip()
        if not path:
            self._on_error("choose a firmware file first")
            return
        try:
            addr = int(self.load_addr_edit.text(), 0)
        except ValueError:
            self._on_error("load address must be a hex/int value")
            return
        self.load_bar.reset()
        self.sig_load.emit(path, addr, self.load_verify_cb.isChecked(),
                           self.load_run_cb.isChecked())

    # -- controller callbacks -------------------------------------------------
    def _on_connected(self, info: dict) -> None:
        self._connected = True
        self._connecting = False
        self.connect_btn.setText("Disconnect")
        ver = info.get("dm_version", "?")
        self.status_lbl.setText(f"connected  ·  DM v{ver}")
        self._set_conn_dot(theme.GREEN)
        self._update_enabled()

    def _on_disconnected(self) -> None:
        self._stop_var_live()
        # Stop RTT here too, not only on rtt_status(None): a link that drops
        # without an orderly do_disconnect leaves the timer firing polls at a
        # controller whose target is gone. Those polls return silently (the
        # guard bails on "not connected" without emitting), so the in-flight ack
        # never arrives and the tab wedges as permanently "attached".
        self._rtt_timer.stop()
        self._rtt_poll_inflight = False
        self._set_rtt_attached(False)
        self._connected = False
        self._connecting = False
        self._halted = False
        self._poll_timer.stop()
        self._status_poll_inflight = False
        self.connect_btn.setText("Connect")
        self.status_lbl.setText("not connected")
        self._set_conn_dot(theme.MUTED)
        self._set_hart_badge(None)
        self._coreinfo = None
        self._prev_regs = {}            # forget change-highlight baseline
        self._on_breakpoints(set())     # clear breakpoint markers
        self._on_watchpoints(set())
        for n in range(16, _GPRS):       # restore x16..x31 (unknown ISA again)
            self.reg_table.setRowHidden(_REG_ROWS.index(f"x{n}"), False)
        self._clear_registers()
        self._clear_code()
        self._clear_csrs()
        self._update_enabled()

    def _on_hart_state(self, halted: bool) -> None:
        self._halted = halted
        self._set_hart_badge(halted)
        if not halted:
            self.halt_reason_lbl.setText("")
        if halted and self._coreinfo is None:
            self.sig_read_coreinfo.emit()   # once per connection: ISA + trigger count
        if halted:
            self._poll_timer.stop()
        elif self._connected:
            self._poll_timer.start()        # watch for a breakpoint-hit halt
        if not halted:
            self._clear_registers()
            self._clear_code()
            self._highlight_fired_watchpoint(None)   # last hit no longer current
        self._update_enabled()

    def _on_status_tick(self) -> None:
        if self._status_poll_inflight or not self._connected:
            return                          # skip, don't queue behind a slow link
        self._status_poll_inflight = True
        self.sig_poll_status.emit()

    def _on_status_polled(self) -> None:
        self._status_poll_inflight = False  # every poll acks, even a failed one

    def _on_registers(self, regs: dict) -> None:
        self.pc_lbl.setText(f"pc {regs.get('pc', 0):08x}")
        self._updating_regs = True
        for row, key in enumerate(_REG_ROWS):
            val = regs.get(key, 0)
            cell = self.reg_table.item(row, 1)
            cell.setText(f"0x{val:08x}")
            changed = bool(self._prev_regs) and self._prev_regs.get(key) != val
            cell.setForeground(_CHANGED_COLOR if changed else QBrush())
        self._updating_regs = False
        self._prev_regs = dict(regs)
        self._pc = regs.get("pc", 0)
        if self._prog_insns is not None:
            self._highlight_pc()   # whole program already listed; just move highlight
        else:
            self.sig_read_code.emit(self._pc, _CODE_WINDOW)  # no ELF: fetch a window

    def _clear_registers(self) -> None:
        self.pc_lbl.setText("pc --------")
        self._updating_regs = True
        for row in range(_GPRS + 1):
            cell = self.reg_table.item(row, 1)
            cell.setText("--------")
            cell.setForeground(QBrush())
        self._updating_regs = False

    def _on_coreinfo(self, info: dict) -> None:
        self._coreinfo = info
        # RV32E (misa bit 4 = 'E') has only x0..x15 -- hide the upper half.
        misa = info.get("misa") or 0
        is_e = bool(misa & (1 << 4))
        for n in range(16, _GPRS):       # x16..x31
            self.reg_table.setRowHidden(_REG_ROWS.index(f"x{n}"), is_e)
        self._update_enabled()

    def _on_reset_clicked(self) -> None:
        self.sig_reset.emit(self.halt_on_reset_cb.isChecked())

    def _on_coreinfo_clicked(self) -> None:
        if not self._coreinfo:
            QMessageBox.information(self, "Core info",
                                    "Halt the core to read its ID/config CSRs.")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Core info")
        col = QVBoxLayout(dlg)
        view = QTextBrowser()
        view.setHtml(_coreinfo_html(self._coreinfo))
        col.addWidget(view)

        btns = QHBoxLayout()
        copy_btn = QPushButton("Copy")
        copy_btn.setToolTip(
            "Copy this as plain text -- tool version and link settings included,\n"
            "so it can be pasted straight into a bug report.")

        def _copy():
            QApplication.clipboard().setText(
                _coreinfo_text(self._coreinfo, self._env_summary()))
            # Confirm in place. Without feedback there is no way to tell a
            # successful copy from a dead button.
            copy_btn.setText("Copied ✓")
            QTimer.singleShot(1200, lambda: copy_btn.setText("Copy"))

        copy_btn.clicked.connect(_copy)
        btns.addWidget(copy_btn)
        btns.addStretch(1)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dlg.accept)
        btns.addWidget(close_btn)
        col.addLayout(btns)

        dlg.resize(430, 580)
        dlg.exec()

    def _env_summary(self) -> list:
        """Tool version and link settings, for a support paste.

        A core-info dump on its own rarely explains a report: which link the
        user was on, and at what speed, is usually the missing half.
        """
        key = self.transport_combo.currentData() or "uart"
        transport, _adapter = split_link_key(key)
        speed = {
            "jtag": lambda: f"tck={self.jtag_freq_combo.currentText()}",
            "i2c": lambda: (f"addr={self.i2c_addr_edit.text()} "
                            f"speed={self.i2c_speed_combo.currentText()}"),
        }.get(transport, lambda: f"baud={self.baud_combo.currentText()}")()
        # currentData, not currentText: the combo *displays* the device
        # description and USB ids too, which is noise in a paste. The FT232H
        # links pick the chip by USB id and use no port, so naming one would mislead.
        port = "" if key in LIBUSB_KEYS else \
            f"  port={self.port_combo.currentData() or 'auto'}"
        return [
            f"arvern-minidebug {__version__}  ·  Python {platform.python_version()}"
            f"  ·  {platform.platform(terse=True)}",
            f"link: {self.transport_combo.currentText()}{port}  {speed}",
        ]

    def _on_memory(self, addr: int, data: bytes) -> None:
        self._last_mem = (addr, data)
        self.mem_view.setPlainText(_hexdump(addr, data, self.mem_width_group.checkedId()))

    def _on_mem_width(self, _width: int) -> None:
        # Re-render the current dump at the new word size; no re-read needed.
        if self._last_mem is not None:
            addr, data = self._last_mem
            self.mem_view.setPlainText(_hexdump(addr, data, self.mem_width_group.checkedId()))

    def _on_csrs(self, values: dict) -> None:
        """Show read values; a full sweep also hides what this build lacks."""
        for addr, v in values.items():
            if addr in self._csr_row:
                self._csr_values[addr] = v
                self._show_csr(addr, v)
        if not all(addr in values for addr, _ in CSRS):
            return                          # a single write's read-back
        cfg = values.get(0xFFF)
        for head, rows in self._csr_sections:
            shown = 0
            for row in rows:
                addr = self._csr_addr_at[row]
                hide = values[addr] is None or not csr_in_build(addr, cfg)
                self.csr_table.setRowHidden(row, hide)
                shown += not hide
            self.csr_table.setRowHidden(head, shown == 0)

    def _clear_csrs(self) -> None:
        self._csr_values = {}
        self._csr_updating = True
        try:
            for row in self._csr_addr_at:
                self.csr_table.item(row, 2).setText("--------")
                self.csr_table.item(row, 3).setText("")
        finally:
            self._csr_updating = False
        for row in range(self.csr_table.rowCount()):
            self.csr_table.setRowHidden(row, False)

    # -- RTT terminal ---------------------------------------------------------
    def _set_rtt_attached(self, on: bool, can_send: bool = False) -> None:
        self._rtt_attached = on
        self.rtt_attach_btn.setText("Detach" if on else "Attach")
        self.rtt_addr_edit.setEnabled(not on)
        self.rtt_in.setEnabled(on and can_send)
        self.rtt_send_btn.setEnabled(on and can_send)
        if not on:
            self.rtt_status_lbl.setText("not attached")

    def _on_rtt_attach_clicked(self) -> None:
        if self._rtt_attached:
            self._rtt_timer.stop()
            self._rtt_poll_inflight = False
            self.sig_rtt_detach.emit()
            return
        text = self.rtt_addr_edit.text().strip()
        if text:
            try:
                addr = int(text, 0)
            except ValueError:
                self._log(f"RTT: bad address {text!r}")
                return
        else:
            # Prefer the symbol from the loaded ELF: one lookup instead of up to
            # 32 KiB of scan reads, and it cannot latch onto a stale copy.
            addr = None
            if self._variables:
                for a, _sz, name in self._variables.variables():
                    if name == "_SEGGER_RTT":
                        addr = a
                        break
        self.sig_rtt_attach.emit(addr)

    def _on_rtt_status(self, info) -> None:
        if not info:
            self._rtt_timer.stop()
            self._rtt_poll_inflight = False
            self._set_rtt_attached(False)
            return
        self._set_rtt_attached(True, can_send=info.get("can_send", False))
        self.rtt_status_lbl.setText(
            f"attached at 0x{info['cb']:08x} -- {info['up']} up, {info['down']} down")
        self._rtt_poll_inflight = False
        self._rtt_timer.start()

    def _on_rtt_tick(self) -> None:
        if self._rtt_poll_inflight:
            return          # skip this tick rather than queue work on a slow link
        self._rtt_poll_inflight = True
        self.sig_rtt_poll.emit()

    def _on_rtt_text(self, text: str) -> None:
        self._rtt_poll_inflight = False     # every poll acks, even an empty one
        if not text:
            return
        # insertPlainText, NOT appendPlainText: RTT delivers arbitrary chunks and
        # append adds a newline per call, which would break one target line into
        # several. Follow the tail only when the user is already at the bottom,
        # so scrolling back to read something does not keep yanking them away.
        bar = self.rtt_out.verticalScrollBar()
        at_end = bar.value() >= bar.maximum() - 4
        cursor = self.rtt_out.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.insertText(text)
        if at_end:
            bar.setValue(bar.maximum())

    def _on_rtt_send(self) -> None:
        text = self.rtt_in.text()
        if not text:
            return
        self.rtt_in.clear()
        self.sig_rtt_send.emit(text + "\n")

    def _on_code(self, addr: int, data: bytes) -> None:
        # SBA PC-window result (used only when no ELF is loaded to disassemble).
        self._code_addr = addr
        self._code_data = data
        self._rebuild_code()

    def _on_code_double_clicked(self, item) -> None:
        self._toggle_bp(item.data(Qt.UserRole))

    def _toggle_bp(self, addr) -> None:
        if addr is None:                 # a source-header / label row
            return
        if not (self._connected and self._halted):
            self._log("halt the core to set breakpoints")
            return
        self.sig_toggle_breakpoint.emit(int(addr))

    def _toggle_bp_at_selection(self) -> None:
        item = self.code_list.currentItem()
        if item is not None:
            self._toggle_bp(item.data(Qt.UserRole))

    def _on_code_context_menu(self, pos) -> None:
        item = self.code_list.itemAt(pos)
        if item is None:
            return
        addr = item.data(Qt.UserRole)
        if addr is None or not (self._connected and self._halted):
            return
        menu = QMenu(self)
        run_here = menu.addAction("Run to here")
        toggle = menu.addAction("Clear breakpoint" if addr in self._breakpoints
                                else "Set breakpoint")
        chosen = menu.exec(self.code_list.mapToGlobal(pos))
        if chosen is run_here:
            self.sig_run_to.emit(int(addr))
        elif chosen is toggle:
            self.sig_toggle_breakpoint.emit(int(addr))

    def _on_breakpoints(self, addrs) -> None:
        self._breakpoints = set(addrs)
        for addr, item in self._code_rows.items():
            item.setIcon(self._bp_icon if addr in self._breakpoints else self._blank_icon)
        self._refresh_nav_breakpoints()

    def _on_watch_clicked(self) -> None:
        try:
            addr = int(self.mem_addr_edit.text(), 0)
        except ValueError:
            self._on_error("memory address must be a hex/int value")
            return
        # Size follows the 8/16/32-bit selector, so the value renders at the width
        # the user is actually looking at. From the ELF picker it comes from the
        # symbol instead.
        size = self.mem_width_group.checkedId()
        self.sig_toggle_watchpoint.emit(addr, size if size > 0 else 4,
                                        self._watch_access())

    def _watch_access(self) -> str:
        """Access a new row is preloaded with. Rows are added with break OFF, so
        this is only what the Break-on column starts from once it is armed."""
        return "rw"

    def _on_watchpoints(self, wps) -> None:
        # ``wps`` is {addr: access} from the controller (a bare set is treated as
        # rw, for older callers/tests).
        # ``wps`` is {addr: {"access":.., "enabled":..}}; a bare set or {addr:access}
        # (older callers/tests) is treated as enabled read+write.
        norm = {}
        src = wps.items() if isinstance(wps, dict) else ((a, "rw") for a in wps)
        for a, v in src:
            if isinstance(v, dict):
                norm[a] = (v.get("access", "rw"), v.get("enabled", True))
            else:
                norm[a] = (v, True)
        self._watchpoints = set(norm)
        self._wp_access = {a: acc for a, (acc, _en) in norm.items()}
        self._wp_enabled = {a: en for a, (_acc, en) in norm.items()}
        # Rebuild the per-row extras from this update, so removed rows drop out
        # (a stale live=True would keep the live timer ticking at nothing).
        self._wp_size = {a: s for a, s in self._wp_size.items() if a in norm}
        self._wp_live = {a: on for a, on in self._wp_live.items() if a in norm}
        self._wp_can_arm = {a: ok for a, ok in self._wp_can_arm.items() if a in norm}
        if isinstance(wps, dict):
            for a, v in wps.items():
                if isinstance(v, dict):
                    self._wp_size[a] = v.get("size", 4)
                    self._wp_live[a] = bool(v.get("live"))
                    self._wp_can_arm[a] = bool(v.get("can_arm", True))
        for a in list(self._wp_vals):
            if a not in norm:
                del self._wp_vals[a]          # drop values for removed entries
        self._sync_wp_live_timer()
        self._render_watch_list(norm)

    def _refresh_watch_list(self) -> None:
        """Re-render from the cached model (used after a live poll)."""
        self._render_watch_list({a: (self._wp_access.get(a, "rw"),
                                     self._wp_enabled.get(a, True))
                                 for a in self._watchpoints})

    _WP_MODES = (("off", "disabled"), ("r", "read"), ("w", "write"),
                 ("rw", "read + write"))

    def _render_watch_list(self, norm) -> None:
        # Rebuild only when the STRUCTURE changed. Any re-emit of the watchpoint
        # set would otherwise recreate every row -- destroying an open Break-on
        # dropdown mid-click and cancelling an in-progress value edit. Values are
        # not part of the signature; they update in place.
        sig = tuple(sorted((a, acc, en, bool(self._wp_live.get(a)))
                           for a, (acc, en) in norm.items()))
        if sig == self._wp_render_sig and self.wp_table.rowCount() == len(norm):
            self._update_wp_values()
            return
        self._wp_render_sig = sig
        self._updating_wp_table = True
        try:
            self.wp_table.setRowCount(0)
            for a in sorted(norm):
                acc, en = norm[a]
                row = self.wp_table.rowCount()
                self.wp_table.insertRow(row)

                ro = Qt.ItemIsEnabled | Qt.ItemIsSelectable
                addr_item = QTableWidgetItem(f"0x{a:08x}")
                addr_item.setData(Qt.UserRole, a)
                addr_item.setFlags(ro)
                self.wp_table.setItem(row, WP_ADDR, addr_item)
                name = self._name_suffix(a).strip(" ()")
                name_item = QTableWidgetItem(name)
                name_item.setFlags(ro)
                self.wp_table.setItem(row, WP_NAME, name_item)
                size_item = QTableWidgetItem(str(self._wp_size.get(a, 4) or 4))
                size_item.setFlags(ro)
                size_item.setToolTip(
                    "bytes -- from the ELF symbol, or the 8/16/32-bit selector")
                self.wp_table.setItem(row, WP_SIZE, size_item)

                combo = QComboBox()
                for code, label in self._WP_MODES:
                    combo.addItem(label, code)
                cur = acc if en else "off"
                combo.setCurrentIndex(max(0, [c for c, _ in self._WP_MODES].index(cur)))
                combo.currentIndexChanged.connect(
                    lambda _i, addr=a, cb=combo: self._on_wp_mode_changed(addr, cb))
                self.wp_table.setCellWidget(row, WP_BREAK, combo)

                live_item = QTableWidgetItem()
                live_item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled
                                   | Qt.ItemIsSelectable)
                live_item.setCheckState(
                    Qt.Checked if self._wp_live.get(a) else Qt.Unchecked)
                self.wp_table.setItem(row, WP_LIVE, live_item)

                v = self._wp_vals.get(a)
                width = self._wp_value_digits(a)
                txt = "" if v is None else f"0x{v:0{width}x}"
                self._wp_last_text[a] = txt
                val_item = QTableWidgetItem(txt)
                val_item.setFlags(ro | Qt.ItemIsEditable)
                tip = "double-click to type a new value (written to memory)"
                if (self._wp_size.get(a, 4) or 4) > 8:
                    tip = f"first 8 of {self._wp_size[a]} bytes\n" + tip
                val_item.setToolTip(tip)
                self.wp_table.setItem(row, WP_VALUE, val_item)
        finally:
            self._updating_wp_table = False
        self._fit_wp_value_column()
        self._sync_wp_mode_editable()

    def _wp_value_digits(self, addr) -> int:
        """Hex digits shown for a row. A poll reads at most 8 bytes of a larger
        struct or array, so show those only, not zeros for bytes never read."""
        return min(self._wp_size.get(addr, 4) or 4, 8) * 2

    def _fit_wp_value_column(self) -> None:
        """Widen Value when a wider variable is added, so its digits are not elided.

        Grows only, and only for a size not seen before: a width the user dragged
        is kept.
        """
        digits = max((self._wp_value_digits(a) for a in self._watchpoints), default=0)
        if digits <= self._wp_fit_digits:
            return
        self._wp_fit_digits = digits
        need = self.wp_table.fontMetrics().horizontalAdvance("0x" + "0" * digits) + 24
        if need > self.wp_table.columnWidth(WP_VALUE):
            self.wp_table.setColumnWidth(WP_VALUE, need)

    def _sync_wp_mode_editable(self) -> None:
        """Break-on is halt-only: arming or re-aiming a trigger writes tdata1/tdata2
        over abstract access, which the DM refuses while the hart runs. Grey the
        combos out and say why, rather than letting the click fail in the log.

        Live and Value stay editable: both go over SBA, which works on a running
        hart, so they are genuinely available when Break-on is not.
        """
        halted_ok = self._connected and self._halted
        n_trig = (self._coreinfo or {}).get("triggers")
        for r in range(self.wp_table.rowCount()):
            cb = self.wp_table.cellWidget(r, WP_BREAK)
            key = self.wp_table.item(r, WP_ADDR)
            if cb is None or key is None:
                continue
            addr = key.data(Qt.UserRole)
            can_arm = self._wp_can_arm.get(addr, True)
            on = halted_ok and can_arm
            if not halted_ok:
                tip = "halt the hart to arm or change a break"
            elif not can_arm:
                tip = (f"all {n_trig} hardware triggers are in use"
                       if n_trig else "no hardware trigger available")
                tip += " -- free one, or use Live instead (it needs no trigger)"
            else:
                tip = ""
            cb.setEnabled(on)
            cb.setToolTip(tip)
            # Qt does not reliably grey a styled combo's text when disabled.
            cb.setStyleSheet("" if on else f"QComboBox {{ color: {theme.MUTED}; }}")

    def _on_wp_mode_changed(self, addr, combo) -> None:
        if self._updating_wp_table:
            return                      # a refill, not a user choice
        self.sig_set_wp_mode.emit(int(addr), combo.currentData())

    def _on_wp_item_changed(self, item) -> None:
        """Live checkbox (col 3) and hand-typed values (col 4)."""
        if self._updating_wp_table:
            return
        addr = self.wp_table.item(item.row(), WP_ADDR).data(Qt.UserRole)
        if item.column() == WP_LIVE:
            on = item.checkState() == Qt.Checked
            self._wp_live[addr] = on
            self.sig_set_wp_live.emit(int(addr), on)
            self._sync_wp_live_timer()
            return
        if item.column() != WP_VALUE:
            return
        if item.text() == self._wp_last_text.get(addr):
            return                    # unchanged text -> nothing was typed
        if not self._connected:
            self._on_error("connect before writing a value")
            self._update_wp_values()                  # put the old text back
            return
        # Same width the poll reads (<= 8 bytes): writing the full size of an
        # array/struct would zero every byte the cell never showed.
        size = min(self._wp_size.get(addr, 4) or 4, 8)
        try:
            val = int(item.text().strip(), 0) & ((1 << (size * 8)) - 1)
        except ValueError:
            self._on_error(f"'{item.text()}' is not a valid integer value")
            self._update_wp_values()                  # revert to the real value
            return
        self.sig_write_mem.emit(addr, val.to_bytes(size, "little"))
        # Read every row back so the cell shows what actually landed, not what
        # was typed -- a read-only or unmapped address must not look written.
        self.sig_poll_watchpoints.emit(True, True)

    def _selected_wp_addr(self):
        row = self.wp_table.currentRow()
        if row < 0:
            return None
        return self.wp_table.item(row, WP_ADDR).data(Qt.UserRole)

    def _on_wp_remove_clicked(self) -> None:
        addr = self._selected_wp_addr()
        if addr is None:
            self._on_error("select a row to remove")
            return
        self.sig_toggle_watchpoint.emit(int(addr), 1, "rw")   # toggle off = remove

    def _on_watch_context_menu(self, pos) -> None:
        """Just Remove now -- break mode and live are editable columns, so a menu
        duplicating them would be a second way to set the same two facts."""
        item = self.wp_table.itemAt(pos)
        if item is None:
            return
        addr = self.wp_table.item(item.row(), WP_ADDR).data(Qt.UserRole)
        menu = QMenu(self)
        remove = menu.addAction("Remove")
        if menu.exec(self.wp_table.mapToGlobal(pos)) is remove:
            self.sig_toggle_watchpoint.emit(int(addr), 1, "rw")

    def _on_halt_cause(self, info) -> None:
        """Turn dcsr.cause + dpc into a human 'why did we stop' line, and flag the
        watchpoint that fired. The mcontrol6 ``hit0`` bit (read by the controller,
        arriving as ``wp_addr``) names the exact watchpoint even with several
        armed; without it (older core / no hit) we fall back to the single-active
        case or list the candidates by pc."""
        cause, pc = info.get("cause"), info.get("pc", 0)
        wp_hit = info.get("wp_addr")                       # exact fired wp (from hit0)
        self._highlight_fired_watchpoint(None)             # clear any prior flag
        if cause == 3:
            msg = "halted: halt request"
        elif cause == 4:
            msg = "halted: single-step"
        elif cause == 5:
            msg = "halted: reset-halt"
        elif cause == 1:                                   # ebreak
            if pc in self._breakpoints:
                msg = f"halted: breakpoint @ 0x{pc:08x}{self._describe_pc(pc)}"
            else:                                          # dcsr.ebreakm is set globally
                msg = f"halted: firmware ebreak @ 0x{pc:08x}{self._describe_pc(pc)}"
        elif cause == 2:                                   # trigger
            if pc in self._breakpoints:
                msg = f"halted: breakpoint @ 0x{pc:08x}{self._describe_pc(pc)}"
            elif wp_hit is not None:                       # hit0 pinned the exact one
                self._highlight_fired_watchpoint(wp_hit)
                msg = (f"halted: watchpoint 0x{wp_hit:08x}{self._name_suffix(wp_hit)} "
                       f"— access at pc 0x{pc:08x}{self._describe_pc(pc)}")
            elif len(self._watchpoints) == 1:
                wa = next(iter(self._watchpoints))
                self._highlight_fired_watchpoint(wa)
                msg = (f"halted: watchpoint 0x{wa:08x}{self._name_suffix(wa)} "
                       f"— access at pc 0x{pc:08x}{self._describe_pc(pc)}")
            elif self._watchpoints:
                cand = ", ".join(f"0x{a:08x}{self._name_suffix(a)}"
                                 for a in sorted(self._watchpoints))
                msg = (f"halted: watchpoint — access at pc 0x{pc:08x}"
                       f"{self._describe_pc(pc)}; active: {cand}")
            else:
                msg = f"halted: trigger @ 0x{pc:08x}{self._describe_pc(pc)}"
        else:
            msg = f"halted (dcsr.cause={cause})"
        self._log(msg)
        self.halt_reason_lbl.setText(msg)

    def _describe_pc(self, pc) -> str:
        """`in <func> (<file>:<line>)` context for a pc, from ELF symbols/DWARF."""
        bits = []
        if self._symbols:
            sym = self._symbols.resolve(pc)
            if sym:
                bits.append(sym)
        if self._smap:
            loc = self._smap.loc(pc)
            if loc:
                bits.append(f"{loc[0].rsplit('/', 1)[-1]}:{loc[1]}")   # basename:line
        return f" (in {', '.join(bits)})" if bits else ""

    def _name_suffix(self, addr) -> str:
        """`  <var>` if a loaded ELF places a variable at ``addr``, else ``""``."""
        if self._variables:
            name = self._variables.resolve(addr)
            if name:
                return f"  {name}"
        return ""

    def _highlight_fired_watchpoint(self, addr) -> None:
        self._updating_wp_table = True       # recolouring is not a user edit
        try:
            self._highlight_fired_rows(addr)
        finally:
            self._updating_wp_table = False

    def _highlight_fired_rows(self, addr) -> None:
        for r in range(self.wp_table.rowCount()):
            key = self.wp_table.item(r, WP_ADDR)
            hit = addr is not None and key is not None and key.data(Qt.UserRole) == addr
            for c in range(self.wp_table.columnCount()):
                cell = self.wp_table.item(r, c)
                if cell is not None:
                    cell.setBackground(_PC_COLOR if hit else QBrush())
                    cell.setForeground(QColor(Qt.black) if hit else QBrush())

    # -- ELF variables (memory view) ------------------------------------------
    def _refresh_var_list(self) -> None:
        """Repopulate the name-only picker from the loaded ELF, applying the filter."""
        self.var_list.clear()
        if not self._variables:
            self.var_count_lbl.setText("no ELF loaded")
            return
        needle = self.var_filter.text().strip().lower()
        shown = 0
        for addr, size, name in self._variables.variables():
            if needle and needle not in name.lower():
                continue
            item = QListWidgetItem(name)
            item.setData(Qt.UserRole, (addr, size))
            item.setToolTip(f"0x{addr:08x}  {size} byte(s)")
            self.var_list.addItem(item)
            shown += 1
        total = len(self._variables)
        self.var_count_lbl.setText(
            f"{shown} of {total}" if needle else f"{total} symbols")

    def _selected_var(self):
        """`(addr, size)` of the selected variable, or ``None``."""
        item = self.var_list.currentItem()
        return None if item is None else item.data(Qt.UserRole)

    def _on_var_selected(self) -> None:
        # Aim the Addr/Len fields at this symbol so Read/Write/Add-to-watch-list act on it.
        sel = self._selected_var()
        if sel is None:
            return
        addr, size = sel
        self.mem_addr_edit.setText(f"0x{addr:08x}")
        if size:
            self.mem_len_spin.setValue(max(1, min(size, self.mem_len_spin.maximum())))

    def _on_var_double_clicked(self, item) -> None:
        addr, _size = item.data(Qt.UserRole)
        if self._connected:
            self.sig_read_mem.emit(addr, self.mem_len_spin.value())

    def _on_var_context_menu(self, pos) -> None:
        """Right-click a symbol to start watching it -- the picker's whole job."""
        item = self.var_list.itemAt(pos)
        if item is None:
            return
        addr, size = item.data(Qt.UserRole)
        already = addr in self._watchpoints
        menu = QMenu(self)
        add = menu.addAction("Remove from watch list" if already else "Add to watch list")
        menu.addSeparator()
        dump = menu.addAction("Show in hex dump")
        chosen = menu.exec(self.var_list.mapToGlobal(pos))
        if chosen is dump:
            if self._connected:
                self.sig_read_mem.emit(addr, max(self.mem_len_spin.value(), size or 4))
        elif chosen is add:
            # Watch the whole symbol: its size drives a NAPOT range so an access to
            # any byte fires, not just the first word.
            self.sig_toggle_watchpoint.emit(addr, size or 4, self._watch_access())

    def _sync_wp_live_timer(self) -> None:
        """Run the timer only while something is actually being watched live."""
        want = self._connected and any(self._wp_live.values())
        if want and not self._wp_live_timer.isActive():
            self._wp_live_timer.start()
        elif not want and self._wp_live_timer.isActive():
            self._wp_live_timer.stop()
            self._wp_poll_inflight = False

    def _stop_var_live(self) -> None:
        """Stop live polling (disconnect / error). Left to the user to re-arm:
        silently resuming against a broken link just re-floods the log."""
        if self._wp_live_timer.isActive():
            self._wp_live_timer.stop()
        self._wp_poll_inflight = False

    def _on_wp_live_tick(self) -> None:
        if not self._connected:
            self._stop_var_live()
            return
        # Don't stack sweeps: on a slow link a poll can outlast its interval.
        if self._wp_poll_inflight:
            return
        if not any(self._wp_live.values()):
            self._wp_live_timer.stop()
            return
        self._wp_poll_inflight = True
        self.sig_poll_watchpoints.emit(True, False)

    def _on_wp_values(self, values) -> None:
        self._wp_poll_inflight = False
        self._wp_vals.update(values)
        self._update_wp_values()
        # One last repaint after the fade window, so a value that changed just
        # before polling stopped does not stay lit forever.
        QTimer.singleShot(int(_WP_FADE_S * 1000) + 50, self._update_wp_values)

    def _update_wp_values(self) -> None:
        """Write just the Value column, in place.

        Deliberately NOT a re-render: rebuilding the rows would recreate the
        Break-on combo, so an open dropdown vanished the moment the next poll
        landed -- which at 2 Hz is "as soon as I move the mouse". It would also
        cancel an in-progress value edit.
        """
        if self.wp_table.state() == QAbstractItemView.EditingState:
            return                              # don't overwrite what is being typed
        now = time.monotonic()
        self._updating_wp_table = True
        try:
            for r in range(self.wp_table.rowCount()):
                key = self.wp_table.item(r, WP_ADDR)
                cell = self.wp_table.item(r, WP_VALUE)
                if key is None or cell is None:
                    continue
                a = key.data(Qt.UserRole)
                if a not in self._wp_vals:
                    continue
                v = self._wp_vals[a]
                width = self._wp_value_digits(a)
                txt = "" if v is None else f"0x{v:0{width}x}"
                if txt != self._wp_last_text.get(a) and self._wp_last_text.get(a) is not None:
                    # Alternate the shade on each change: a value moving every poll
                    # would otherwise stay lit continuously, which says no more than
                    # staying plain. Alternating makes "changing constantly" and
                    # "changed once, just now" look different.
                    self._wp_changed_at[a] = now
                    self._wp_flip[a] = not self._wp_flip.get(a, False)
                self._wp_last_text[a] = txt
                cell.setText(txt)
                age = now - self._wp_changed_at.get(a, -1e9)
                cell.setForeground(
                    (_CHANGED_ALT if self._wp_flip.get(a) else _CHANGED_COLOR)
                    if age < _WP_FADE_S else QBrush())
        finally:
            self._updating_wp_table = False

    # -- Navigate tab ----------------------------------------------------------
    def _focus_code(self, addr) -> None:
        """Scroll + select the code-view row for ``addr`` (used by the nav lists)."""
        if addr not in self._code_rows and self._prog_insns and self._code_mode == "none":
            self.code_asm_rb.setChecked(True)   # a hidden code view can't be focused
            self._set_code_mode()
        item = self._code_rows.get(addr)
        if item is not None:
            self.code_list.setCurrentItem(item)
            self.code_list.scrollToItem(item, QAbstractItemView.PositionAtCenter)

    def _on_nav_clicked(self, item) -> None:
        addr = item.data(Qt.UserRole)
        if addr is not None:
            self._focus_code(int(addr))

    def _refresh_nav_breakpoints(self) -> None:
        self.nav_bp_list.clear()
        for addr in sorted(self._breakpoints):
            text = f"0x{addr:08x}"
            if self._symbols:
                sym = self._symbols.resolve(addr)
                if sym:
                    text += f"  {sym}"
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, addr)
            self.nav_bp_list.addItem(item)

    def _refresh_nav_functions(self) -> None:
        self.nav_fn_list.clear()
        if not self._symbols:
            return
        filt = self.nav_fn_filter.text().strip().lower()
        for addr, _size, name in self._symbols.functions():
            if filt and filt not in name.lower():
                continue
            item = QListWidgetItem(f"{name:<26} 0x{addr:08x}")
            item.setData(Qt.UserRole, addr)
            self.nav_fn_list.addItem(item)

    def _rebuild_code(self) -> None:
        """Render the code list: the whole loaded program if available, else the
        last PC window. Builds the addr->row map used for PC highlight + search."""
        self.code_list.clear()
        self._code_rows = {}
        self._pc_item = None
        if self._code_mode == "none":
            return
        insns = self._prog_insns
        if insns is None:
            if not self._code_data:
                return
            try:
                insns = disassemble(self._code_data, self._code_addr)
            except DisasmUnavailable as exc:
                self.code_list.addItem(str(exc))
                return
        show_src = self._code_mode == "casm" and bool(self._smap)
        indent = "    " if show_src else ""
        last_loc = None
        for insn in insns:
            if self._symbols:
                name = self._symbols.label(insn.addr)
                if name:
                    hdr = QListWidgetItem(f"{name}:")
                    bold = QFont(self.code_list.font())
                    bold.setBold(True)
                    hdr.setFont(bold)
                    hdr.setForeground(_SYM_COLOR)
                    hdr.setFlags(Qt.ItemIsEnabled)
                    self.code_list.addItem(hdr)
            if show_src:
                loc = self._smap.loc(insn.addr)
                if loc and loc != last_loc:
                    fname, line = loc
                    text = self._smap.source_line(fname, line)
                    hdr = QListWidgetItem(f"{os.path.basename(fname)}:{line}   {(text or '').strip()}")
                    hdr.setForeground(_SRC_COLOR)
                    hdr.setFlags(Qt.ItemIsEnabled)  # non-selectable source label
                    self.code_list.addItem(hdr)
                    last_loc = loc
            raw = " ".join(f"{b:02x}" for b in insn.data)
            item = QListWidgetItem(f"{indent}{insn.addr:08x}:  {raw:<12} {insn.text}")
            item.setData(Qt.UserRole, insn.addr)
            if insn.addr in self._breakpoints:
                item.setIcon(self._bp_icon)
            self.code_list.addItem(item)
            self._code_rows[insn.addr] = item
        self._highlight_pc()

    def _highlight_pc(self) -> None:
        """Move the pc highlight to the current pc row and scroll it into view."""
        if self._pc_item is not None:
            self._pc_item.setBackground(QBrush())
            self._pc_item.setForeground(QBrush())
            self._pc_item = None
        item = self._code_rows.get(self._pc)
        if item is not None:
            item.setBackground(_PC_COLOR)
            item.setForeground(QColor(Qt.black))
            self._pc_item = item
            self.code_list.scrollToItem(item, QAbstractItemView.PositionAtCenter)

    def _on_code_search(self) -> None:
        query = self.code_search.text().strip().lower()
        n = self.code_list.count()
        if not query or n == 0:
            return
        start = self.code_list.currentRow() + 1
        for off in range(n):
            row = (start + off) % n
            if query in self.code_list.item(row).text().lower():
                self.code_list.setCurrentRow(row)
                self.code_list.scrollToItem(
                    self.code_list.item(row), QAbstractItemView.PositionAtCenter)
                return
        self._log(f"code search: '{query}' not found")

    def _clear_code(self) -> None:
        # Drop the pc highlight; keep an ELF-derived listing so it stays
        # browsable (even while the hart runs). A stale PC window is cleared.
        if self._pc_item is not None:
            self._pc_item.setBackground(QBrush())
            self._pc_item.setForeground(QBrush())
            self._pc_item = None
        if self._prog_insns is None:
            self._code_data = b""
            self.code_list.clear()
            self._code_rows = {}

    def _on_loaded(self, path: str) -> None:
        """From a just-loaded ELF (host-side): disassemble the whole program and
        build the DWARF source map, so the entire code is scrollable."""
        self._smap = None
        self._symbols = None
        self._variables = None
        self._prog_insns = None
        try:
            with open(path, "rb") as fh:
                is_elf = fh.read(4) == b"\x7fELF"
            if is_elf:
                self._smap = SourceMap.from_elf(path)
                self._symbols = SymbolTable.from_elf(path)
                self._variables = VariableTable.from_elf(path)
                if self._variables:
                    self._log(f"variables: {len(self._variables)} data symbols")
                if self._smap:
                    self._log(f"source map: {len(self._smap)} line entries "
                              f"(C & Assembler view available)")
                else:
                    self._log("no DWARF line info -- build with -g for the C & Assembler view")
                self._prog_insns = disassemble_elf(path)
                self._log(f"disassembled {len(self._prog_insns)} instructions")
        except Exception as exc:  # noqa: BLE001 - never let ELF parsing break the UI
            self._log(f"code view: {exc}")
        # If the ELF carries source info, show the richest view automatically.
        if self._smap:
            self._code_mode = "casm"
            self.code_casm_rb.setChecked(True)
        self._rebuild_code()
        self._refresh_nav_functions()
        self._refresh_var_list()

    def _on_load_progress(self, done: int, total: int, phase: str) -> None:
        self.load_bar.setMaximum(max(1, total))
        self.load_bar.setValue(done)
        pct = (100 * done // total) if total else 0
        self.load_phase_lbl.setText(f"{phase}: {done}/{total} B ({pct}%)")

    def _on_busy(self, busy: bool) -> None:
        self._busy = busy
        self._update_enabled()

    def _on_error(self, msg: str) -> None:
        # Stop live polling only when the POLL is what failed -- a failing link at
        # 2 Hz would bury the first real error. Any other error is unrelated, and
        # killing live watching for it silently loses the values you were watching.
        if msg.startswith("poll watchpoints"):
            self._stop_var_live()
        if msg.startswith("RTT poll"):
            # The ack never arrived, so the in-flight flag would wedge the timer
            # forever. Stop cleanly instead of ticking into a dead link.
            self._rtt_timer.stop()
            self._rtt_poll_inflight = False
        if msg.startswith("status poll"):
            # The link stopped answering (adapter unplugged, target powered off).
            # Polling on would block the worker for a timeout every tick; the hart
            # state is now unknown, so stop showing RUNNING. Disconnect still works.
            self._poll_timer.stop()
            self._status_poll_inflight = False
            self._stop_var_live()
            self._rtt_timer.stop()
            self._rtt_poll_inflight = False
            self._set_hart_badge(None)
            self.status_lbl.setText("link lost  ·  Disconnect, then reconnect")
            self._set_conn_dot(theme.RED)
        if self._connecting:               # the pending connect failed -> clear the "connecting …" UI
            self._connecting = False
            self.status_lbl.setText("connection failed")
            self._set_conn_dot(theme.RED)
        self._log(f"ERROR: {msg}")

    def _on_log_debug_toggled(self, on: bool) -> None:
        """Attach/detach the logging bridge. Detaching restores whatever level
        the process started with, so -v/-vv on the command line still wins."""
        lg = logging.getLogger("arvern_debug")
        if on:
            if self._log_bridge is None:
                self._log_bridge = _LogBridge(self.sig_log_record.emit)
            lg.addHandler(self._log_bridge)
            self._log_prev_level = lg.level
            lg.setLevel(logging.DEBUG)
            self._log("debug log enabled -- tracebacks will appear here")
        else:
            if self._log_bridge is not None:
                lg.removeHandler(self._log_bridge)
                lg.setLevel(self._log_prev_level)
            # Symmetric with the enable message: silence on the way out reads as
            # "the click did nothing", which is exactly the wrong impression for
            # a toggle whose whole job is controlling how much you get told.
            self._log("debug log disabled")

    def _log(self, msg: str) -> None:
        # Preserve newlines: a traceback collapsed onto one line by appendHtml is
        # unreadable, which would defeat the point of logging it at all.
        body = _esc(msg).replace("\n", "<br>").replace(" ", "&nbsp;") \
            if "\n" in msg else _esc(msg)
        self.log_view.appendHtml(
            f'<span style="color:{theme.log_color(msg)}; white-space:pre">{body}</span>')

    # -- enable/disable by state ----------------------------------------------
    def _update_enabled(self) -> None:
        live = self._connected and not self._busy
        self.connect_btn.setEnabled(not self._busy)
        self.port_combo.setEnabled(not self._connected and not self._busy)
        self.baud_combo.setEnabled(not self._connected and not self._busy)
        self.refresh_btn.setEnabled(not self._connected and not self._busy)
        self.halt_btn.setEnabled(live and not self._halted)
        self.resume_btn.setEnabled(live and self._halted)
        self.step_btn.setEnabled(live and self._halted)
        self.reset_btn.setEnabled(live)
        self.coreinfo_btn.setEnabled(self._coreinfo is not None)
        self.reg_table.setEnabled(self._connected and self._halted)
        self.reg_refresh_btn.setEnabled(live and self._halted)
        # SBA arbitrates for the core's data AHB port, so memory works on a
        # halted OR running hart -- these must NOT be gated on _halted, or the
        # whole memory view greys out exactly when live watching is useful.
        mem_ok = live
        self.mem_read_btn.setEnabled(mem_ok)
        self.mem_write_btn.setEnabled(mem_ok)
        # CSRs go through the abstract Access Register command, which IS halt-only.
        self.csr_read_btn.setEnabled(live and self._halted)
        # A data watchpoint *requires* a HW trigger (no software fallback exists),
        # so gate the Watch buttons on the core actually having one. triggers is
        # unknown until coreinfo is read on the first halt -> optimistic till then.
        wp_ok = live and self._halted and (self._coreinfo is None
                            or self._coreinfo.get("triggers", 0) > 0)
        self.mem_watch_btn.setEnabled(wp_ok)
        self.load_btn.setEnabled(live)
        self._sync_wp_mode_editable()

    # -- teardown -------------------------------------------------------------
    def closeEvent(self, event) -> None:
        # Drop the link on the worker, then stop its thread cleanly. Idempotent:
        # a second close must not re-run the teardown.
        if not self._closed:
            self._closed = True
            self._save_settings()
            # Timers first, so nothing new is queued behind the disconnect.
            self._poll_timer.stop()
            self._wp_live_timer.stop()
            self._rtt_timer.stop()
            if self._thread.isRunning():
                # Blocking, not a plain emit: a queued do_disconnect followed by
                # quit() can let the worker's loop exit before it ever runs --
                # SW breakpoint patches left in target RAM, port never closed.
                # This waits for whatever the worker is busy with (a load runs
                # to completion; dead-link I/O ends at the transport timeout).
                QMetaObject.invokeMethod(self._ctl, "do_disconnect",
                                         Qt.BlockingQueuedConnection)
            self._thread.quit()
            if not self._thread.wait(THREAD_STOP_MS):
                # Never destroy a running QThread (Qt aborts the process): detach
                # it from the window and keep it referenced until it finishes.
                keep_until_finished(self._thread, self._ctl)
        super().closeEvent(event)
