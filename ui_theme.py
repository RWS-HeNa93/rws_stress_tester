"""The look of the interface: the two skins, the Qt style sheet and palette built from them, the
fonts, and the wording that differs between the skins."""

from __future__ import annotations

from typing import Any

from PySide6.QtGui import QColor, QFont, QFontDatabase, QPalette
from PySide6.QtWidgets import QApplication

# Two skins over the same layouts, chosen on the setup screen and saved in settings.json.
# Surfaces get lighter as they nest; ACCENT is the one highlight colour.
THEMES: dict[str, dict[str, Any]] = {
    # Phosphor-green terminal: green-black surfaces, green text, monospace, uppercase titles.
    "retro": {
        "BG": "#020805",
        "PANEL": "#05110a",
        "CARD": "#0a1b10",
        "CARD_HOVER": "#102716",
        "FIELD": "#030b06",
        "CONSOLE": "#010603",
        "BORDER": "#123321",
        "BORDER_STRONG": "#1e5534",
        "TEXT": "#b9ffcf",
        "TEXT_MUTED": "#6ccc88",
        "TEXT_FAINT": "#3c7a50",
        "ACCENT": "#3dff7f",
        "ACCENT_HOVER": "#8dffb3",
        "ACCENT_BG": "#0b3018",
        "ON_ACCENT": "#012109",
        "DANGER": "#ff5f5f",
        "DANGER_BG": "#2a0a0b",
        "DANGER_HOVER_BG": "#3d1214",
        "DANGER_BORDER": "#6e2626",
        "WARNING": "#ffc95c",
        "WARNING_BG": "#2a2109",
        "RADIUS": 4,
        "RADIUS_LARGE": 6,
        "UI_FONT_FAMILIES": ("Consolas", "Cascadia Mono", "JetBrains Mono", "Ubuntu Mono", "DejaVu Sans Mono", "Liberation Mono"),
        "TERMINAL_STYLE": True,
    },
    # Neutral dark greys with a green accent, Segoe UI or the desktop's sans-serif.
    "modern": {
        "BG": "#0b0e0d",
        "PANEL": "#121614",
        "CARD": "#181d1b",
        "CARD_HOVER": "#1e2522",
        "FIELD": "#0e1210",
        "CONSOLE": "#090c0b",
        "BORDER": "#232b27",
        "BORDER_STRONG": "#334039",
        "TEXT": "#e7ece9",
        "TEXT_MUTED": "#98a39d",
        "TEXT_FAINT": "#5f6a64",
        "ACCENT": "#3ddc84",
        "ACCENT_HOVER": "#62e69c",
        "ACCENT_BG": "#14291d",
        "ON_ACCENT": "#06120b",
        "DANGER": "#ff6b6b",
        "DANGER_BG": "#2b1517",
        "DANGER_HOVER_BG": "#3d1c1f",
        "DANGER_BORDER": "#5a2a2e",
        "WARNING": "#f2b84b",
        "WARNING_BG": "#2b2412",
        "RADIUS": 8,
        "RADIUS_LARGE": 12,
        "UI_FONT_FAMILIES": ("Segoe UI", "Inter", "Cantarell", "Ubuntu", "Noto Sans", "Roboto", "DejaVu Sans"),
        "TERMINAL_STYLE": False,
    },
}
DEFAULT_THEME = "retro"
THEME_LABELS = {"retro": "Retro", "modern": "Modern"}
MONO_FONT_FAMILIES = ("Consolas", "Cascadia Mono", "JetBrains Mono", "Ubuntu Mono", "DejaVu Sans Mono", "Liberation Mono")
# Text colours by name. Widgets carry the name (the "tone" property) and the style sheet turns it
# into the skin's colour, so state kept between screens never holds a colour of the other skin.
TONES = {"text": "TEXT", "muted": "TEXT_MUTED", "faint": "TEXT_FAINT", "accent": "ACCENT", "danger": "DANGER", "warning": "WARNING"}
FONT_WEIGHTS = {"normal": QFont.Weight.Normal, "semibold": QFont.Weight.DemiBold, "bold": QFont.Weight.Bold}

_current = DEFAULT_THEME
_font_family_cache: dict[tuple[str, ...], str | None] = {}


def current_theme() -> str:
    return _current


def apply_theme(name: str) -> str:
    """Switch the skin. A running application gets its palette, style sheet and default font;
    widgets built afterwards use the skin's fonts and wording."""
    global _current
    _current = name if name in THEMES else DEFAULT_THEME
    app = QApplication.instance()
    if isinstance(app, QApplication):
        app.setPalette(build_palette())
        app.setFont(ui_font(13))
        app.setStyleSheet(build_stylesheet())
    return _current


