"""Building blocks of the interface: the values the screens share, and the themed widgets the
screens and dialogs are made of. Colours and fonts come from ui_theme."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Generic, TypeVar

import shiboken6
from PySide6.QtCore import QObject, QPointF, QRectF, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPaintEvent, QPen, QWheelEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

import ui_theme as theme

T = TypeVar("T")


class Var(Generic[T]):
    """A value of the form, kept by the app rather than by a widget: the screens are rebuilt for
    another skin and the values stay. Listeners are called after every change."""

    def __init__(self, value: T) -> None:
        self._value = value
        self._listeners: list[tuple[Callable[[], Any], QObject | None]] = []

    def get(self) -> T:
        return self._value

    def set(self, value: T) -> None:
        if value == self._value:
            return
        self._value = value
        for listener in list(self._listeners):
            callback, owner = listener
            if owner is not None and not shiboken6.isValid(owner):
                if listener in self._listeners:
                    self._listeners.remove(listener)  # its widget is gone
                continue
            callback()

    def watch(self, callback: Callable[[], Any], owner: QObject | None = None) -> None:
        """Call `callback()` after every change; with an `owner`, for as long as that Qt object exists."""
        self._listeners.append((callback, owner))


def alive(item: Any) -> bool:
    """Whether a Qt object is still there (a window that was closed is deleted behind its Python name)."""
    return item is not None and shiboken6.isValid(item)


def after(milliseconds: int, owner: QObject, callback: Callable[[], Any]) -> None:
    """Run `callback` once, later, unless `owner` is gone by then."""
    QTimer.singleShot(milliseconds, owner, callback)


def restyle(widget: QWidget, name: str, value: Any) -> None:
    """Set a property the style sheet selects on, and have the style look at the widget again."""
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def set_tone(widget: QWidget, tone: str) -> None:
    """Text colour by name: text, muted, faint, accent, danger or warning."""
    restyle(widget, "tone", tone)


def format_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def open_with_desktop(path: Path) -> str:
    """Open a file or folder in its default application (Explorer for a folder). Returns an error
    message or ""."""
    try:
        os.startfile(path)  # type: ignore[attr-defined]  # Windows only
    except (OSError, AttributeError) as exc:
        return str(exc)
    return ""


def build_label(
    text: str = "",
    size: int = 13,
    weight: str = "normal",
    tone: str = "text",
    *,
    mono: bool = False,
    wrap: bool = False,
    align: Qt.AlignmentFlag | None = None,
) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)  # log lines and paths are shown as they are, never as markup
    label.setFont(theme.mono_font(size, weight) if mono else theme.ui_font(size, weight))
    if tone != "text":
        label.setProperty("tone", tone)
    if wrap:
        label.setWordWrap(True)
        label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    if align is not None:
        label.setAlignment(align)
    return label


class ElidedLabel(QLabel):
    """A one-line label that shortens its text with "…" rather than ask for the room all of it needs."""

    def __init__(self, text: str, mode: Qt.TextElideMode) -> None:
        super().__init__(text)
        self._mode = mode
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        area = self.contentsRect()
        shown = self.fontMetrics().elidedText(self.text(), self._mode, area.width())
        # The palette carries the colour the style sheet gave the label.
        self.style().drawItemText(painter, area, int(self.alignment()), self.palette(), self.isEnabled(), shown, self.foregroundRole())


def build_elided_label(
    text: str,
    size: int = 13,
    weight: str = "normal",
    tone: str = "text",
    mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight,
) -> ElidedLabel:
    label = ElidedLabel(text, mode)
    label.setFont(theme.ui_font(size, weight))
    if tone != "text":
        label.setProperty("tone", tone)
    return label


def build_pill(status: str, size: int = 10) -> QLabel:
    """A phase status in its colours: PASSED, ABORTED, anything else as a failure."""
    label = build_label(theme.status_tag(status), size, "semibold")
    label.setProperty("pill", theme.status_pill(status))
    label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return label


def build_button(
    text: str,
    role: str = "secondary",
    command: Callable[[], Any] | None = None,
    *,
    width: int = 0,
    height: int = 34,
    font: QFont | None = None,
    expand: bool = False,
) -> QPushButton:
    """role: primary, secondary, ghost, danger or success. `width` is the least it gets; `expand`
    lets it take the room its layout has."""
    button = QPushButton(text)
    button.setProperty("role", role)
    button.setFont(font or theme.ui_font(13, "semibold" if role in ("primary", "success") else "normal"))
    button.setFixedHeight(height)
    if width:
        button.setMinimumWidth(width)
    button.setSizePolicy(QSizePolicy.Policy.Expanding if expand else QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFocusPolicy(Qt.FocusPolicy.TabFocus)  # a click leaves no focus frame behind; Tab still reaches it
    button.setAutoDefault(False)
    if command is not None:
        # The signal's own argument (checked) must not land in a parameter of the command.
        button.clicked.connect(lambda *_args: command())
    return button


def bind_entry(entry: QLineEdit, variable: Var[str]) -> None:
    """Keep a text field and a Var the same, whichever of them changes."""
    entry.setText(variable.get())
    entry.textChanged.connect(variable.set)
    variable.watch(lambda: entry.text() != variable.get() and entry.setText(variable.get()), owner=entry)


def build_entry(
    variable: Var[str] | None = None,
    width: int = 120,
    *,
    align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignCenter,
    mono: bool = False,
    expand: bool = False,
) -> QLineEdit:
    entry = QLineEdit()
    entry.setFont(theme.mono_font(12) if mono else theme.ui_font(13))
    entry.setAlignment(align)
    entry.setFixedHeight(32)
    if expand:
        entry.setMinimumWidth(width)
        entry.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    else:
        entry.setFixedWidth(width)
    if variable is not None:
        bind_entry(entry, variable)
    return entry


def build_divider() -> QFrame:
    line = QFrame()
    line.setObjectName("divider")
    line.setFixedHeight(1)
    return line


def build_scroll_area(content: QWidget) -> QScrollArea:
    """A vertically scrolling area that shows the surface behind it."""
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    area.setWidget(content)
    area.viewport().setAutoFillBackground(False)
    content.setAutoFillBackground(False)  # setWidget() switched it on
    return area


def clear_layout(layout: Any) -> None:
    """Take everything out of a layout and delete the widgets that were in it."""
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()
        elif item.layout() is not None:
            clear_layout(item.layout())


class Panel(QFrame):
    """A titled surface. `header` takes widgets for the right of the title (None without a title);
    `body` is empty and the caller's to lay out."""

    def __init__(self, title: str | None = None, subtitle: str | None = None) -> None:
        super().__init__()
        self.setObjectName("panel")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 14 if title else 16, 18, 16)
        outer.setSpacing(0)
        self.header: QHBoxLayout | None = None
        if title:
            self.header = QHBoxLayout()
            self.header.setContentsMargins(0, 0, 0, 0)
            self.header.setSpacing(8)
            heading = build_label(theme.terminal_title(title), 14 if theme.terminal_style() else 15, "semibold", theme.heading_tone())
            self.header.addWidget(heading)
            self.header.addStretch(1)
            outer.addLayout(self.header)
            if subtitle:
                outer.addSpacing(2)
                outer.addWidget(build_label(subtitle, 12, tone="muted", wrap=True))
            outer.addSpacing(10)
        self.body = QWidget()
        outer.addWidget(self.body, 1)


