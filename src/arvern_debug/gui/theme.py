# -----------------------------------------------------------------------------
#          _    _           Family:    aRVern host tools
#         / \__/ \          Module:    arvern_debug.gui.theme
#        /   /\   \         --------------------------------------------
#    ===/   /=========      Copyright: (c) 2026, aRVern-dev
#      /   / RV \   \       Contact:   arvernsilicon@gmail.com
#     /___/______\___\      GitHub:    https://github.com/Arvern-Silicon
#
# SPDX-License-Identifier: BSD-3-Clause
# -----------------------------------------------------------------------------
"""Dark visual theme: palette, stylesheet, fonts, drawn icons and log colours.

Centralises the whole look so the rest of the GUI stays about behaviour. Colours
are keyed off the aRVern logo (orange accent, circuit-blue secondary).
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QPainter,
    QPen,
    QPixmap,
)

_RES = Path(__file__).parent / "resources"

# -- palette (aRVern dark) ----------------------------------------------------
BG      = "#1e1f22"   # window
BG2     = "#26282c"   # panels / tables / editors
BG3     = "#2f3237"   # inputs / buttons
BORDER  = "#3a3d42"
FG      = "#e6e7e9"
MUTED   = "#9aa0a6"
ACCENT  = "#e07a1e"   # aRVern orange
ACCENT2 = "#4a90d9"   # circuit blue
ACCENT_HI = "#f5923a"  # accent, hover
ACCENT_LO = "#b3600f"  # accent, pressed
ON_ACCENT = "#12130f"  # text that sits on an accent fill
GREEN   = "#3fb950"   # running
AMBER   = "#f0b000"   # halted
RED     = "#f85149"   # error
# Hover/pressed shades for the go/danger buttons (Start / Stop).
GREEN_HI = "#56c766"
GREEN_LO = "#2e8b3d"
RED_HI   = "#ff6a61"
RED_LO   = "#c9372f"
SELECT  = "#3a4658"   # selection background

# QColor forms used from widgets
C_PC       = QColor(ACCENT)                 # current-pc highlight (bg)
C_PC_FG    = QColor("#12130f")
C_CHANGED  = QColor(ACCENT)                 # changed register value (fg)
C_CHANGED2 = QColor("#f0a860")              # alternate shade: live values pulse
C_SRC      = QColor(ACCENT2)                # C source header lines
C_SYM      = QColor("#c98bdb")              # function-label lines
C_DISABLED = QColor(MUTED)


def logo_pixmap(width: int) -> QPixmap:
    """The aRVern logo scaled to ``width`` px (empty pixmap if the asset is gone)."""
    pm = QPixmap(str(_RES / "aRVern_light.png"))
    if pm.isNull():
        return pm
    return pm.scaledToWidth(width, Qt.SmoothTransformation)


def logo_icon() -> QIcon:
    p = _RES / "aRVern_light.png"
    return QIcon(str(p)) if p.exists() else QIcon()


def mono_font(size: int = 12) -> QFont:
    """A programming font: the first of a nice-to-have list that is installed,
    falling back to the platform monospace."""
    fams = set(QFontDatabase.families())
    for name in ("JetBrains Mono", "Fira Code", "Cascadia Code", "SF Mono", "Menlo"):
        if name in fams:
            f = QFont(name, size)
            f.setStyleHint(QFont.Monospace)
            return f
    f = QFont("monospace", size)
    f.setStyleHint(QFont.Monospace)
    return f


# -- drawn icons (crisp, theme-coloured; no external assets) -------------------
def _canvas(px: int = 18) -> tuple[QPixmap, QPainter]:
    pm = QPixmap(px, px)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    return pm, p


def _run_icon(kind: str, color: str = FG) -> QIcon:
    pm, p = _canvas()
    c = QColor(color)
    p.setPen(Qt.NoPen)
    p.setBrush(c)
    if kind == "halt":                       # two bars (pause)
        p.drawRoundedRect(4, 3, 3, 12, 1, 1)
        p.drawRoundedRect(11, 3, 3, 12, 1, 1)
    elif kind == "resume":                   # play triangle
        p.drawPolygon([_pt(5, 3), _pt(15, 9), _pt(5, 15)])
    elif kind == "step":                     # play + bar (step over)
        p.drawPolygon([_pt(3, 3), _pt(11, 9), _pt(3, 15)])
        p.drawRoundedRect(13, 3, 3, 12, 1, 1)
    elif kind == "reset":                    # circular arrow
        p.end()
        pm, p = _canvas()
        pen = QPen(c, 2)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawArc(3, 3, 12, 12, 60 * 16, 280 * 16)
        p.setPen(Qt.NoPen)
        p.setBrush(c)
        p.drawPolygon([_pt(13, 2), _pt(16, 6), _pt(11, 6)])   # arrowhead
    p.end()
    return QIcon(pm)


def _pt(x, y):
    from PySide6.QtCore import QPoint
    return QPoint(x, y)


def run_icons(color: str = FG) -> dict:
    return {k: _run_icon(k, color) for k in ("halt", "resume", "step", "reset")}


def glyph_icon(text: str, color: str = MUTED, px: int = 16) -> QIcon:
    """A monochrome glyph rendered as a small tab/label icon."""
    pm, p = _canvas(px)
    p.setPen(QColor(color))
    f = QFont()
    f.setPixelSize(px - 2)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignCenter, text)
    p.end()
    return QIcon(pm)


def dot_icon(color: str, px: int = 12) -> QIcon:
    pm, p = _canvas(px)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(color))
    p.drawEllipse(2, 2, px - 4, px - 4)
    p.end()
    return QIcon(pm)


# -- log line colouring -------------------------------------------------------
def log_color(line: str) -> str:
    low = line.lower()
    if low.startswith("error") or "fail" in low or "cmderr" in low:
        return RED
    if "watchpoint" in low or "breakpoint" in low or "halted:" in low:
        return AMBER
    if "connected" in low or "resumed" in low or "running" in low:
        return GREEN
    return FG


# -- stylesheet ---------------------------------------------------------------
def stylesheet() -> str:
    return f"""
    QWidget {{ background: {BG}; color: {FG}; }}
    QToolTip {{ background: {BG3}; color: {FG}; border: 1px solid {BORDER};
               padding: 4px; }}

    QGroupBox {{ background: {BG2}; border: 1px solid {BORDER}; border-radius: 8px;
                 margin-top: 10px; padding: 8px; }}
    QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 4px;
                        color: {MUTED}; font-weight: 600; }}

    QLabel {{ background: transparent; }}

    QPushButton {{ background: {BG3}; border: 1px solid {BORDER}; border-radius: 6px;
                   padding: 5px 12px; color: {FG}; }}
    QPushButton:hover {{ border-color: {ACCENT}; }}
    QPushButton:pressed {{ background: {SELECT}; }}
    QPushButton:disabled {{ color: {MUTED}; background: {BG2}; border-color: {BG3}; }}

    /* Primary action: the one button on a tab you actually came to press. */
    QPushButton[primary="true"] {{ background: {ACCENT}; color: {ON_ACCENT};
                   border: 1px solid {ACCENT}; border-radius: 6px;
                   padding: 8px 26px; font-weight: 700; letter-spacing: 0.5px; }}
    QPushButton[primary="true"]:hover {{ background: {ACCENT_HI};
                   border-color: {ACCENT_HI}; }}
    QPushButton[primary="true"]:pressed {{ background: {ACCENT_LO};
                   border-color: {ACCENT_LO}; }}
    QPushButton[primary="true"]:disabled {{ background: {BG3}; color: {MUTED};
                   border-color: {BG3}; font-weight: 700; }}

    /* Go / danger: the run-control pair. Colour carries the meaning, so Start
       and Stop are distinguishable at a glance rather than by reading them. */
    QPushButton[go="true"] {{ background: {GREEN}; color: {ON_ACCENT};
                   border: 1px solid {GREEN}; border-radius: 6px;
                   padding: 6px 20px; font-weight: 700; letter-spacing: 0.5px; }}
    QPushButton[go="true"]:hover {{ background: {GREEN_HI};
                   border-color: {GREEN_HI}; }}
    QPushButton[go="true"]:pressed {{ background: {GREEN_LO};
                   border-color: {GREEN_LO}; }}
    QPushButton[go="true"]:disabled {{ background: {BG3}; color: {MUTED};
                   border-color: {BG3}; font-weight: 700; }}

    QPushButton[danger="true"] {{ background: {RED}; color: {ON_ACCENT};
                   border: 1px solid {RED}; border-radius: 6px;
                   padding: 6px 20px; font-weight: 700; letter-spacing: 0.5px; }}
    QPushButton[danger="true"]:hover {{ background: {RED_HI};
                   border-color: {RED_HI}; }}
    QPushButton[danger="true"]:pressed {{ background: {RED_LO};
                   border-color: {RED_LO}; }}
    QPushButton[danger="true"]:disabled {{ background: {BG3}; color: {MUTED};
                   border-color: {BG3}; font-weight: 700; }}

    QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTextEdit, QListWidget,
    QTableWidget {{ background: {BG2}; border: 1px solid {BORDER};
                    border-radius: 6px; selection-background-color: {SELECT};
                    selection-color: {FG}; }}
    QLineEdit, QComboBox, QSpinBox {{ padding: 4px 6px; }}
    QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{ border-color: {ACCENT}; }}
    QComboBox::drop-down {{ border: none; width: 18px; }}
    QComboBox QAbstractItemView {{ background: {BG2}; border: 1px solid {BORDER};
                                   selection-background-color: {SELECT}; }}

    QTableWidget {{ gridline-color: {BORDER}; alternate-background-color: {BG3}; }}
    QTableWidget::item {{ padding: 2px 6px; }}
    QTableWidget::item:selected {{ background: {SELECT}; }}
    QHeaderView::section {{ background: {BG3}; color: {MUTED}; border: none;
                            border-bottom: 1px solid {BORDER}; padding: 4px 6px; }}
    QListWidget::item:selected {{ background: {SELECT}; color: {FG}; }}

    QTabWidget::pane {{ border: 1px solid {BORDER}; border-radius: 8px;
                        background: {BG2}; top: -1px; }}
    QTabBar::tab {{ background: transparent; color: {MUTED};
                    padding: 6px 12px; margin-right: 2px;
                    border-top-left-radius: 6px; border-top-right-radius: 6px; }}
    QTabBar::tab:selected {{ color: {FG}; background: {BG2};
                             border-bottom: 2px solid {ACCENT}; }}
    QTabBar::tab:hover {{ color: {FG}; }}

    QRadioButton, QCheckBox {{ background: transparent; spacing: 6px; }}
    QCheckBox::indicator, QRadioButton::indicator {{ width: 14px; height: 14px; }}
    QCheckBox::indicator {{ border: 1px solid {BORDER}; border-radius: 3px;
                            background: {BG3}; }}
    QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
    /* item-view check boxes (watch table Live): the native macOS style draws none
       once the items are styled, so give them the same look explicitly */
    QTableWidget::indicator {{ width: 14px; height: 14px; border-radius: 3px;
                               border: 1px solid {BORDER}; background: {BG3}; }}
    QTableWidget::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
    QRadioButton::indicator {{ border: 1px solid {BORDER}; border-radius: 7px;
                               background: {BG3}; }}
    QRadioButton::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}

    QProgressBar {{ background: {BG3}; border: 1px solid {BORDER};
                    border-radius: 6px; text-align: center; color: {FG}; }}
    QProgressBar::chunk {{ background: {ACCENT}; border-radius: 5px; }}

    QMenu {{ background: {BG2}; border: 1px solid {BORDER}; }}
    QMenu::item:selected {{ background: {SELECT}; }}
    QMenu::separator {{ height: 1px; background: {BORDER}; margin: 4px 8px; }}

    QScrollBar:vertical {{ background: transparent; width: 12px; margin: 0; }}
    QScrollBar::handle:vertical {{ background: {BG3}; border-radius: 6px;
                                   min-height: 24px; }}
    QScrollBar::handle:vertical:hover {{ background: {BORDER}; }}
    QScrollBar:horizontal {{ background: transparent; height: 12px; }}
    QScrollBar::handle:horizontal {{ background: {BG3}; border-radius: 6px;
                                     min-width: 24px; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
    """