def color(key: str) -> str:
    """A colour of the current skin by its name in THEMES ("ACCENT", "BORDER_STRONG"...)."""
    return THEMES[_current][key]


def qcolor(key: str) -> QColor:
    return QColor(color(key))


def tone_color(tone: str) -> QColor:
    return qcolor(TONES.get(tone, "TEXT"))


def terminal_style() -> bool:
    return bool(THEMES[_current]["TERMINAL_STYLE"])


def _first_installed(candidates: tuple[str, ...]) -> str | None:
    if candidates not in _font_family_cache:
        installed = set(QFontDatabase.families())
        _font_family_cache[candidates] = next((family for family in candidates if family in installed), None)
    return _font_family_cache[candidates]


def _font(family: str | None, fallback: QFontDatabase.SystemFont, size: int, weight: str) -> QFont:
    font = QFont(family) if family else QFontDatabase.systemFont(fallback)
    font.setPixelSize(size)
    font.setWeight(FONT_WEIGHTS[weight])
    return font


def ui_font(size: int, weight: str = "normal") -> QFont:
    """UI text font, `size` in pixels. weight: normal, semibold (the nearest the family has) or bold."""
    fixed = terminal_style()
    font = _font(
        _first_installed(THEMES[_current]["UI_FONT_FAMILIES"]),
        QFontDatabase.SystemFont.FixedFont if fixed else QFontDatabase.SystemFont.GeneralFont,
        size,
        weight,
    )
    if fixed:
        font.setStyleHint(QFont.StyleHint.Monospace)
    return font


def mono_font(size: int, weight: str = "normal") -> QFont:
    font = _font(_first_installed(MONO_FONT_FAMILIES), QFontDatabase.SystemFont.FixedFont, size, weight)
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font


def terminal_title(text: str) -> str:
    """Panel and dialog titles: a prompt and capitals in the retro skin."""
    return f"> {text.upper()}" if terminal_style() else text


def display_case(text: str) -> str:
    return text.upper() if terminal_style() else text


def status_tag(status: str) -> str:
    return f"[ {status} ]" if terminal_style() else status


def heading_tone() -> str:
    """Titles and big readouts glow green in the retro skin and stay white in the modern one."""
    return "accent" if terminal_style() else "text"


def dialog_tone(dialog_type: str) -> str:
    return {"warning": "warning", "error": "danger"}.get(dialog_type, "accent")


def status_pill(status: str) -> str:
    """The pill a phase status is shown in: its text and background colours are in the style sheet."""
    return {"PASSED": "passed", "ABORTED": "aborted"}.get(status, "failed")


def build_palette() -> QPalette:
    """Colours for what the style sheet leaves to the style: selections, tool tips, pop-up frames."""
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: "BG",
        QPalette.ColorRole.WindowText: "TEXT",
        QPalette.ColorRole.Base: "FIELD",
        QPalette.ColorRole.AlternateBase: "PANEL",
        QPalette.ColorRole.Text: "TEXT",
        QPalette.ColorRole.Button: "CARD",
        QPalette.ColorRole.ButtonText: "TEXT",
        QPalette.ColorRole.BrightText: "ACCENT",
        QPalette.ColorRole.Highlight: "ACCENT",
        QPalette.ColorRole.HighlightedText: "ON_ACCENT",
        QPalette.ColorRole.ToolTipBase: "CARD",
        QPalette.ColorRole.ToolTipText: "TEXT",
        QPalette.ColorRole.PlaceholderText: "TEXT_FAINT",
        QPalette.ColorRole.Link: "ACCENT",
    }
    for role, key in roles.items():
        palette.setColor(role, qcolor(key))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, qcolor("TEXT_FAINT"))
    return palette