class ClickableFrame(QFrame):
    """A surface that reports clicks on itself and on the plain labels inside it."""

    clicked = Signal()
    double_clicked = Signal()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit()
            event.accept()
        else:
            super().mouseDoubleClickEvent(event)


class ToggleSwitch(QAbstractButton):
    """An on/off switch showing a Var."""

    def __init__(self, variable: Var[bool]) -> None:
        super().__init__()
        self.setCheckable(True)
        self.setChecked(bool(variable.get()))
        self.setFixedSize(38, 20)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)  # repaint when the pointer comes and goes
        self.toggled.connect(variable.set)
        variable.watch(lambda: self.setChecked(bool(variable.get())), owner=self)

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(theme.qcolor("TEXT"), 1) if self.hasFocus() else Qt.PenStyle.NoPen)
        painter.setBrush(theme.qcolor("ACCENT" if self.isChecked() else "BORDER_STRONG"))
        painter.drawRoundedRect(track, track.height() / 2, track.height() / 2)
        knob = track.height() - 6
        x = track.right() - 3 - knob if self.isChecked() else track.left() + 3
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ffffff") if self.underMouse() else theme.qcolor("TEXT"))
        painter.drawEllipse(QRectF(x, track.top() + 3, knob, knob))


class CheckBox(QAbstractButton):
    """A check mark with its text, painted in the skin's colours.

    With a Var it shows and sets that value; without one the caller sets it and listens to
    `clicked`. `dim_unticked` greys the text of an unticked box, for lists where the ticked rows
    are the ones that count."""

    BOX = 18
    GAP = 8

    def __init__(
        self,
        text: str,
        variable: Var[bool] | None = None,
        command: Callable[[], Any] | None = None,
        *,
        dim_unticked: bool = False,
    ) -> None:
        super().__init__()
        self.dim_unticked = dim_unticked
        self.setCheckable(True)
        self.setText(text)
        self.setFont(theme.ui_font(13))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if variable is not None:
            self.setChecked(bool(variable.get()))
            self.toggled.connect(variable.set)
            variable.watch(lambda: self.setChecked(bool(variable.get())), owner=self)
        if command is not None:
            self.clicked.connect(lambda *_args: command())

    def sizeHint(self) -> QSize:
        metrics = self.fontMetrics()
        return QSize(self.BOX + self.GAP + metrics.horizontalAdvance(self.text()) + 2, max(self.BOX, metrics.height()) + 6)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        hovered = self.underMouse() and self.isEnabled()
        box = QRectF(0.5, (self.height() - self.BOX) / 2 + 0.5, self.BOX - 1, self.BOX - 1)
        if self.isChecked():
            fill = theme.qcolor("ACCENT_HOVER" if hovered else "ACCENT")
            painter.setPen(QPen(theme.qcolor("TEXT") if self.hasFocus() else fill, 1))
            painter.setBrush(fill)
            painter.drawRoundedRect(box, 4, 4)
            tick = QPen(theme.qcolor("ON_ACCENT"), 2)
            tick.setCapStyle(Qt.PenCapStyle.RoundCap)
            tick.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(tick)
            painter.drawPolyline(
                [
                    QPointF(box.left() + 4.5, box.center().y() + 0.5),
                    QPointF(box.left() + 7.5, box.bottom() - 5),
                    QPointF(box.right() - 4, box.top() + 5),
                ]
            )
        else:
            edge = "TEXT" if self.hasFocus() else "ACCENT_HOVER" if hovered else "BORDER_STRONG"
            painter.setPen(QPen(theme.qcolor(edge), 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(box, 4, 4)

        if self.dim_unticked:
            tone = "TEXT" if self.isChecked() else "TEXT_MUTED" if self.isEnabled() else "TEXT_FAINT"
        else:
            tone = "TEXT" if self.isEnabled() else "TEXT_FAINT"
        painter.setPen(theme.qcolor(tone))
        painter.setFont(self.font())
        text_rect = QRectF(self.BOX + self.GAP, 0, max(0, self.width() - self.BOX - self.GAP), self.height())
        painter.drawText(text_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), self.text())


class SegmentedButton(QFrame):
    """A row of choices of which one is pressed in. `picked` tells of the operator's choice;
    set() shows a value without telling anyone."""

    picked = Signal(str)

    def __init__(self, values: list[str], height: int = 30) -> None:
        super().__init__()
        self.setObjectName("segmented")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._group = QButtonGroup(self)
        self._buttons: dict[str, QPushButton] = {}
        for value in values:
            button = QPushButton(value)
            button.setCheckable(True)
            button.setProperty("segment", True)
            button.setFont(theme.ui_font(12))
            button.setFixedHeight(height)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.clicked.connect(lambda _checked=False, chosen=value: self.picked.emit(chosen))
            self._group.addButton(button)
            self._buttons[value] = button
            layout.addWidget(button)

    def set(self, value: str) -> None:
        if value in self._buttons:
            self._buttons[value].setChecked(True)

    def get(self) -> str:
        return next((value for value, button in self._buttons.items() if button.isChecked()), "")


class OptionMenu(QComboBox):
    """A drop-down list showing a Var. Picking from the list sets the Var and calls `command(text)`.
    `editable` makes it a field that takes typed text and offers the values as suggestions."""

    def __init__(
        self,
        variable: Var[str],
        values: list[str],
        width: int = 150,
        command: Callable[[str], Any] | None = None,
        *,
        editable: bool = False,
        expand: bool = False,
    ) -> None:
        super().__init__()
        self.variable = variable
        self._command = command
        self.setFont(theme.ui_font(13))
        self.view().setFont(theme.ui_font(13))
        self.setItemDelegate(QStyledItemDelegate(self))  # the delegate that follows the style sheet's item rules
        self.setFixedHeight(32)
        # The width is the caller's, not that of the longest entry.
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(1)
        if expand:
            self.setMinimumWidth(width)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        else:
            self.setFixedWidth(width)
        self.setMaxVisibleItems(14)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        if editable:
            self.setEditable(True)
            self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            self.setCompleter(None)  # typed numbers are not to be completed into a suggestion
            self.lineEdit().setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.lineEdit().setFont(theme.ui_font(13))
        self.addItems(values)
        self._show_value()
        if editable:
            self.editTextChanged.connect(variable.set)
        self.textActivated.connect(self._on_activated)
        variable.watch(self._show_value, owner=self)

    def set_values(self, values: list[str]) -> None:
        """Replace the list; the Var keeps its value."""
        blocker = QSignalBlocker(self)
        self.clear()
        self.addItems(values)
        blocker.unblock()
        self._show_value()

    def values(self) -> list[str]:
        return [self.itemText(index) for index in range(self.count())]

    def _show_value(self) -> None:
        value = self.variable.get()
        if self.isEditable():
            if self.currentText() != value:
                self.setEditText(value)
            return
        index = self.findText(value, Qt.MatchFlag.MatchExactly | Qt.MatchFlag.MatchCaseSensitive)
        # A value that is not in the list is still shown, as the text of the empty selection.
        self.setPlaceholderText("" if index >= 0 else value)
        if index != self.currentIndex():
            self.setCurrentIndex(index)

    def _on_activated(self, text: str) -> None:
        self.variable.set(text)
        if self._command is not None:
            self._command(text)

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()  # the wheel scrolls the page; it must not change a setting it happens to pass over

    def showPopup(self) -> None:
        # Wide enough for the longest entry (sensor names), never narrower than the field.
        self.view().setMinimumWidth(max(self.width(), self.view().sizeHintForColumn(0) + 28))
        super().showPopup()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(theme.qcolor("TEXT" if self.isEnabled() else "TEXT_FAINT"), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        x, y = self.width() - 14.0, self.height() / 2.0
        painter.drawPolyline([QPointF(x - 4, y - 2), QPointF(x, y + 2), QPointF(x + 4, y - 2)])


class MeterBar(QWidget):
    """A thin bar filled from the left: phase progress and telemetry readings."""

    def __init__(self, height: int = 4) -> None:
        super().__init__()
        self._fraction = 0.0
        self._tone = "accent"
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set(self, fraction: float) -> None:
        fraction = max(0.0, min(1.0, float(fraction)))
        if fraction != self._fraction:
            self._fraction = fraction
            self.update()

    def get(self) -> float:
        return self._fraction

    def set_tone(self, tone: str) -> None:
        if tone != self._tone:
            self._tone = tone
            self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        rect = QRectF(self.rect())
        radius = rect.height() / 2
        painter.setBrush(theme.qcolor("BORDER"))
        painter.drawRoundedRect(rect, radius, radius)
        if self._fraction > 0:
            filled = QRectF(rect.left(), rect.top(), max(rect.height(), rect.width() * self._fraction), rect.height())
            painter.setBrush(theme.tone_color(self._tone))
            painter.drawRoundedRect(filled, radius, radius)