# Widgets are matched by class, by object name (#panel, #card...) and by properties the builders
# in ui_widgets set (role, tone, pill...). Fonts are not set here: widgets get them in code, in pixels.
_STYLE_SHEET = """
QMainWindow, QDialog { background-color: %(BG)s; }
QDialog#sheet { background-color: %(PANEL)s; }
QWidget { color: %(TEXT)s; }
QToolTip { background-color: %(CARD)s; color: %(TEXT)s; border: 1px solid %(BORDER_STRONG)s; padding: 4px 6px; }

QLabel { background: transparent; }
QLabel[tone="muted"] { color: %(TEXT_MUTED)s; }
QLabel[tone="faint"] { color: %(TEXT_FAINT)s; }
QLabel[tone="accent"] { color: %(ACCENT)s; }
QLabel[tone="danger"] { color: %(DANGER)s; }
QLabel[tone="warning"] { color: %(WARNING)s; }
QLabel[pill="passed"], QLabel[pill="aborted"], QLabel[pill="failed"] { border-radius: 6px; padding: 2px 8px; }
QLabel[pill="passed"] { color: %(ACCENT)s; background-color: %(ACCENT_BG)s; }
QLabel[pill="aborted"] { color: %(WARNING)s; background-color: %(WARNING_BG)s; }
QLabel[pill="failed"] { color: %(DANGER)s; background-color: %(DANGER_BG)s; }
QLabel#thumbnail, QLabel#preview { background-color: %(FIELD)s; border-radius: %(RADIUS)spx; }

QFrame#panel, QFrame#tile { background-color: %(PANEL)s; border: 1px solid %(PANEL_BORDER)s; }
QFrame#panel { border-radius: %(RADIUS_LARGE)spx; }
QFrame#tile { border-radius: %(RADIUS)spx; }
QFrame#listing { background-color: %(PANEL)s; border: 1px solid %(BORDER)s; border-radius: %(RADIUS_LARGE)spx; }
QFrame#card { background-color: %(CARD)s; border-radius: %(RADIUS)spx; }
QFrame#phaseRow { background-color: transparent; border-radius: %(RADIUS)spx; }
QFrame#phaseRow[on="true"] { background-color: %(CARD)s; }
QFrame#advanced { background-color: %(PANEL)s; border: 1px solid %(BORDER)s; border-radius: %(RADIUS)spx; }
QFrame#divider { background-color: %(BORDER)s; border: none; }
QFrame#popup { background-color: %(CARD)s; border: 1px solid %(BORDER_STRONG)s; }
QFrame#strip[tone="accent"] { background-color: %(ACCENT)s; }
QFrame#strip[tone="warning"] { background-color: %(WARNING)s; }
QFrame#strip[tone="danger"] { background-color: %(DANGER)s; }
QFrame#fileRow { background-color: %(CARD)s; border: 1px solid %(BORDER)s; border-radius: %(RADIUS)spx; }
QFrame#fileRow[selected="true"] { background-color: %(ACCENT_BG)s; border-color: %(ACCENT)s; }
QFrame#segmented { background-color: %(CARD)s; border-radius: %(RADIUS)spx; }

QPushButton { border: 1px solid transparent; border-radius: %(BUTTON_RADIUS)spx; padding: 0px 12px; outline: none; }
QPushButton[compact="true"] { padding: 0px; border-radius: %(COMPACT_RADIUS)spx; }
QPushButton[align="left"] { text-align: left; }
QPushButton[role="primary"], QPushButton[role="success"] { background-color: %(ACCENT)s; color: %(ON_ACCENT)s; border-color: %(ACCENT)s; }
QPushButton[role="primary"]:hover, QPushButton[role="success"]:hover { background-color: %(ACCENT_HOVER)s; border-color: %(ACCENT_HOVER)s; }
QPushButton[role="primary"]:disabled, QPushButton[role="success"]:disabled {
    background-color: %(CARD_HOVER)s; color: %(TEXT_FAINT)s; border-color: %(CARD_HOVER)s;
}
QPushButton[role="secondary"] { background-color: %(SECONDARY)s; color: %(TEXT)s; border-color: %(SECONDARY_BORDER)s; }
QPushButton[role="secondary"]:hover { background-color: %(SECONDARY_HOVER)s; border-color: %(SECONDARY_HOVER_BORDER)s; }
QPushButton[role="secondary"]:disabled { color: %(TEXT_FAINT)s; }
QPushButton[role="ghost"] { background-color: transparent; color: %(TEXT_MUTED)s; }
QPushButton[role="ghost"]:hover { background-color: %(CARD_HOVER)s; }
QPushButton[role="danger"] { background-color: %(DANGER_BG)s; color: %(DANGER)s; border-color: %(DANGER_BORDER)s; }
QPushButton[role="danger"]:hover { background-color: %(DANGER_HOVER_BG)s; }
QPushButton[role="danger"]:disabled { color: %(TEXT_FAINT)s; }
QPushButton[segment="true"] { background-color: transparent; color: %(TEXT)s; border-radius: %(RADIUS)spx; padding: 0px 14px; }
QPushButton[segment="true"]:hover { background-color: %(CARD_HOVER)s; }
QPushButton[segment="true"]:checked { background-color: %(BORDER_STRONG)s; }
QPushButton:focus { border-color: %(TEXT)s; }

QLineEdit {
    background-color: %(FIELD)s; color: %(TEXT)s; border: 1px solid %(BORDER_STRONG)s; border-radius: %(RADIUS)spx;
    padding: 0px 8px; selection-background-color: %(ACCENT)s; selection-color: %(ON_ACCENT)s;
}
QLineEdit:focus { border-color: %(ACCENT)s; }
QLineEdit:disabled { color: %(TEXT_FAINT)s; border-color: %(BORDER)s; }
QLineEdit[readout="true"]:disabled { color: %(TEXT_MUTED)s; }

QComboBox {
    background-color: %(CARD_HOVER)s; color: %(TEXT)s; border: 1px solid %(CARD_HOVER)s; border-radius: %(RADIUS)spx; padding: 0px 10px;
    combobox-popup: 0;  /* the list drops down below the field instead of opening over it */
}
QComboBox:focus { border-color: %(ACCENT)s; }
QComboBox:disabled { color: %(TEXT_FAINT)s; }
QComboBox::drop-down {
    subcontrol-origin: padding; subcontrol-position: top right; width: 28px; border: none;
    border-top-right-radius: %(INNER_RADIUS)spx; border-bottom-right-radius: %(INNER_RADIUS)spx; background-color: %(MENU_BUTTON)s;
}
QComboBox::drop-down:hover { background-color: %(MENU_BUTTON_HOVER)s; }
QComboBox::down-arrow { image: none; }
QComboBox:editable { background-color: %(FIELD)s; border: 1px solid %(BORDER_STRONG)s; padding: 0px 4px; }
QComboBox:editable:focus { border-color: %(ACCENT)s; }
QComboBox::drop-down:editable { background-color: %(BORDER_STRONG)s; }
QComboBox::drop-down:editable:hover { background-color: %(TEXT_FAINT)s; }
QComboBox QLineEdit { background: transparent; border: none; padding: 0px; }
QComboBox QAbstractItemView {
    background-color: %(CARD)s; color: %(TEXT)s; border: 1px solid %(BORDER_STRONG)s; outline: none; padding: 4px;
    selection-background-color: %(CARD_HOVER)s; selection-color: %(TEXT)s;
}
QComboBox QAbstractItemView::item { min-height: 28px; padding: 0px 8px; border-radius: %(RADIUS)spx; }
QComboBox QAbstractItemView::item:selected { background-color: %(CARD_HOVER)s; color: %(TEXT)s; }

QScrollArea { background: transparent; border: none; }
QPlainTextEdit {
    background-color: %(CONSOLE)s; color: %(TEXT)s; border: 1px solid %(BORDER)s; border-radius: %(RADIUS)spx;
    padding: 6px; selection-background-color: %(ACCENT)s; selection-color: %(ON_ACCENT)s;
}
QPlainTextEdit#console { color: %(TEXT_MUTED)s; }
QPlainTextEdit#logText { border-radius: %(RADIUS_LARGE)spx; }
QPlainTextEdit#message { background-color: transparent; color: %(TEXT_MUTED)s; border: none; padding: 0px; }

QScrollBar:vertical { background: transparent; width: 12px; margin: 2px; border: none; }
QScrollBar:horizontal { background: transparent; height: 12px; margin: 2px; border: none; }
QScrollBar::handle { background-color: %(BORDER_STRONG)s; border-radius: 4px; }
QScrollBar::handle:vertical { min-height: 28px; }
QScrollBar::handle:horizontal { min-width: 28px; }
QScrollBar::handle:hover { background-color: %(TEXT_FAINT)s; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0px; height: 0px; border: none; background: none; }
QScrollBar::add-page, QScrollBar::sub-page { background: none; }
QAbstractScrollArea::corner { background: transparent; }
"""


def build_stylesheet() -> str:
    theme = THEMES[_current]
    terminal = terminal_style()
    values = dict(theme)
    values.update(
        PANEL_BORDER=theme["BORDER_STRONG"] if terminal else theme["BORDER"],
        BUTTON_RADIUS=theme["RADIUS"] if terminal else 6,
        COMPACT_RADIUS=4 if terminal else 11,  # the round "i" buttons of the modern skin
        INNER_RADIUS=theme["RADIUS"] - 1,  # of what sits inside a one-pixel border
        SECONDARY=theme["CARD"] if terminal else theme["CARD_HOVER"],
        SECONDARY_HOVER=theme["CARD_HOVER"] if terminal else theme["BORDER_STRONG"],
        SECONDARY_BORDER=theme["BORDER_STRONG"] if terminal else theme["CARD_HOVER"],
        SECONDARY_HOVER_BORDER=theme["BORDER_STRONG"],
        MENU_BUTTON=theme["BORDER_STRONG"] if terminal else theme["CARD_HOVER"],
        MENU_BUTTON_HOVER=theme["TEXT_FAINT"] if terminal else theme["BORDER_STRONG"],
    )
    return _STYLE_SHEET % values
