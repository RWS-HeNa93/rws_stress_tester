"""The app's window (Qt Widgets, PySide6): the setup screen, the dashboard, and what ties them to
the orchestrator. The look is in ui_theme, the widgets in ui_widgets, the other windows in ui_dialogs."""

from __future__ import annotations

import ctypes
import math
import os
import queue
import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import psutil
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QMouseEvent, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPlainTextEdit,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

import ui_theme as theme
from orchestrator import (
    EVENT_ABORTED,
    EVENT_ALERT,
    EVENT_FINISHED,
    EVENT_LOG,
    EVENT_PHASE,
    EVENT_STATUS,
    EVENT_TELEMETRY,
    EVENT_PHASE_LOGS,
    EVENT_WARNING,
    FURMARK_VRAM_TEST_SIZES_GB,
    RAM_FILL_PERCENT,
    RAM_FILL_PERCENT_RANGE,
    RAM_SAFETY_MARGIN_GB,
    RAM_SAFETY_MARGIN_MIN_GB,
    RAM_TEST_MIN_GB,
    StressOrchestrator,
    VRAM_HEADROOM_GB,
    ram_test_size_gb,
    recommended_vram_test_gb,
)
from routines import (
    CORE_CYCLE,
    ROUTINES,
    SINGLE_CORE,
    Routine,
    CORE_SLICE_MIN_SECONDS,
    RoutineSelection,
    automatic_plan,
    check_selection,
    core_cycle_min_minutes,
    core_cycle_slices,
    default_custom_minutes,
    format_core_list,
)
from sysinfo import cpu_cores, detect_vram_gb, fastest_core, storage_locations
from telemetry import TELEMETRY_CATEGORIES, TELEMETRY_CATEGORY_MAP, auto_assign_sensors
from ui_dialogs import (
    SENSOR_READING_UNITS,
    UNASSIGNED_SENSOR_OPTION,
    AppFilePickerDialog,
    AppInputDialog,
    AppMessageDialog,
    LogViewerModal,
    TelemetrySettingsWindow,
    ThermalSettingsWindow,
)
from ui_theme import DEFAULT_THEME, THEME_LABELS, apply_theme, current_theme, display_case, heading_tone
from ui_widgets import (
    CheckBox,
    ClickableFrame,
    MeterBar,
    OptionMenu,
    Panel,
    SegmentedButton,
    ToggleSwitch,
    Var,
    after,
    alive,
    build_button,
    build_divider,
    build_elided_label,
    build_entry,
    build_label,
    build_pill,
    build_scroll_area,
    clear_layout,
    format_duration,
    restyle,
    set_tone,
)

__all__ = ["LogViewerModal", "StressTesterApp", "run"]

# Live telemetry cards on the dashboard: device -> (title, ((reading, label, has a bar), ...)).
# Clocks have no natural maximum, so they show the value only and come after the readings with bars.
TELEMETRY_CARDS: dict[str, tuple[str, tuple[tuple[str, str, bool], ...]]] = {
    "cpu": ("CPU", (
        ("cpu_temp", "Temperature", True),
        ("cpu_load", "Load", True),
        ("cpu_power", "Power", True),
        ("cpu_clock", "Clock", False),
    )),
    "gpu": ("GPU", (
        ("gpu_temp", "Temperature", True),
        ("gpu_load", "Load", True),
        ("gpu_power", "Power", True),
        ("gpu_clock", "Core clock", False),
        ("vram_clock", "Memory clock", False),
    )),
    "ram": ("RAM", (("ram_load", "Total load", True),)),
    "storage": ("Storage", (("storage_load", "Activity", True),)),
}
# How often the app looks for a PawnIO driver installed while it is running.
PAWNIO_WATCH_INTERVAL_MS = 3000
# How often the orchestrator's events are taken off its queue and shown.
EVENT_PUMP_INTERVAL_MS = 100
RESERVED_PRESET_NAME = "Custom"
# Routines of the CPU and RAM phases: picked by the schedule, or chosen one by one.
ROUTINES_AUTOMATIC = "auto"
ROUTINES_CUSTOM = "custom"
ROUTINE_MODE_LABELS = {ROUTINES_AUTOMATIC: "Automatic", ROUTINES_CUSTOM: "Custom"}
AUTO_CORE_OPTION = "Auto"
# Core cycling, "Per core": Auto divides the routine's time by the cores; a number of seconds is
# the length of a core's turn (these are suggestions, any whole number from the minimum up can be typed).
CORE_TURN_OPTIONS = (AUTO_CORE_OPTION, "10", "15", "20", "30", "60", "120")
# Core cycling, "Cores": what its button says while every core is ticked.
ALL_CORES_OPTION = "All"
# The drop-down list of cores scrolls from this many cores on.
CORE_CHECKLIST_VISIBLE_ROWS = 12
# Caps keep the console responsive during multi-hour runs with chatty engines.
CONSOLE_MAX_LINES = 5000
MAX_EVENTS_PER_DRAIN = 500
LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
RIGHT = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter


def ensure_application(ui_scaling: float = 0.0) -> QApplication:
    """The Qt application, created on first use.

    Qt follows Windows' display scaling by itself. `ui_scaling` (the setting), else RWS_UI_SCALE, is
    a factor on top of that; a QT_SCALE_FACTOR the user set wins."""
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    scale = ui_scaling
    if not scale:
        try:
            scale = float(os.environ.get("RWS_UI_SCALE", "") or 0)
        except ValueError:
            scale = 0.0
    chosen: dict[str, str] = {}
    if "QT_SCALE_FACTOR" not in os.environ and 0.5 <= scale <= 4.0 and scale != 1.0:
        chosen["QT_SCALE_FACTOR"] = f"{scale:g}"
    os.environ.update(chosen)
    try:
        app = QApplication(sys.argv[:1])
    finally:
        # Qt has read them; the engines and the programs the app starts must not inherit them.
        for name in chosen:
            del os.environ[name]
    app.setApplicationName("RWS Stress Tester")
    app.setStyle("Fusion")  # the same base on every Windows version; the style sheet does the rest
    # Both skins are dark: so are the title bars, whatever colours Windows itself is set to.
    hints = app.styleHints()
    if hasattr(hints, "setColorScheme"):
        hints.setColorScheme(Qt.ColorScheme.Dark)
    return app


def _reserve_line(label: QLabel) -> QLabel:
    """Keep a label's line when its text is empty, so the screen does not move when it gets one."""
    label.setMinimumHeight(label.fontMetrics().lineSpacing() + 2)
    return label


class TestPhaseRow(QFrame):
    """One selectable test phase: switch, name and description, optional option fields, minutes.

    `advanced` builds what an "Advanced" button next to the name unfolds below the row (the routines
    of the CPU and RAM phases); `on_advanced_toggle(open)` is told when it is opened or closed.
    """

    def __init__(
        self,
        title: str,
        description: str,
        enabled_var: Var[bool],
        duration_var: Var[str],
        extra_fields: list[dict[str, Any]] | None = None,
        advanced: Any | None = None,
        advanced_open: bool = False,
        on_advanced_toggle: Any | None = None,
    ) -> None:
        super().__init__()
        self.setObjectName("phaseRow")
        self.enabled_var = enabled_var
        self.description = description
        self.advanced_open = False
        self.advanced_panel: Any | None = None
        self._on_advanced_toggle = on_advanced_toggle

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        top = QHBoxLayout()
        top.setContentsMargins(10, 9, 12, 9)
        top.setSpacing(0)
        outer.addLayout(top)

        self.switch = ToggleSwitch(enabled_var)
        top.addWidget(self.switch)
        top.addSpacing(10)

        texts = QVBoxLayout()
        texts.setSpacing(1)
        texts.addStretch(1)  # the name and the description stay together in a row made tall by its fields
        heading = QHBoxLayout()
        heading.setSpacing(12)
        self.title_label = build_label(display_case(title), 14, "bold" if theme.terminal_style() else "semibold")
        heading.addWidget(self.title_label)
        if advanced is not None:
            self.advanced_button = build_button("Advanced", command=self.toggle_advanced, width=104, height=22, font=theme.ui_font(11))
            heading.addWidget(self.advanced_button)
        heading.addStretch(1)
        texts.addLayout(heading)
        self.description_label = build_label(description, 12, tone="faint", wrap=True)
        texts.addWidget(self.description_label)
        texts.addStretch(1)
        top.addLayout(texts, 1)

        if extra_fields:
            option = QGridLayout()
            option.setContentsMargins(0, 0, 0, 0)
            option.setHorizontalSpacing(0)
            option.setVerticalSpacing(6)
            # Several fields stack one per line, so the description keeps its width.
            for index, field in enumerate(extra_fields):
                option.addWidget(build_label(field["label"], 12, tone="muted", align=RIGHT), index, 0)
                option.setColumnMinimumWidth(1, 8)
                if field["kind"] == "entry":
                    widget: QWidget = build_entry(field["variable"], width=field.get("width", 80))
                else:
                    widget = OptionMenu(field["variable"], field["values"], width=field.get("width", 90))
                option.addWidget(widget, index, 2)
                if field.get("unit"):
                    unit = build_label(field["unit"], 12, tone="muted")
                    unit.setMinimumWidth(22)
                    option.setColumnMinimumWidth(3, 6)
                    option.addWidget(unit, index, 4)
            top.addSpacing(12)
            top.addLayout(option)

        top.addSpacing(20)
        self.duration_entry = build_entry(duration_var, width=56)
        top.addWidget(self.duration_entry)
        top.addSpacing(6)
        top.addWidget(build_label("min", 12, tone="muted"))

        if advanced is not None:
            self.advanced_holder = QWidget()
            holder = QVBoxLayout(self.advanced_holder)
            holder.setContentsMargins(12, 0, 12, 12)
            advanced_frame = QFrame()
            advanced_frame.setObjectName("advanced")
            frame_layout = QVBoxLayout(advanced_frame)
            frame_layout.setContentsMargins(14, 12, 14, 12)
            self.advanced_panel = advanced()
            frame_layout.addWidget(self.advanced_panel)
            holder.addWidget(advanced_frame)
            self.advanced_holder.hide()
            outer.addWidget(self.advanced_holder)
            if advanced_open:
                self.toggle_advanced()

        enabled_var.watch(self.refresh_state, owner=self)
        self.refresh_state()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        # A click on the row or its name switches the phase; the fields and the Advanced section do not.
        if event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.position().toPoint())
            if child is None or child in (self.title_label, self.description_label):
                self.enabled_var.set(not self.enabled_var.get())
                event.accept()
                return
        super().mousePressEvent(event)

    def refresh_state(self) -> None:
        enabled = bool(self.enabled_var.get())
        restyle(self, "on", enabled)
        set_tone(self.title_label, "text" if enabled else "muted")
        set_tone(self.description_label, "muted" if enabled else "faint")

    def toggle_advanced(self) -> None:
        self.advanced_open = not self.advanced_open
        self.advanced_holder.setVisible(self.advanced_open)
        self.advanced_button.setText("Hide advanced" if self.advanced_open else "Advanced")
        if self._on_advanced_toggle is not None:
            self._on_advanced_toggle(self.advanced_open)

    def set_duration_locked(self, locked: bool, note: str = "") -> None:
        """The minutes become a readout (they follow the chosen routines), and `note` replaces the
        end of the description while they do."""
        self.duration_entry.setEnabled(not locked)
        restyle(self.duration_entry, "readout", locked)
        self.description_label.setText(f"{self.description.split(' · ')[0]} · {note}" if locked and note else self.description)


class CoreChecklist(QFrame):
    """The drop-down behind Core cycling's Cores button: one check mark per core.

    It hangs under its button as a pop-up and stays open while cores are ticked. Done, Escape, a
    click anywhere else, or the app being left for another program closes it.
    """

    def __init__(self, app: "StressTesterApp", anchor: QWidget) -> None:
        super().__init__(app, Qt.WindowType.Popup)
        self.app = app
        self.anchor = anchor
        self.setObjectName("popup")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(0)

        quick = QHBoxLayout()
        quick.setSpacing(6)
        quick.addWidget(build_button("All", command=lambda: self._set_all(True), width=64, height=26, font=theme.ui_font(12)))
        quick.addWidget(build_button("None", command=lambda: self._set_all(False), width=64, height=26, font=theme.ui_font(12)))
        quick.addStretch(1)
        layout.addLayout(quick)
        layout.addSpacing(8)

        cores = app.cpu_core_list
        listing = QWidget()
        rows = QVBoxLayout(listing)
        rows.setContentsMargins(0, 0, 8, 0)
        rows.setSpacing(6)
        for core in cores:
            # The logical CPU is what the logs and y-cruncher name.
            rows.addWidget(CheckBox(f"Core {core.index}   (CPU {core.cpus[0]})", app.cycle_core_vars[core.index]))
        if len(cores) > CORE_CHECKLIST_VISIBLE_ROWS:
            area = build_scroll_area(listing)
            area.setFixedHeight(CORE_CHECKLIST_VISIBLE_ROWS * 30)
            area.setMinimumWidth(listing.sizeHint().width() + 16)
            layout.addWidget(area)
        else:
            layout.addWidget(listing)
        layout.addSpacing(10)
        layout.addWidget(build_button("Done", "primary", app.close_core_checklist, width=100, height=28), 0, Qt.AlignmentFlag.AlignRight)
        self._place()

    def _set_all(self, ticked: bool) -> None:
        for variable in self.app.cycle_core_vars.values():
            variable.set(ticked)

    def _place(self) -> None:
        """Under the button; above it when the screen ends first."""
        self.adjustSize()
        below = self.anchor.mapToGlobal(QPoint(0, self.anchor.height() + 2))
        screen = self.anchor.screen().availableGeometry()
        x, y = below.x(), below.y()
        if y + self.height() > screen.bottom():
            y = max(screen.top(), self.anchor.mapToGlobal(QPoint(0, 0)).y() - self.height() - 2)
        x = max(screen.left(), min(x, screen.right() - self.width()))
        self.move(x, y)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self.rect().contains(event.position().toPoint()):
            button = QRect(self.anchor.mapToGlobal(QPoint(0, 0)), self.anchor.size())
            if button.contains(event.globalPosition().toPoint()):
                # A click on the Cores button closes the list. Qt would pass that click on to the
                # button, which would open the list again.
                self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        super().mousePressEvent(event)  # a pop-up closes on a click outside it

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.app.core_checklist is self:
            self.app.core_checklist = None
        super().closeEvent(event)


class RoutinePanel(QWidget):
    """The routines of a CPU or RAM phase, in the phase's Advanced section.

    Automatic shows what the schedule picks for the phase's time. Custom lets every routine be
    switched on with its own time; the phase then lasts as long as they add up to. The choices are
    kept in the app (routine_* variables), so they survive the screen being rebuilt for a theme.
    """

    def __init__(self, app: "StressTesterApp", phase_key: str) -> None:
        super().__init__()
        self.app = app
        self.phase_key = phase_key
        self.rows: dict[str, dict[str, Any]] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.mode_switch = SegmentedButton(list(ROUTINE_MODE_LABELS.values()), height=30)
        self.mode_switch.picked.connect(self._on_mode_selected)
        layout.addWidget(self.mode_switch, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addSpacing(8)
        self.hint_label = build_label("", 12, tone="muted", wrap=True)
        layout.addWidget(self.hint_label)
        layout.addSpacing(6)
        for routine in ROUTINES[phase_key]:
            layout.addWidget(self._build_row(routine))
        self.refresh()

    def _build_row(self, routine: Routine) -> QWidget:
        row = QWidget()
        grid = QGridLayout(row)
        grid.setContentsMargins(0, 3, 0, 3)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(0)
        grid.setColumnStretch(0, 1)

        name = QHBoxLayout()
        name.setSpacing(10)
        # Shows the schedule's pick under Automatic and the operator's own choice under Custom.
        checkbox = CheckBox(routine.title, dim_unticked=True)
        checkbox.setMinimumWidth(150)  # the widest title, so the "i" buttons line up
        checkbox.clicked.connect(lambda *_args: self._on_ticked(routine.key))
        name.addWidget(checkbox)
        # What the routine tests, on request.
        info = build_button("i", command=lambda: self._show_info(routine), font=theme.ui_font(12, "bold"))
        info.setProperty("compact", True)
        info.setFixedSize(22, 22)
        name.addWidget(info)
        name.addStretch(1)
        grid.addLayout(name, 0, 0)
        summary = build_label(routine.summary, 12, tone="faint", wrap=True)
        summary.setContentsMargins(28, 0, 0, 0)
        grid.addWidget(summary, 1, 0)

        # The routines that load one core have settings of their own: Single core its core, beside
        # the time; Core cycling its cores and the time per core, on a line below.
        core_field: QWidget | None = None
        core_controls: list[QWidget] = []
        if routine.load == SINGLE_CORE:
            core_field = QWidget()
            field = QHBoxLayout(core_field)
            field.setContentsMargins(0, 0, 0, 0)
            field.setSpacing(8)
            field.addWidget(build_label("Core", 12, tone="muted"))
            core_controls.append(OptionMenu(self.app.single_core_var, self.app.core_options, width=96))
            field.addWidget(core_controls[-1])
            grid.addWidget(core_field, 0, 2, 2, 1)
        elif routine.load == CORE_CYCLE:
            core_field = QWidget()
            field = QHBoxLayout(core_field)
            field.setContentsMargins(28, 6, 0, 2)
            field.setSpacing(0)
            field.addWidget(build_label("Cores", 12, tone="muted"))
            field.addSpacing(8)
            # Opens the list of cores with a check mark each; says which ones are ticked.
            self.cores_button = build_button(ALL_CORES_OPTION, command=self._toggle_core_checklist, width=132, height=32)
            self.cores_button.setProperty("align", "left")
            core_controls.append(self.cores_button)
            field.addWidget(self.cores_button)
            field.addSpacing(18)
            field.addWidget(build_label("Per core", 12, tone="muted"))
            field.addSpacing(8)
            core_controls.append(OptionMenu(self.app.core_turn_var, list(CORE_TURN_OPTIONS), width=88, editable=True))
            field.addWidget(core_controls[-1])
            field.addSpacing(6)
            field.addWidget(build_label("s", 12, tone="muted"))
            field.addStretch(1)
            grid.addWidget(core_field, 2, 0, 1, 4)

        time_field = QWidget()
        time_layout = QHBoxLayout(time_field)
        time_layout.setContentsMargins(0, 0, 0, 0)
        time_layout.setSpacing(6)
        entry = build_entry(self.app.routine_minutes_vars[self.phase_key][routine.key], width=56)
        time_layout.addWidget(entry)
        unit = build_label("min", 12, tone="muted")
        time_layout.addWidget(unit)
        # Automatic: the routine's share of the phase instead of a field.
        share = build_label("", 12, tone="muted", align=RIGHT)
        share.setMinimumWidth(86)
        share.setFixedHeight(32)
        time_layout.addWidget(share)
        grid.addWidget(time_field, 0, 3, 2, 1, RIGHT)
        self.rows[routine.key] = {
            "routine": routine, "row": row, "checkbox": checkbox, "summary": summary,
            "core_field": core_field, "core_controls": core_controls, "entry": entry, "unit": unit, "share": share,
        }
        return row

    def _on_ticked(self, key: str) -> None:
        # Only Custom leaves the boxes enabled.
        self.app.routine_enabled_vars[self.phase_key][key].set(self.rows[key]["checkbox"].isChecked())

    def _toggle_core_checklist(self) -> None:
        if self.app.core_checklist is not None:
            self.app.close_core_checklist()
        else:
            self.app.open_core_checklist(self.cores_button)

    def _on_mode_selected(self, label: str) -> None:
        mode = next((key for key, value in ROUTINE_MODE_LABELS.items() if value == label), ROUTINES_AUTOMATIC)
        self.app.routine_mode_vars[self.phase_key].set(mode)

    def refresh(self) -> None:
        """Show the mode, and each routine as the schedule picks it or as the operator set it."""
        app, phase = self.app, self.phase_key
        custom = app.routine_mode_vars[phase].get() == ROUTINES_CUSTOM
        self.mode_switch.set(ROUTINE_MODE_LABELS[ROUTINES_CUSTOM if custom else ROUTINES_AUTOMATIC])
        minutes = app._parse_duration_minutes(app.duration_vars[phase].get())
        picked = automatic_plan(phase, minutes * 60, len(app.cpu_core_list)) if minutes else {}

        for key, widgets in self.rows.items():
            routine: Routine = widgets["routine"]
            if custom:
                selected = bool(app.routine_enabled_vars[phase][key].get())
                widgets["share"].hide()
                widgets["entry"].show()
                widgets["unit"].show()
                widgets["entry"].setEnabled(selected)
            else:
                selected = key in picked
                widgets["entry"].hide()
                widgets["unit"].hide()
                if selected:
                    share = format_duration(picked[key])
                elif routine.load == SINGLE_CORE:
                    share = "Custom only"
                else:
                    share = "does not fit"
                widgets["share"].setText(share)
                set_tone(widgets["share"], "muted" if selected else "faint")
                widgets["share"].show()
            widgets["checkbox"].setChecked(selected)
            widgets["checkbox"].setEnabled(custom)
            if widgets["core_field"] is not None:
                widgets["core_field"].setVisible(custom)
                for control in widgets["core_controls"]:
                    control.setEnabled(custom and selected)
            if routine.load == CORE_CYCLE:
                self.cores_button.setText(f"{app.cycle_cores_text()}  ▾")
                if not (custom and selected):
                    app.close_core_checklist()
            summary = routine.summary
            if custom and selected and routine.load == CORE_CYCLE:
                summary += f"\n{app.core_cycle_outline()}"  # what the time and Per core come to
            widgets["summary"].setText(summary)
            set_tone(widgets["summary"], "muted" if selected else "faint")

        if custom:
            total = app.custom_routine_minutes(phase)
            hint = "Custom: the ticked routines run from top to bottom, each for its own time. "
            hint += f"The phase lasts as long as they add up to: {total} min." if total else "Tick at least one and give it a time."
        elif minutes:
            ranked = sum(1 for widgets in self.rows.values() if widgets["routine"].load != SINGLE_CORE)
            hint = f"Automatic: {len(picked)} of {ranked} routines fit the phase's {minutes} min, the most valuable first, and share it."
            if CORE_CYCLE in picked:
                hint += " Core cycling runs first, one core at a time; the others then take turns on all cores."
            elif CORE_CYCLE in self.rows:
                needed = core_cycle_min_minutes(len(app.cpu_core_list))
                hint += f" Core cycling joins when the phase has room for its {needed} min (10 seconds per core)."
            if SINGLE_CORE in self.rows:
                hint += " Single core runs only when chosen under Custom."
        else:
            hint = "Automatic: the most valuable routines that fit the phase's time share it."
        self.hint_label.setText(hint)

    def _show_info(self, routine: Routine) -> None:
        message = f"{routine.summary}\n\n{routine.info}"
        cores = self.app.cpu_core_list
        if routine.load == SINGLE_CORE and cores:
            message += f"\n\nOn this processor Auto is {fastest_core(cores).label}."
        elif routine.load == CORE_CYCLE and cores:
            message += (
                f"\n\nThis processor has {len(cores)} cores, so the routine needs at least {core_cycle_min_minutes(len(cores))} min "
                "(more with a longer time per core)."
            )
            if self.app.routine_mode_vars[self.phase_key].get() == ROUTINES_CUSTOM:
                message += f" As set now: {self.app.core_cycle_outline()}."
        self.app._show_dialog(f"{routine.title} routine", message, size=(640, 520))


class StressTesterApp(QMainWindow):
    def __init__(self, root_path: Path) -> None:
        orchestrator = StressOrchestrator(root_path)
        settings = orchestrator.load_settings()
        # The application has to exist before its first window, and takes the interface scale with it.
        ensure_application(settings.get("ui_scaling") or 0.0)
        super().__init__()
        self.root_path = root_path
        self.orchestrator = orchestrator
        self.setWindowTitle("RWS Stress Tester")
        self.resize(1280, 860)
        self.setMinimumSize(1040, 700)

        self.settings = settings
        apply_theme(self.settings.get("ui_theme") or DEFAULT_THEME)
        self.orchestrator.configure_thermal_limits(self.settings)
        self.presets = self.orchestrator.load_presets()
        self.current_summary: dict[str, Any] | None = None

        self.test_vars: dict[str, Var[bool]] = {}
        self.duration_vars: dict[str, Var[str]] = {}
        self.phase_cards: dict[str, TestPhaseRow] = {}
        # Routines of the CPU and RAM phases (their Advanced sections): the mode, and what Custom has
        # ticked with which minutes. Kept here so the choices survive the screen being rebuilt.
        self.routine_mode_vars: dict[str, Var[str]] = {}
        self.routine_enabled_vars: dict[str, dict[str, Var[bool]]] = {}
        self.routine_minutes_vars: dict[str, dict[str, Var[str]]] = {}
        self.routine_panels: dict[str, RoutinePanel] = {}
        self.advanced_open: dict[str, bool] = {}
        self.cpu_core_list = cpu_cores()
        self.core_options = [AUTO_CORE_OPTION, *(f"Core {core.index}" for core in self.cpu_core_list)]
        self.single_core_var: Var[str] = Var(AUTO_CORE_OPTION)
        self.core_turn_var: Var[str] = Var(AUTO_CORE_OPTION)
        self.core_turn_var.watch(self._sync_cpu_routines)
        # Core cycling's Cores: a check mark per core (CpuCore.index), all ticked to begin with.
        self.cycle_core_vars: dict[int, Var[bool]] = {}
        for core in self.cpu_core_list:
            self.cycle_core_vars[core.index] = Var(True)
            self.cycle_core_vars[core.index].watch(self._sync_cpu_routines)
        self.core_checklist: CoreChecklist | None = None
        self.telemetry_labels: dict[str, QLabel] = {}
        self.telemetry_bars: dict[str, MeterBar] = {}
        self.telemetry_device_labels: dict[str, QLabel] = {}
        self.telemetry_sensor_choices: dict[str, dict[str, str | None]] = {}
        self.telemetry_selected_labels: dict[str, str] = {
            category.key: UNASSIGNED_SENSOR_OPTION for category in TELEMETRY_CATEGORIES
        }
        self.telemetry_inventory: list[dict[str, Any]] = []
        # Tones are colours by name (see ui_theme.TONES), so they hold for either skin.
        self.telemetry_status_summary = ""
        self.telemetry_status_tone = "warning"
        self.telemetry_header_status_text = ""
        self.telemetry_header_status_tone = "warning"
        self.telemetry_window: TelemetrySettingsWindow | None = None
        self.thermal_window: ThermalSettingsWindow | None = None
        self.pawnio_installer_path = self._find_pawnio_installer()
        self.pawnio_status: dict[str, Any] = {"is_installed": None, "is_running": None, "version": "", "error": ""}
        self._pawnio_prompted_this_launch = False
        self._pawnio_watch_pending = False
        self._setup_ready = False
        self._close_without_asking = False
        self.default_phase_duration_minutes = "5"

        self.default_ram_fill_percent = f"{RAM_FILL_PERCENT:g}"
        self.default_ram_safety_margin_gb = f"{RAM_SAFETY_MARGIN_GB:.1f}"
        self.default_gpu_resolution = "1280x720"
        self.ram_fill_var: Var[str] = Var(self.default_ram_fill_percent)
        self.ram_margin_var: Var[str] = Var(self.default_ram_safety_margin_gb)
        self.gpu_res_var: Var[str] = Var(self.default_gpu_resolution)
        self.detected_vram_gb = detect_vram_gb()
        self.vram_size_options = [str(size) for size in FURMARK_VRAM_TEST_SIZES_GB]
        self.default_vram_gb = str(recommended_vram_test_gb(self.detected_vram_gb))
        self.vram_gb_var: Var[str] = Var(self.default_vram_gb)

        # Storage phases test the chosen drive ("C:\\" first).
        drive_options = [location.mountpoint for location in storage_locations()]
        self.default_target_drive = drive_options[0] if drive_options else "C:\\"
        self.target_drive_var: Var[str] = Var(self.default_target_drive)
        self.drive_options = drive_options if drive_options else ["C:\\"]

        # Presets and the certificate.
        self.preset_var: Var[str] = Var("Custom")
        self.logo_var: Var[str] = Var(self.settings.get("logo_path", ""))
        self.generate_report_var: Var[bool] = Var(True)
        self.include_customer_name_var: Var[bool] = Var(bool(self.settings.get("include_customer_name", False)))
        self.customer_name_var: Var[str] = Var(self.settings.get("customer_name", ""))
        self.include_machine_name_var: Var[bool] = Var(bool(self.settings.get("include_machine_name", False)))
        self.certificate_machine_name_var: Var[str] = Var(self.settings.get("certificate_machine_name", ""))
        self.event_log_warnings_var: Var[bool] = Var(bool(self.settings.get("event_log_warnings", True)))

        self.completed_logs_data: list[dict[str, Any]] = []

        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)
        self._build_shell()
        self._load_presets_into_menu()
        self._refresh_telemetry_mapping_state(show_feedback=False, refresh_inventory=True, prompt_for_pawnio=False)
        # Once the window is up: what the last run left behind, then the sensors.
        after(150, self, self._run_startup_checks)
        self._event_pump = QTimer(self)
        self._event_pump.setInterval(EVENT_PUMP_INTERVAL_MS)
        self._event_pump.timeout.connect(self._drain_events)
        self._event_pump.start()

    def _build_shell(self) -> None:
        self.setup_frame = self._build_setup_screen()
        self.dashboard_frame = self._build_dashboard_screen()
        self.stack.addWidget(self.setup_frame)
        self.stack.addWidget(self.dashboard_frame)
        self._show_screen(self.setup_frame)

    def _show_screen(self, screen: QWidget) -> None:
        self.stack.setCurrentWidget(screen)
        # The keyboard focus starts on the screen itself, so no button is framed before Tab is used.
        screen.setFocus()

    def _build_setup_screen(self) -> QWidget:
        self._setup_ready = False
        terminal = theme.terminal_style()
        screen = QWidget()
        outer = QVBoxLayout(screen)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ---- Header: app name, sensor status, settings buttons
        header = QHBoxLayout()
        header.setContentsMargins(28, 20, 28, 14)
        header.setSpacing(0)
        brand = QVBoxLayout()
        brand.setSpacing(0)
        brand_size, brand_weight = (24, "bold") if terminal else (22, "semibold")
        name_row = QHBoxLayout()
        name_row.setSpacing(0)
        name_row.addWidget(build_label(display_case("RWS Stress Tester"), brand_size, brand_weight, heading_tone()))
        if terminal:
            cursor = build_label("_", brand_size, brand_weight, "accent")
            cursor.setFixedWidth(cursor.fontMetrics().horizontalAdvance("_") + 2)
            name_row.addWidget(cursor)
            self._blink_cursor(cursor)
        name_row.addStretch(1)
        brand.addLayout(name_row)
        brand.addWidget(build_label("hardware stability diagnostics" if terminal else "Hardware stability diagnostics", 12, tone="muted"))
        header.addLayout(brand)
        header.addStretch(1)
        self.telemetry_header_status_label = build_label("", 12, tone="warning", align=RIGHT)
        header.addWidget(self.telemetry_header_status_label)
        header.addSpacing(14)
        self.theme_switch = SegmentedButton(list(THEME_LABELS.values()), height=34)
        self.theme_switch.set(THEME_LABELS[current_theme()])
        self.theme_switch.picked.connect(self._on_theme_selected)
        header.addWidget(self.theme_switch)
        header.addSpacing(14)
        header.addWidget(build_button("Thermal settings", command=self._open_thermal_settings, width=140))
        header.addSpacing(8)
        header.addWidget(build_button("Assign sensors", command=self._open_telemetry_settings, width=140))
        outer.addLayout(header)

        content = QWidget()
        columns = QHBoxLayout(content)
        columns.setContentsMargins(28, 0, 16, 16)
        columns.setSpacing(16)
        outer.addWidget(build_scroll_area(content), 1)

        # ---- Left: test phases
        phases_panel = Panel("Test phases", "Phases run in this order. Switch on the ones to run and set their duration.")
        self.selection_summary_label = build_label("", 12, tone="muted")
        phases_panel.header.addWidget(self.selection_summary_label)
        phases_body = QVBoxLayout(phases_panel.body)
        phases_body.setContentsMargins(0, 0, 0, 0)
        phases_body.setSpacing(4)
        columns.addWidget(phases_panel, 3)

        test_rows = [
            ("cpu", "CPU", "y-cruncher · cores, boost clocks and voltage", None),
            ("ram", "RAM", "y-cruncher · memory and memory controller", [
                {"label": "Fill to", "kind": "entry", "variable": self.ram_fill_var, "width": 56, "unit": "%"},
                {"label": "Safety margin", "kind": "entry", "variable": self.ram_margin_var, "width": 56, "unit": "GB"},
            ]),
            ("gpu", "GPU", "FurMark · core, power and cooling", [{"label": "Resolution", "kind": "entry", "variable": self.gpu_res_var, "width": 100}]),
            ("vram", "VRAM", "FurMark · video memory", [{"label": "GB", "kind": "menu", "variable": self.vram_gb_var, "values": self.vram_size_options, "width": 70}]),
            ("storage_read", "Storage read", "DiskSpd · random reads", [{"label": "Drive", "kind": "menu", "variable": self.target_drive_var, "values": self.drive_options, "width": 90}]),
            ("storage_write", "Storage write", "DiskSpd · random writes", [{"label": "Drive", "kind": "menu", "variable": self.target_drive_var, "values": self.drive_options, "width": 90}]),
            ("psu", "PSU", "y-cruncher + FurMark · combined peak power", None),
        ]
        self.phase_cards.clear()
        self.routine_panels.clear()
        for key, title, description, extra in test_rows:
            if key not in self.test_vars:  # kept when the screen is rebuilt for another theme
                self.test_vars[key] = Var(False)
                self.duration_vars[key] = Var(self.default_phase_duration_minutes)
                self.test_vars[key].watch(self._refresh_selection_summary)
                self.duration_vars[key].watch(lambda phase=key: self._on_duration_changed(phase))
                if key in ROUTINES:
                    self._create_routine_vars(key)
            row = TestPhaseRow(
                title, description, self.test_vars[key], self.duration_vars[key], extra,
                advanced=(lambda phase=key: self._build_routine_panel(phase)) if key in ROUTINES else None,
                advanced_open=self.advanced_open.get(key, False),
                on_advanced_toggle=lambda is_open, phase=key: self.advanced_open.__setitem__(phase, is_open),
            )
            phases_body.addWidget(row)
            self.phase_cards[key] = row
        phases_body.addStretch(1)

        # ---- Right: presets, certificate, start
        side = QVBoxLayout()
        side.setSpacing(16)
        columns.addLayout(side, 2)

        preset_panel = Panel("Presets")
        preset_body = QGridLayout(preset_panel.body)
        preset_body.setContentsMargins(0, 0, 0, 0)
        preset_body.setHorizontalSpacing(8)
        preset_body.setVerticalSpacing(10)
        self.preset_menu = OptionMenu(self.preset_var, ["Custom"], width=200, command=self._apply_preset, expand=True)
        preset_body.addWidget(self.preset_menu, 0, 0, 1, 4)
        for column, (label, command) in enumerate(
            (
                ("Save as", self._save_preset),
                ("Load", lambda: self._apply_preset(self.preset_var.get())),
                ("Delete", self._delete_preset),
                ("Reset", self._reset_test_settings),
            )
        ):
            preset_body.addWidget(build_button(label, command=command, width=60, height=30, expand=True), 1, column)
            preset_body.setColumnStretch(column, 1)
        side.addWidget(preset_panel)

        certificate_panel = Panel("Certificate")
        certificate_body = QGridLayout(certificate_panel.body)
        certificate_body.setContentsMargins(0, 0, 0, 0)
        certificate_body.setHorizontalSpacing(12)
        certificate_body.setVerticalSpacing(8)
        certificate_body.setColumnStretch(1, 1)
        certificate_body.addWidget(CheckBox("Create PDF certificate", self.generate_report_var), 0, 0, 1, 3)
        certificate_body.setRowMinimumHeight(0, 30)
        certificate_body.addWidget(build_label("Logo", 13, tone="muted"), 1, 0)
        self.logo_entry = build_entry(self.logo_var, width=160, align=LEFT, expand=True)
        certificate_body.addWidget(self.logo_entry, 1, 1)
        certificate_body.addWidget(build_button("Browse", command=self._pick_logo, width=76, height=32), 1, 2)
        certificate_body.addWidget(CheckBox("Customer", self.include_customer_name_var), 2, 0)
        self.customer_name_entry = build_entry(self.customer_name_var, width=160, align=LEFT, expand=True)
        certificate_body.addWidget(self.customer_name_entry, 2, 1, 1, 2)
        certificate_body.addWidget(CheckBox("Machine", self.include_machine_name_var), 3, 0)
        self.certificate_machine_name_entry = build_entry(self.certificate_machine_name_var, width=160, align=LEFT, expand=True)
        certificate_body.addWidget(self.certificate_machine_name_entry, 3, 1, 1, 2)
        # A name can be typed only while its box is ticked.
        self.include_customer_name_var.watch(self._sync_certificate_field_states, owner=self.customer_name_entry)
        self.include_machine_name_var.watch(self._sync_certificate_field_states, owner=self.certificate_machine_name_entry)
        self._sync_certificate_field_states()
        side.addWidget(certificate_panel)

        event_log_panel = Panel("Windows event log")
        event_log_body = QVBoxLayout(event_log_panel.body)
        event_log_body.setContentsMargins(0, 0, 0, 0)
        event_log_body.setSpacing(8)
        event_log_body.addWidget(CheckBox("Show warnings worth checking", self.event_log_warnings_var, command=self._save_event_log_setting))
        event_log_body.addWidget(
            build_label(
                "Corrected hardware errors, driver and storage events are shown in yellow in the console and "
                "logs. They are not failures and do not affect the result or the certificate. Uncorrected "
                "hardware errors and GPU driver resets always fail the test.",
                12,
                tone="muted",
                wrap=True,
            )
        )
        side.addWidget(event_log_panel)

        start_panel = Panel()
        start_body = QVBoxLayout(start_panel.body)
        start_body.setContentsMargins(0, 0, 0, 0)
        start_body.setSpacing(12)
        self.start_summary_label = build_label("", 13, tone="muted")
        start_body.addWidget(self.start_summary_label)
        self.start_button = build_button(
            "> START DIAGNOSTICS" if terminal else "Start diagnostics",
            "primary",
            self._start_diagnostics,
            height=46,
            font=theme.ui_font(15, "semibold"),
            expand=True,
        )
        start_body.addWidget(self.start_button)
        side.addWidget(start_panel)
        side.addStretch(1)

        # Last, once everything they update exists: the rows of phases with chosen routines.
        self._setup_ready = True
        for key in self.routine_panels:
            self._sync_routines(key)
        self._refresh_selection_summary()
        return screen

    def _on_theme_selected(self, label: str) -> None:
        name = next((key for key, value in THEME_LABELS.items() if value == label), DEFAULT_THEME)
        if name != current_theme():
            # Not from inside the click: the switch is part of the screen that gets rebuilt.
            after(0, self, lambda: self._set_theme(name))

    def _set_theme(self, name: str) -> None:
        """Rebuild both screens in another skin. Form values, completed logs and console output are kept."""
        if self.orchestrator.is_session_running():
            self.theme_switch.set(THEME_LABELS[current_theme()])
            return
        self.close_core_checklist()
        for window in self.findChildren(QDialog):
            window.close()  # their titles and fonts are the old skin's
        self.telemetry_window = None
        self.thermal_window = None

        self.settings["ui_theme"] = apply_theme(name)
        try:
            self.orchestrator.save_settings(self.settings)
        except OSError:
            pass  # the skin still changes for this session

        console_text = self.console.toPlainText()
        showing_dashboard = self.stack.currentWidget() is self.dashboard_frame
        for screen in (self.setup_frame, self.dashboard_frame):
            self.stack.removeWidget(screen)
            screen.deleteLater()
        # Delete them now rather than on the next turn of the event loop: their widgets listen to
        # the form's values, and must not hear the changes made while the new screens are built.
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.telemetry_labels.clear()
        self.telemetry_bars.clear()
        self.telemetry_device_labels.clear()
        self._build_shell()
        self._load_presets_into_menu()
        self._apply_telemetry_state_to_ui()
        if console_text.strip():
            self.console.setPlainText(console_text)
            self._scroll_console_to_end()
        if showing_dashboard:
            self._show_screen(self.dashboard_frame)

    def _blink_cursor(self, cursor: QLabel) -> None:
        timer = QTimer(cursor)  # stops with the label, when the screen is rebuilt for another theme
        timer.timeout.connect(lambda: cursor.setText(" " if cursor.text() == "_" else "_"))
        timer.start(530)

    def _build_routine_panel(self, phase: str) -> RoutinePanel:
        self.routine_panels[phase] = RoutinePanel(self, phase)
        return self.routine_panels[phase]

    def _create_routine_vars(self, phase: str) -> None:
        self.routine_mode_vars[phase] = Var(ROUTINES_AUTOMATIC)
        self.routine_mode_vars[phase].watch(lambda: self._on_routine_mode_changed(phase))
        self.routine_enabled_vars[phase] = {}
        self.routine_minutes_vars[phase] = {}
        for routine in ROUTINES[phase]:
            enabled: Var[bool] = Var(False)
            minutes: Var[str] = Var(self.default_phase_duration_minutes)
            enabled.watch(lambda: self._sync_routines(phase))
            minutes.watch(lambda: self._sync_routines(phase))
            self.routine_enabled_vars[phase][routine.key] = enabled
            self.routine_minutes_vars[phase][routine.key] = minutes

    def custom_routine_minutes(self, phase: str) -> int:
        """Minutes the ticked routines of a phase add up to (those without a valid time count as none)."""
        return sum(
            self._parse_duration_minutes(self.routine_minutes_vars[phase][key].get()) or 0
            for key, enabled in self.routine_enabled_vars[phase].items()
            if enabled.get()
        )

    def open_core_checklist(self, anchor: QWidget) -> None:
        self.close_core_checklist()
        self.core_checklist = CoreChecklist(self, anchor)
        self.core_checklist.show()

    def close_core_checklist(self) -> None:
        checklist, self.core_checklist = self.core_checklist, None
        if alive(checklist):
            checklist.close()

    def _cycle_cores(self) -> tuple[int, ...] | None | str:
        """Core cycling's Cores: None while every core is ticked, the ticked ones, or what is wrong."""
        ticked = tuple(index for index, variable in self.cycle_core_vars.items() if variable.get())
        if not ticked:
            return "tick at least one core under Cores"
        return None if len(ticked) == len(self.cycle_core_vars) else ticked

    def cycle_cores_text(self) -> str:
        """What the Cores button says: All, the ticked cores, or how many when the list gets long."""
        ticked = self._cycle_cores()
        if ticked is None:
            return ALL_CORES_OPTION
        if isinstance(ticked, str):
            return "None"
        text = format_core_list(ticked)
        return text if len(text) <= 12 else f"{len(ticked)} of {len(self.cycle_core_vars)}"

    def _core_turn_seconds(self) -> int | None | str:
        """Core cycling's Per core field: None for Auto, the seconds, or what is wrong with it."""
        text = self.core_turn_var.get().strip()
        if not text or text.lower() == AUTO_CORE_OPTION.lower():
            return None
        try:
            seconds = int(text.lower().removesuffix("s").strip())
        except ValueError:
            return f"Per core must be {AUTO_CORE_OPTION} or a whole number of seconds"
        if seconds < CORE_SLICE_MIN_SECONDS:
            return f"Per core must be at least {CORE_SLICE_MIN_SECONDS} seconds"
        return seconds

    def core_cycle_outline(self) -> str:
        """What Core cycling's minutes and Per core come to on this processor, in a few words."""
        ticked = self._cycle_cores()
        if isinstance(ticked, str):
            return ticked
        cores = len(self.cpu_core_list) if ticked is None else len(ticked)
        minutes = self._parse_duration_minutes(self.routine_minutes_vars["cpu"][CORE_CYCLE].get())
        turn = self._core_turn_seconds()
        if isinstance(turn, str):
            return turn
        if not minutes or cores < 1:
            return "set its minutes"
        named = f"{cores} core{'s' if cores != 1 else ''}"
        if minutes < core_cycle_min_minutes(cores, turn):
            return f"needs at least {core_cycle_min_minutes(cores, turn)} min for {named} at {turn or CORE_SLICE_MIN_SECONDS} s each"
        slices = core_cycle_slices(minutes * 60, cores, turn)
        rounds = len(slices) / cores
        outline = f"{named if ticked is None else f'{named} of {len(self.cpu_core_list)}'}, {format_duration(slices[0])} each"
        if rounds == 1:
            return outline
        return f"{outline}, {rounds:g} rounds" if rounds == int(rounds) else f"{outline}, {len(slices)} turns ({rounds:.1f} rounds)"

    def _on_routine_mode_changed(self, phase: str) -> None:
        custom = self.routine_mode_vars[phase].get() == ROUTINES_CUSTOM
        if custom and not any(enabled.get() for enabled in self.routine_enabled_vars[phase].values()):
            # Start from what Automatic would run in the phase's time, then let the operator change it.
            minutes = self._parse_duration_minutes(self.duration_vars[phase].get()) or int(self.default_phase_duration_minutes)
            for key, share in default_custom_minutes(phase, minutes, len(self.cpu_core_list)).items():
                self.routine_minutes_vars[phase][key].set(str(share))
                self.routine_enabled_vars[phase][key].set(True)
        self._sync_routines(phase)

    def _on_duration_changed(self, phase: str) -> None:
        if phase in self.routine_panels and self.routine_mode_vars[phase].get() != ROUTINES_CUSTOM:
            self.routine_panels[phase].refresh()  # Automatic shows what fits the new time
        self._refresh_selection_summary()

    def _sync_cpu_routines(self) -> None:
        """After a change to Core cycling's cores or its time per core."""
        if "cpu" in self.routine_mode_vars:
            self._sync_routines("cpu")

    def _sync_routines(self, phase: str) -> None:
        """After a change to a phase's routines: its minutes follow a custom selection, and the row and
        the routine list show the current state."""
        if not self._setup_ready:
            return  # the screen is being built; it syncs every phase when it is done
        custom = self.routine_mode_vars[phase].get() == ROUTINES_CUSTOM
        if custom:
            total = str(self.custom_routine_minutes(phase))
            if self.duration_vars[phase].get() != total:
                self.duration_vars[phase].set(total)
        if phase in self.phase_cards:
            count = sum(1 for enabled in self.routine_enabled_vars[phase].values() if enabled.get())
            note = f"custom: {count} routine{'s' if count != 1 else ''} chosen under Advanced"
            self.phase_cards[phase].set_duration_locked(custom, note)
        if phase in self.routine_panels:
            self.routine_panels[phase].refresh()
        self._refresh_selection_summary()

    def _collect_routines(self, phase: str) -> list[RoutineSelection] | str:
        """The custom selection of a phase, or the reason it cannot run."""
        selections: list[RoutineSelection] = []
        for routine in ROUTINES[phase]:
            if not self.routine_enabled_vars[phase][routine.key].get():
                continue
            minutes = self._parse_duration_minutes(self.routine_minutes_vars[phase][routine.key].get())
            if minutes is None:
                return f"{routine.title} needs a whole number of minutes greater than zero"
            core = None
            if routine.load == SINGLE_CORE and self.single_core_var.get() != AUTO_CORE_OPTION:
                try:
                    core = int(self.single_core_var.get().split()[-1])
                except ValueError:
                    core = None
            turn = None
            cycled = None
            if routine.load == CORE_CYCLE:
                turn = self._core_turn_seconds()
                cycled = self._cycle_cores()
                for problem in (cycled, turn):
                    if isinstance(problem, str):
                        return f"{routine.title}: {problem}"
            selections.append(RoutineSelection(routine.key, minutes, core, turn, cycled))
        if not selections:
            return "tick at least one routine under Advanced, or switch its routines to Automatic"
        try:
            check_selection(phase, selections, len(self.cpu_core_list))
        except ValueError as exc:
            return str(exc)
        return selections

    def _refresh_selection_summary(self) -> None:
        if not self._setup_ready:
            return  # the screen is being built (or rebuilt for a theme): the labels come last
        selected = [key for key, var in self.test_vars.items() if var.get()]
        minutes = 0
        for key in selected:
            parsed = self._parse_duration_minutes(self.duration_vars[key].get())
            minutes += parsed or 0
        if not selected:
            summary = "No phases selected"
            detail = "Switch on at least one test phase."
        else:
            hours, mins = divmod(minutes, 60)
            total = f"{hours} h {mins:02d} min" if hours else f"{mins} min"
            summary = f"{len(selected)} of {len(self.test_vars)} selected · {total}"
            detail = f"{len(selected)} phase{'s' if len(selected) != 1 else ''} · about {total} of testing"
        self.selection_summary_label.setText(summary)
        self.start_summary_label.setText(detail)
        self.start_button.setEnabled(bool(selected))

    def _build_dashboard_screen(self) -> QWidget:
        terminal = theme.terminal_style()
        screen = QWidget()
        outer = QVBoxLayout(screen)
        outer.setContentsMargins(28, 20, 28, 20)
        outer.setSpacing(0)

        # ---- Header: current phase and timers
        header = QHBoxLayout()
        header.setSpacing(16)
        status = QVBoxLayout()
        status.setSpacing(0)
        self.phase_index_label = _reserve_line(build_label("WAITING", 11, "semibold", "faint"))
        status.addWidget(self.phase_index_label)
        self.phase_label = _reserve_line(build_label(display_case("Ready"), 26 if terminal else 24, "bold" if terminal else "semibold", heading_tone()))
        status.addWidget(self.phase_label)
        # Processor / graphics card the current phase runs on, e.g. "GPU  NVIDIA GeForce RTX 3080".
        self.tested_hardware_label = _reserve_line(build_label("", 15, "semibold", "accent"))
        status.addWidget(self.tested_hardware_label)
        flags = QHBoxLayout()
        flags.setSpacing(10)
        self.error_flag_label = _reserve_line(build_label("", 12, "semibold", "danger"))
        flags.addWidget(self.error_flag_label)
        self.phase_status_label = _reserve_line(build_label("", 12, tone="muted"))
        flags.addWidget(self.phase_status_label)
        flags.addStretch(1)
        status.addLayout(flags)
        self.warning_flag_label = _reserve_line(build_label("", 12, "semibold", "warning"))
        status.addWidget(self.warning_flag_label)
        header.addLayout(status, 1)

        timers = QHBoxLayout()
        timers.setSpacing(10)
        self.countdown_label = self._build_timer_tile(timers, "PHASE REMAINING")
        self.full_matrix_countdown_label = self._build_timer_tile(timers, "RUN REMAINING")
        header.addLayout(timers)
        outer.addLayout(header)
        outer.addSpacing(10)

        self.phase_progress = MeterBar(4)
        outer.addWidget(self.phase_progress)
        outer.addSpacing(16)

        middle = QHBoxLayout()
        middle.setSpacing(16)
        left = QVBoxLayout()
        left.setSpacing(16)
        middle.addLayout(left, 3)

        # ---- Telemetry: one card per device, each naming the hardware its sensors read
        telemetry_panel = Panel("Live telemetry")
        telemetry_body = QGridLayout(telemetry_panel.body)
        telemetry_body.setContentsMargins(0, 0, 0, 0)
        telemetry_body.setSpacing(8)
        for device, column, row, rowspan in (("cpu", 0, 0, 2), ("gpu", 1, 0, 2), ("ram", 2, 0, 1), ("storage", 2, 1, 1)):
            title, metrics = TELEMETRY_CARDS[device]
            telemetry_body.addWidget(self._build_telemetry_card(device, title, metrics), row, column, rowspan, 1)
            telemetry_body.setColumnStretch(column, 1)
        left.addWidget(telemetry_panel)
        self._refresh_telemetry_device_names()

        # ---- Engine output
        console_panel = Panel("Engine output")
        console_body = QVBoxLayout(console_panel.body)
        console_body.setContentsMargins(0, 0, 0, 0)
        self.console = QPlainTextEdit()
        self.console.setObjectName("console")
        self.console.setReadOnly(True)
        self.console.setUndoRedoEnabled(False)
        self.console.setFont(theme.mono_font(12))
        self.console.setMaximumBlockCount(CONSOLE_MAX_LINES)  # the oldest lines go when it is full
        self.console.setMinimumHeight(120)
        console_body.addWidget(self.console)
        self._console_formats: dict[str | None, QTextCharFormat] = {None: QTextCharFormat()}
        for kind, tone in (("error", "danger"), ("warning", "warning")):
            self._console_formats[kind] = QTextCharFormat()
            self._console_formats[kind].setForeground(theme.tone_color(tone))
        left.addWidget(console_panel, 1)

        # ---- Completed phases
        logs_panel = Panel("Completed phases")
        logs_panel.setMinimumWidth(320)
        logs_panel.header.addWidget(build_button("Refresh", "ghost", self._refresh_completed_logs_ui, width=70, height=26))
        logs_body = QVBoxLayout(logs_panel.body)
        logs_body.setContentsMargins(0, 0, 0, 0)
        logs_body.setSpacing(8)
        self.logs_status_label = build_label("", 12, tone="muted", wrap=True)
        logs_body.addWidget(self.logs_status_label)
        logs_list = QWidget()
        self.dashboard_logs_layout = QVBoxLayout(logs_list)
        self.dashboard_logs_layout.setContentsMargins(0, 0, 0, 0)
        self.dashboard_logs_layout.setSpacing(6)
        logs_body.addWidget(build_scroll_area(logs_list), 1)
        middle.addWidget(logs_panel, 2)
        outer.addLayout(middle, 1)
        outer.addSpacing(16)

        # ---- Footer actions
        footer = QHBoxLayout()
        self.abort_button = build_button("Abort session", "danger", self.orchestrator.abort_session, width=140)
        footer.addWidget(self.abort_button)
        footer.addStretch(1)
        # Enabled, and so in its primary colours, only when it is the next step.
        self.back_to_setup_button = build_button("Back to setup", "primary", self._back_to_setup, width=140)
        footer.addWidget(self.back_to_setup_button)
        outer.addLayout(footer)
        self._set_dashboard_controls(session_running=False)
        self._refresh_completed_logs_ui()
        return screen

    def _build_telemetry_card(self, device: str, title: str, metrics: tuple[tuple[str, str, bool], ...]) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        grid = QGridLayout(card)
        grid.setContentsMargins(12, 8, 12, 8)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(2)
        grid.setColumnStretch(0, 1)
        grid.addWidget(build_label(display_case(title), 11, "semibold", "faint"), 0, 0, 1, 2)
        # Model names are long: they wrap inside the card instead of widening its column.
        device_label = build_label("", 13, "semibold", heading_tone(), wrap=True)
        device_label.setMinimumWidth(80)
        grid.addWidget(device_label, 1, 0, 1, 2)
        self.telemetry_device_labels[device] = device_label
        grid.setRowMinimumHeight(2, 6)
        grid.addWidget(build_divider(), 3, 0, 1, 2)

        row = 4
        for key, label, has_bar in metrics:
            grid.setRowMinimumHeight(row, 4)
            grid.addWidget(build_label(label, 12, tone="muted"), row + 1, 0)
            value_label = build_label("-", 15, "semibold", align=RIGHT)
            grid.addWidget(value_label, row + 1, 1)
            self.telemetry_labels[key] = value_label
            if has_bar:
                bar = MeterBar(4)
                self.telemetry_bars[key] = bar
                grid.addWidget(bar, row + 2, 0, 1, 2)
            else:
                grid.setRowMinimumHeight(row + 2, 4)  # keeps the rows evenly spaced
            row += 3
        grid.setRowStretch(row, 1)
        grid.setRowMinimumHeight(row, 8)
        return card

    def _refresh_telemetry_device_names(self) -> None:
        """Name the hardware behind each card's assigned sensors, from the last sensor scan."""
        if not self.telemetry_device_labels:
            return
        mappings = self.settings.get("telemetry_mappings", {}) or {}
        hardware_by_sensor = {sensor.get("sensor_id"): sensor.get("hardware_name") for sensor in self.telemetry_inventory}
        for device, (_title, metrics) in TELEMETRY_CARDS.items():
            names = [hardware_by_sensor.get(mappings.get(key)) for key, _label, _has_bar in metrics if mappings.get(key)]
            name = next((name for name in names if name), "")
            if device == "cpu":
                name = self.orchestrator.cpu_name or name
            elif device == "ram":
                name = f"{psutil.virtual_memory().total / 1024 ** 3:.0f} GB total"
            label = self.telemetry_device_labels[device]
            label.setText(name or "No sensor assigned")
            set_tone(label, heading_tone() if name else "faint")

    @staticmethod
    def _build_timer_tile(row: QHBoxLayout, title: str) -> QLabel:
        terminal = theme.terminal_style()
        tile = QFrame()
        tile.setObjectName("tile")
        tile.setFixedSize(170, 70)
        layout = QVBoxLayout(tile)
        layout.setContentsMargins(8, 9, 8, 9)
        layout.setSpacing(0)
        layout.addWidget(build_label(title, 10, "semibold", "faint", align=Qt.AlignmentFlag.AlignCenter))
        value = build_label("--:--", 24 if terminal else 22, "bold" if terminal else "semibold", heading_tone(), align=Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(value, 1)
        row.addWidget(tile)
        return value

    def _load_presets_into_menu(self) -> None:
        values = ["Custom", *sorted(self.presets.keys())]
        self.preset_menu.set_values(values)
        if self.preset_var.get() not in values:
            self.preset_var.set("Custom")

    def _open_telemetry_settings(self, review_notice: str | None = None) -> None:
        window = self.telemetry_window
        if window is None or not alive(window):
            window = TelemetrySettingsWindow(self, review_notice=review_notice)
        elif review_notice is not None:
            window.set_review_notice(review_notice)
        window.show()
        window.raise_()
        window.activateWindow()

    def _run_startup_checks(self) -> None:
        """What the last run left behind, then PawnIO, then the sensors: they are assigned
        automatically and shown for review.

        The review happens until the user approves an assignment, and once more on the first launch
        with PawnIO running when the approved assignment was made without it.
        """
        self._show_crash_recovery_if_needed()
        install_started = self._maybe_prompt_pawnio_install()
        self._start_pawnio_watch()
        confirmed = bool(self.settings.get("sensor_assignment_confirmed"))
        pawnio_arrived = (
            confirmed
            and not self.settings.get("sensors_reviewed_with_pawnio", True)
            and self.pawnio_status.get("is_running") is True
        )
        if confirmed and not pawnio_arrived:
            self._assign_new_readings()
            return
        if install_started:
            return  # assign once the driver is up so the CPU sensors are included; the PawnIO watch opens the review
        if pawnio_arrived:
            notice = "PawnIO driver detected: sensors were re-scanned and assigned automatically."
        elif self._pawnio_problem():
            notice = "Sensors were assigned automatically, but without the PawnIO driver CPU readings may be missing."
        else:
            notice = "Sensors were assigned automatically."
        self._auto_assign_and_review(notice)

    def _apply_auto_assignment(self, keep_working: bool) -> bool:
        """Scan the sensors and assign every reading automatically. Returns False when the scan failed."""
        self._refresh_telemetry_mapping_state(show_feedback=False, refresh_inventory=True, prompt_for_pawnio=False)
        if not self.telemetry_inventory:
            return False  # keep the saved assignment rather than replacing it with nothing
        keep = self.settings.get("telemetry_mappings") if keep_working else None
        self._save_telemetry_mappings(auto_assign_sensors(self.telemetry_inventory, keep=keep))
        return True

    def _assign_new_readings(self) -> None:
        """Give readings added by an app update a sensor automatically; approved ones are left as they are."""
        new_keys = self.orchestrator.new_telemetry_readings
        if not new_keys or not self.telemetry_inventory:
            return
        automatic = auto_assign_sensors(self.telemetry_inventory)
        mappings = dict(self.settings.get("telemetry_mappings") or {})
        for key in new_keys:
            mappings[key] = mappings.get(key) or automatic.get(key)
        self.orchestrator.new_telemetry_readings = []
        self._save_telemetry_mappings(mappings)

    def _auto_assign_and_review(self, notice: str) -> None:
        # Readings the user picked earlier (approved, or changed in a review closed without
        # approving) are kept when they still work.
        if not self._apply_auto_assignment(keep_working=True):
            notice = "No sensors could be read, so nothing was assigned automatically."
        self._open_telemetry_settings(review_notice=notice)

    def _confirm_sensor_assignment(self) -> None:
        confirmation = {
            "sensor_assignment_confirmed": True,
            # Unknown (not Windows) counts as reviewed so the review is not asked for again.
            "sensors_reviewed_with_pawnio": self.pawnio_status.get("is_running") is not False,
        }
        if all(self.settings.get(key) == value for key, value in confirmation.items()):
            return
        self.settings.update(confirmation)
        self.orchestrator.save_settings(self.settings)

    def _pawnio_problem(self) -> str:
        """"missing", "not_running" (installed, driver not loaded) or "" when PawnIO is usable or unknown."""
        if self.pawnio_status.get("is_installed") is False:
            return "missing"
        if self.pawnio_status.get("is_running") is False:
            return "not_running"
        return ""

    def _start_pawnio_watch(self) -> None:
        if not self._pawnio_watch_pending and self.pawnio_status.get("is_running") is False:
            self._pawnio_watch_pending = True
            after(PAWNIO_WATCH_INTERVAL_MS, self, self._watch_pawnio)

    def _watch_pawnio(self) -> None:
        """Poll for a PawnIO driver installed while the app runs and pick it up without a restart."""
        self._pawnio_watch_pending = False
        self._refresh_pawnio_status()
        # Wait out a running test (rebuilding the sensor session would blind the thermal kill switch
        # for a moment) and any open modal dialog.
        if (
            not self.pawnio_status.get("is_running")
            or self.orchestrator.is_session_running()
            or QApplication.activeModalWidget() is not None
        ):
            self._pawnio_watch_pending = True
            after(PAWNIO_WATCH_INTERVAL_MS, self, self._watch_pawnio)
            return
        self._on_pawnio_driver_ready()

    def _on_pawnio_driver_ready(self) -> None:
        # LibreHardwareMonitor loads PawnIO modules when its session opens, so open a new one.
        self.orchestrator.reload_telemetry()
        self._refresh_telemetry_mapping_state(show_feedback=False, refresh_inventory=True, prompt_for_pawnio=False)
        if self._cpu_temperature_driver_needed():
            restart = self._show_dialog(
                "Restart Required",
                (
                    "The PawnIO driver is installed, but CPU temperature sensors still read nothing in this session.\n\n"
                    "Restart the app to finish setting up the sensors. If they still read nothing, restart Windows."
                ),
                dialog_type="warning",
                buttons=[("Later", "secondary", False), ("Restart App", "primary", True)],
                default_result=False,
            )
            if restart and self._restart_app():
                return
        self._auto_assign_and_review("PawnIO driver detected: sensors were re-scanned and assigned automatically.")

    def _restart_app(self) -> bool:
        if getattr(sys, "frozen", False):
            arguments = subprocess.list2cmdline(sys.argv[1:])
        else:
            arguments = subprocess.list2cmdline([str(Path(sys.argv[0]).resolve()), *sys.argv[1:]])
        # runas keeps the new instance elevated like this one; sensors need administrator rights.
        result = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, arguments or None, str(self.root_path), 1)
        if result <= 32:
            self._show_error("Restart Failed", "Unable to start the app again. Close it and start it again manually.")
            return False
        self.close_without_asking()
        return True

    def _refresh_pawnio_status(self) -> None:
        try:
            self.pawnio_status = self.orchestrator.get_pawnio_status()
        except Exception as exc:
            self.pawnio_status = {"is_installed": None, "is_running": None, "version": "", "error": str(exc)}

    def _find_pawnio_installer(self) -> Path | None:
        candidate_paths = [
            self.root_path / "Engines" / "PawnIO_Driver" / "PawnIO_setup.exe",
            self.root_path / "Engines" / "PawnIO_setup.exe",
            self.root_path / "Engines" / "PawnIO.exe",
        ]
        for path in candidate_paths:
            if path.exists():
                return path

        engines = self.root_path / "Engines"
        if engines.is_dir():
            for path in engines.rglob("*PawnIO*.exe"):
                if path.is_file():
                    return path
        return None

    def _cpu_temperature_driver_needed(self) -> bool:
        cpu_temp_category = next((category for category in TELEMETRY_CATEGORIES if category.key == "cpu_temp"), None)
        if cpu_temp_category is None:
            return False

        compatible_sensors = [
            sensor
            for sensor in self.telemetry_inventory
            if self._sensor_is_compatible_with_category(sensor, cpu_temp_category)
        ]
        return bool(compatible_sensors) and all(sensor.get("value") is None for sensor in compatible_sensors)

    def _maybe_prompt_pawnio_install(self) -> bool:
        """Offer the PawnIO installer once per launch when the driver is missing. Returns True if it was started."""
        if self._pawnio_prompted_this_launch:
            return False
        problem = self._pawnio_problem()
        heuristic_driver_needed = self.pawnio_status.get("is_installed") is None and self._cpu_temperature_driver_needed()
        if not problem and not heuristic_driver_needed:
            return False

        self._pawnio_prompted_this_launch = True
        no_restart_note = "The app picks up the driver as soon as the installation finishes; there is no need to restart it."
        if problem == "missing":
            title = "PawnIO Driver Not Installed"
            message = (
                "The PawnIO driver is not installed. Without it the CPU temperature cannot be read, "
                "so the thermal kill switch cannot protect the CPU.\n\n"
                f"{no_restart_note}\n\n"
                "Do you want to install the PawnIO driver now?"
            )
        elif problem == "not_running":
            title = "PawnIO Driver Not Running"
            message = (
                "The PawnIO driver is installed but not running, so CPU sensors cannot be read.\n\n"
                "Restart Windows, or reinstall the driver now. "
                f"{no_restart_note}"
            )
        else:
            title = "CPU Telemetry Driver Required"
            message = (
                "LibreHardwareMonitor detected CPU temperature sensors, but none of them are returning live data.\n\n"
                "This usually means the PawnIO driver is not installed.\n\n"
                "Do you want to launch the PawnIO installer now?"
            )
        should_install = self._show_dialog(
            title,
            message,
            dialog_type="warning",
            buttons=[
                ("Cancel", "secondary", False),
                ("Install PawnIO Driver", "danger", True),
            ],
            default_result=False,
        )
        return bool(should_install) and self._launch_pawnio_installer()

    def _launch_pawnio_installer(self) -> bool:
        installer_path = self.pawnio_installer_path
        if installer_path is None or not installer_path.exists():
            self._show_error(
                "Installer Missing",
                "PawnIO installer was not found in the Engines folder.",
            )
            return False

        result = ctypes.windll.shell32.ShellExecuteW(
            None,
            "runas",
            str(installer_path),
            None,
            str(installer_path.parent),
            1,
        )
        if result <= 32:
            self._show_error(
                "Installer Launch Failed",
                f"Unable to launch {installer_path.name}.",
            )
            return False
        # Do not show a follow-up modal here; it steals focus back from the installer.
        # The PawnIO watch notices the driver once the installation finishes.
        self._start_pawnio_watch()
        return True

    def _open_thermal_settings(self) -> None:
        window = self.thermal_window
        if window is None or not alive(window):
            window = ThermalSettingsWindow(self)
            window.open()  # blocks the app's window, not the event pump
        window.raise_()
        window.activateWindow()

    def _refresh_telemetry_mapping_state(
        self,
        show_feedback: bool = False,
        refresh_inventory: bool = True,
        prompt_for_pawnio: bool = True,
    ) -> None:
        self._refresh_pawnio_status()
        try:
            sensors = self.telemetry_inventory
            if refresh_inventory or not sensors:
                sensors = self.orchestrator.list_telemetry_sensors()
        except Exception as exc:
            self.telemetry_inventory = []
            self.telemetry_sensor_choices = {
                category.key: {UNASSIGNED_SENSOR_OPTION: None}
                for category in TELEMETRY_CATEGORIES
            }
            self.telemetry_selected_labels = {
                category.key: UNASSIGNED_SENSOR_OPTION for category in TELEMETRY_CATEGORIES
            }
            self.telemetry_status_summary = f"Telemetry discovery failed: {exc}"
            self.telemetry_status_tone = "danger"
            self.telemetry_header_status_text = "●  Sensor scan failed"
            self.telemetry_header_status_tone = "danger"
            self.orchestrator.configure_telemetry(self.settings.get("telemetry_mappings"))
            self._apply_telemetry_state_to_ui()
            return

        self.telemetry_inventory = sensors
        saved_mappings = self.settings.get("telemetry_mappings", {})
        invalid_saved_categories: list[str] = []
        unresolved_categories: list[str] = []
        no_data_categories: list[str] = []
        selected_labels: dict[str, str] = {}
        sensor_choices: dict[str, dict[str, str | None]] = {}
        sensors_by_id = {sensor.get("sensor_id"): sensor for sensor in sensors}

        for category in TELEMETRY_CATEGORIES:
            option_map = self._build_sensor_choices_for_category(category, sensors)
            sensor_choices[category.key] = option_map

            saved_sensor_id = saved_mappings.get(category.key) if isinstance(saved_mappings, dict) else None
            selected_label = self._find_label_for_sensor_id(option_map, saved_sensor_id)
            if selected_label is None:
                selected_label = UNASSIGNED_SENSOR_OPTION
                if saved_sensor_id:
                    invalid_saved_categories.append(category.label)
                else:
                    unresolved_categories.append(category.label)
            elif saved_sensor_id and sensors_by_id.get(saved_sensor_id, {}).get("value") is None:
                no_data_categories.append(category.label)

            selected_labels[category.key] = selected_label

        self.telemetry_sensor_choices = sensor_choices
        self.telemetry_selected_labels = selected_labels
        resolved_mappings = self._collect_telemetry_mappings_from_labels(selected_labels)
        changed = resolved_mappings != self.settings.get("telemetry_mappings", {})
        self.settings["telemetry_mappings"] = resolved_mappings
        self.orchestrator.configure_telemetry(resolved_mappings)
        if changed:
            self.orchestrator.save_settings(self.settings)

        self._update_telemetry_mapping_status(
            invalid_saved_categories=invalid_saved_categories,
            unassigned_categories=unresolved_categories,
            no_data_categories=no_data_categories,
            sensor_count=len(sensors),
            show_feedback=show_feedback,
        )
        if prompt_for_pawnio:
            self._maybe_prompt_pawnio_install()

    def _build_sensor_choices_for_category(
        self,
        category: Any,
        sensors: list[dict[str, Any]],
    ) -> dict[str, str | None]:
        option_map: dict[str, str | None] = {UNASSIGNED_SENSOR_OPTION: None}
        used_labels: set[str] = {UNASSIGNED_SENSOR_OPTION}

        compatible = [
            sensor
            for sensor in sensors
            if self._sensor_is_compatible_with_category(sensor, category)
        ]
        compatible.sort(key=lambda sensor: (sensor.get("hardware_name", ""), sensor.get("sensor_name", "")))
        for sensor in compatible:
            label = self._format_sensor_label(sensor)
            if label in used_labels:
                label = f"{label} [{sensor.get('sensor_id', '')}]"
            used_labels.add(label)
            option_map[label] = sensor.get("sensor_id")

        return option_map

    @staticmethod
    def _format_sensor_label(sensor: dict[str, Any]) -> str:
        hardware_name = sensor.get("hardware_name") or sensor.get("hardware_type") or "Unknown Hardware"
        sensor_name = sensor.get("sensor_name") or sensor.get("display_name") or "Unknown Sensor"
        value_suffix = " [no data]" if sensor.get("value") is None else ""
        return f"{hardware_name} | {sensor_name}{value_suffix}"

    @staticmethod
    def _find_label_for_sensor_id(option_map: dict[str, str | None], sensor_id: Any) -> str | None:
        if not sensor_id:
            return None
        for label, mapped_sensor_id in option_map.items():
            if mapped_sensor_id == sensor_id:
                return label
        return None

    @staticmethod
    def _sensor_is_compatible_with_category(sensor: dict[str, Any], category: Any) -> bool:
        return (
            sensor.get("sensor_type") == category.sensor_type
            and sensor.get("hardware_role") in set(category.hardware_roles)
        )

    def _collect_telemetry_mappings_from_labels(self, selected_labels: dict[str, str]) -> dict[str, str | None]:
        mappings: dict[str, str | None] = {}
        for category in TELEMETRY_CATEGORIES:
            selected_label = selected_labels.get(category.key, UNASSIGNED_SENSOR_OPTION)
            mappings[category.key] = self.telemetry_sensor_choices.get(category.key, {}).get(selected_label)
        return mappings

    def _save_telemetry_mappings(self, mappings: dict[str, str | None]) -> None:
        normalized_mappings = {
            category.key: mappings.get(category.key) or None
            for category in TELEMETRY_CATEGORIES
        }
        self.settings["telemetry_mappings"] = normalized_mappings
        self.orchestrator.configure_telemetry(normalized_mappings)
        self.orchestrator.save_settings(self.settings)
        self._refresh_telemetry_mapping_state(show_feedback=False, refresh_inventory=False)

    def _update_telemetry_mapping_status(
        self,
        invalid_saved_categories: list[str],
        unassigned_categories: list[str],
        no_data_categories: list[str],
        sensor_count: int,
        show_feedback: bool,
    ) -> None:
        parts = [f"Detected {sensor_count} LibreHardwareMonitor sensors."]
        if invalid_saved_categories:
            parts.append("Saved mappings no longer resolve: " + ", ".join(invalid_saved_categories) + ".")
        if unassigned_categories:
            parts.append("Unassigned categories: " + ", ".join(unassigned_categories) + ".")
        if no_data_categories:
            parts.append("Mapped sensors with no live reading: " + ", ".join(no_data_categories) + ".")
        pawnio_problem = self._pawnio_problem()
        if pawnio_problem == "missing":
            parts.append("PawnIO driver is not installed. Sensors and telemetry might not work correctly until it is installed.")
        elif pawnio_problem == "not_running":
            parts.append("PawnIO driver is installed but not running. Restart Windows or reinstall the driver.")
        elif show_feedback:
            parts.append("Telemetry mappings refreshed.")

        self.telemetry_status_summary = " ".join(parts)
        if invalid_saved_categories:
            self.telemetry_status_tone = "danger"
        elif unassigned_categories or no_data_categories or pawnio_problem:
            self.telemetry_status_tone = "warning"
        else:
            self.telemetry_status_tone = "accent"
        if invalid_saved_categories or unassigned_categories:
            self.telemetry_header_status_text = "●  Some sensors are not assigned"
            self.telemetry_header_status_tone = "danger"
        elif pawnio_problem:
            self.telemetry_header_status_text = (
                "●  PawnIO driver missing" if pawnio_problem == "missing" else "●  PawnIO driver not running"
            )
            self.telemetry_header_status_tone = "warning"
        else:
            self.telemetry_header_status_text = "●  All sensors assigned"
            self.telemetry_header_status_tone = "accent"
        self._apply_telemetry_state_to_ui()

    def _apply_telemetry_state_to_ui(self) -> None:
        self._refresh_telemetry_device_names()
        self.telemetry_header_status_label.setText(self.telemetry_header_status_text)
        set_tone(self.telemetry_header_status_label, self.telemetry_header_status_tone)
        if alive(self.telemetry_window):
            self.telemetry_window.apply_mapping_state()

    def _show_dialog(
        self,
        title: str,
        message: str,
        dialog_type: str = "info",
        buttons: list[tuple[str, str, Any]] | None = None,
        default_result: Any = None,
        size: tuple[int, int] = (560, 320),
    ) -> Any:
        dialog = AppMessageDialog(
            # Over the dialog that asks, when there is one (thermal limits, the review of the sensors).
            QApplication.activeModalWidget() or self,
            title=title,
            message=message,
            dialog_type=dialog_type,
            buttons=buttons,
            default_result=default_result,
            size=size,
        )
        return dialog.ask()

    def _show_info(self, title: str, message: str) -> None:
        self._show_dialog(title, message, dialog_type="info")

    def _show_warning(self, title: str, message: str) -> None:
        self._show_dialog(title, message, dialog_type="warning")

    def _show_error(self, title: str, message: str) -> None:
        self._show_dialog(title, message, dialog_type="error")

    def _ask_yes_no(self, title: str, message: str, confirm_label: str = "Yes", cancel_label: str = "Cancel") -> bool:
        result = self._show_dialog(
            title,
            message,
            dialog_type="question",
            buttons=[
                (cancel_label, "secondary", False),
                (confirm_label, "primary", True),
            ],
            default_result=False,
        )
        return bool(result)

    def _ask_string(self, title: str, prompt: str, default_value: str = "", confirm_label: str = "Save") -> str | None:
        dialog = AppInputDialog(
            self,
            title=title,
            prompt=prompt,
            default_value=default_value,
            confirm_label=confirm_label,
        )
        return dialog.ask()

    def _show_crash_recovery_if_needed(self) -> None:
        crash_state = self.orchestrator.check_crash_recovery(bool(self.settings.get("event_log_warnings", True)))
        if not crash_state:
            return
        test_key = str(crash_state.get("current_test", "") or "")
        failed_test = self.orchestrator._test_catalog().get(test_key, test_key or "Unknown")
        if crash_state.get("current_step"):
            failed_test += f"\nIt was running: {crash_state['current_step']}"
        run_id = crash_state.get("run_id") or "Unknown"
        if crash_state.get("system_restarted") is False:
            cause = (
                "The previous diagnostics run was interrupted, but Windows did not restart: the app was "
                "closed, killed or crashed, or the user signed out."
            )
        else:
            cause = "The previous diagnostics run was interrupted, most likely by a system crash or power loss."
        message = (
            f"{cause}\n\n"
            f"Test marked FAILED (System Crash): {failed_test}\n"
            f"Run: {run_id}"
        )
        for heading, lines in (
            ("Windows recorded since the phase started:", crash_state.get("windows_events") or []),
            ("Also logged, worth checking (not by itself a sign of failure):", crash_state.get("windows_warnings") or []),
        ):
            if lines:
                shown = "\n".join(f"- {line}" for line in lines[:5])
                more = f"\n(and {len(lines) - 5} more in the run summary)" if len(lines) > 5 else ""
                message += f"\n\n{heading}\n{shown}{more}"
        if crash_state.get("summary_path"):
            message += f"\n\nReconstructed run summary:\n{crash_state['summary_path']}"
        self._show_warning("Crash Recovery", message)

    def _pick_logo(self) -> None:
        default_dir = self.root_path / "Logotypes"
        if not default_dir.exists():
            default_dir = self.root_path

        dialog = AppFilePickerDialog(
            self,
            title="Select Report Logo",
            prompt="Choose the image used on the stability certificate.",
            initial_path=default_dir,
            file_extensions=(".png", ".jpg", ".jpeg"),
            shortcut_targets=[("Logotypes", default_dir)],
            confirm_label="Use Logo",
        )
        file_path = dialog.ask()
        if file_path:
            self.logo_var.set(file_path)

    def _save_event_log_setting(self) -> None:
        self.settings["event_log_warnings"] = bool(self.event_log_warnings_var.get())
        try:
            self.orchestrator.save_settings(self.settings)
        except OSError as exc:
            self._show_warning("Settings Not Saved", f"Unable to save settings.json:\n{exc}")

    def _sync_certificate_field_states(self) -> None:
        self.customer_name_entry.setEnabled(bool(self.include_customer_name_var.get()))
        self.certificate_machine_name_entry.setEnabled(bool(self.include_machine_name_var.get()))

    def _save_preset(self) -> None:
        name = self._ask_string("Preset Name", "Enter a preset name:", confirm_label="Save")
        if not name:
            return
        if name == RESERVED_PRESET_NAME:
            self._show_error("Invalid Name", f'"{RESERVED_PRESET_NAME}" is reserved. Choose a different preset name.')
            return
        if name in self.presets and not self._ask_yes_no(
            "Overwrite Preset",
            f'A preset named "{name}" already exists. Overwrite it?',
            confirm_label="Overwrite",
        ):
            return
        self.presets[name] = self._collect_form_state()
        self.orchestrator.save_presets(self.presets)
        self._load_presets_into_menu()
        self.preset_var.set(name)

    def _delete_preset(self) -> None:
        name = self.preset_var.get()
        if name in ("", "Custom") or name not in self.presets:
            return
        del self.presets[name]
        self.orchestrator.save_presets(self.presets)
        self.preset_var.set("Custom")
        self._load_presets_into_menu()

    def _reset_test_settings(self) -> None:
        for var in self.test_vars.values():
            var.set(False)
        for var in self.duration_vars.values():
            var.set(self.default_phase_duration_minutes)
        self.ram_fill_var.set(self.default_ram_fill_percent)
        self.ram_margin_var.set(self.default_ram_safety_margin_gb)
        self.gpu_res_var.set(self.default_gpu_resolution)
        self.vram_gb_var.set(self.default_vram_gb)
        target_drive = self.default_target_drive if self.default_target_drive in self.drive_options else self.drive_options[0]
        self.target_drive_var.set(target_drive)
        self._apply_routine_state({})
        self.preset_var.set("Custom")

    def _apply_preset(self, preset_name: str) -> None:
        payload = self.presets.get(preset_name)
        if not isinstance(payload, dict) or not payload:
            return
        enabled_map = payload.get("enabled", {})
        durations_map = payload.get("durations", {})
        for key, enabled in (enabled_map.items() if isinstance(enabled_map, dict) else []):
            if key in self.test_vars:
                self.test_vars[key].set(bool(enabled))
        for key, value in (durations_map.items() if isinstance(durations_map, dict) else []):
            if key in self.duration_vars:
                self.duration_vars[key].set(str(value))
        # Presets from before the percentage fields stored "ram_gb"; those keep the current values.
        if "ram_fill_percent" in payload:
            self.ram_fill_var.set(f"{payload['ram_fill_percent']:g}")
        if "ram_safety_margin_gb" in payload:
            self.ram_margin_var.set(f"{payload['ram_safety_margin_gb']:g}")

        saved_drive = str(payload.get("target_drive", "")).casefold()
        for option in self.drive_options:
            if option.casefold() == saved_drive:
                self.target_drive_var.set(option)
                break

        if "logo_path" in payload:
            self.logo_var.set(str(payload["logo_path"]))
        if "gpu_resolution" in payload:
            self.gpu_res_var.set(str(payload["gpu_resolution"]))
        if str(payload.get("vram_gb", "")) in self.vram_size_options:
            self.vram_gb_var.set(str(payload["vram_gb"]))
        if "generate_report" in payload:
            self.generate_report_var.set(bool(payload["generate_report"]))
        if "include_customer_name" in payload:
            self.include_customer_name_var.set(bool(payload["include_customer_name"]))
        if "customer_name" in payload:
            self.customer_name_var.set(str(payload["customer_name"]))
        if "include_machine_name" in payload:
            self.include_machine_name_var.set(bool(payload["include_machine_name"]))
        if "certificate_machine_name" in payload:
            self.certificate_machine_name_var.set(str(payload["certificate_machine_name"]))
        # Presets from before routines could be chosen run them automatically.
        self._apply_routine_state(payload.get("routines"))

    def _routine_state(self) -> dict[str, Any]:
        """The routine choices as saved in a preset."""
        cycled = self._cycle_cores()
        state: dict[str, Any] = {
            "single_core": self.single_core_var.get(),
            "core_turn": self.core_turn_var.get().strip(),
            # The cores Core cycling goes round, by number; "all" follows the processor it is loaded on.
            "cycle_cores": "all" if cycled is None else [] if isinstance(cycled, str) else list(cycled),
        }
        for phase in ROUTINES:
            state[phase] = {
                "mode": self.routine_mode_vars[phase].get(),
                "routines": {
                    key: {
                        "enabled": bool(self.routine_enabled_vars[phase][key].get()),
                        "minutes": self._parse_duration_minutes(self.routine_minutes_vars[phase][key].get()) or 0,
                    }
                    for key in self.routine_enabled_vars[phase]
                },
            }
        return state

    def _apply_routine_state(self, state: Any) -> None:
        """Set the routine choices from a preset; anything it does not say goes back to the default."""
        state = state if isinstance(state, dict) else {}
        for phase in ROUTINES:
            saved = state.get(phase)
            saved = saved if isinstance(saved, dict) else {}
            routines = saved.get("routines")
            routines = routines if isinstance(routines, dict) else {}
            # Automatic first, so the phase's own minutes are not overwritten while the routines change.
            self.routine_mode_vars[phase].set(ROUTINES_AUTOMATIC)
            for key in self.routine_enabled_vars[phase]:
                entry = routines.get(key)
                entry = entry if isinstance(entry, dict) else {}
                minutes = entry.get("minutes")
                valid = isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0
                self.routine_minutes_vars[phase][key].set(str(minutes) if valid else self.default_phase_duration_minutes)
                self.routine_enabled_vars[phase][key].set(bool(entry.get("enabled")) and valid)
            if saved.get("mode") == ROUTINES_CUSTOM and any(enabled.get() for enabled in self.routine_enabled_vars[phase].values()):
                self.routine_mode_vars[phase].set(ROUTINES_CUSTOM)
        core = str(state.get("single_core", AUTO_CORE_OPTION))
        self.single_core_var.set(core if core in self.core_options else AUTO_CORE_OPTION)
        self.core_turn_var.set(str(state.get("core_turn") or AUTO_CORE_OPTION))
        if isinstance(self._core_turn_seconds(), str):
            self.core_turn_var.set(AUTO_CORE_OPTION)  # a preset that was edited by hand
        # Cores this processor does not have (a preset from a bigger one) are left out; with none
        # of the saved cores here, all are ticked.
        saved_cores = state.get("cycle_cores")
        wanted = {index for index in saved_cores if index in self.cycle_core_vars} if isinstance(saved_cores, list) else set()
        for index, variable in self.cycle_core_vars.items():
            variable.set(not wanted or index in wanted)

    def _collect_form_state(self) -> dict[str, Any]:
        enabled = {key: var.get() for key, var in self.test_vars.items()}
        durations = {}
        for key, value in self.duration_vars.items():
            try:
                durations[key] = max(0, int(value.get() or 0))
            except ValueError:
                durations[key] = 0

        return {
            "enabled": enabled,
            "durations": durations,
            "logo_path": self.logo_var.get().strip(),
            "include_customer_name": self.include_customer_name_var.get(),
            "customer_name": self.customer_name_var.get().strip(),
            "include_machine_name": self.include_machine_name_var.get(),
            "certificate_machine_name": self.certificate_machine_name_var.get().strip(),
            "ram_fill_percent": self._parse_float(self.ram_fill_var.get(), RAM_FILL_PERCENT),
            "ram_safety_margin_gb": self._parse_float(self.ram_margin_var.get(), RAM_SAFETY_MARGIN_GB),
            "target_drive": self.target_drive_var.get(),
            "gpu_resolution": self.gpu_res_var.get(),
            "vram_gb": int(self.vram_gb_var.get()),
            "generate_report": self.generate_report_var.get(),
            "routines": self._routine_state(),
        }

    def _confirm_long_furmark_patterns(self, selections: dict[str, int]) -> bool:
        flagged_patterns: list[tuple[str, int]] = []
        pattern_labels = {
            "gpu": "GPU Stress",
            "vram": "GPU Memory (VRAM) Stress",
            "psu": "PSU / System Stress",
        }
        for key in ("gpu", "vram", "psu"):
            duration = int(selections.get(key, 0) or 0)
            if duration > 5:
                flagged_patterns.append((pattern_labels[key], duration))

        if not flagged_patterns:
            return True

        pattern_lines = "\n".join(f"- {label} ({duration} min)" for label, duration in flagged_patterns)
        should_continue = self._show_dialog(
            "Warning!",
            (
                "You are about to run the following FurMark-based stress pattern(s) for more than 5 minutes:\n"
                f"{pattern_lines}\n\n"
                "FurMark pushes the graphics card to its maximum power draw and thermal limits. "
                "In most cases, a 5-minute run is enough to confirm GPU and PSU stability because this workload is extremely aggressive.\n\n"
                "Recommended duration is 5 to 10 minutes. If you understand what you are about to do and want to continue, press Start."
            ),
            dialog_type="warning",
            buttons=[
                ("Cancel", "danger", False),
                ("Start", "success", True),
            ],
            default_result=False,
        )
        return bool(should_continue)

    @staticmethod
    def _parse_duration_minutes(raw_value: str) -> int | None:
        try:
            value = int(str(raw_value).strip())
        except ValueError:
            return None
        return value if value > 0 else None

    def _validate_start_inputs(
        self, payload: dict[str, Any]
    ) -> tuple[dict[str, int], float, float, int, dict[str, list[RoutineSelection]]] | None:
        catalog = self.orchestrator._test_catalog()
        selections: dict[str, int] = {}
        routines: dict[str, list[RoutineSelection]] = {}
        invalid_durations: list[str] = []
        for key, enabled_var in self.test_vars.items():
            if not enabled_var.get():
                selections[key] = 0
                continue
            if key in ROUTINES and self.routine_mode_vars[key].get() == ROUTINES_CUSTOM:
                chosen = self._collect_routines(key)
                if isinstance(chosen, str):
                    self._show_error("Validation Error", f"{catalog.get(key, key)}: {chosen}.")
                    return None
                routines[key] = chosen
                selections[key] = sum(selection.minutes for selection in chosen)
                continue
            minutes = self._parse_duration_minutes(self.duration_vars[key].get())
            if minutes is None:
                invalid_durations.append(catalog.get(key, key))
                continue
            selections[key] = minutes

        if invalid_durations:
            self._show_error(
                "Validation Error",
                "Enter a whole number of minutes greater than zero for:\n- " + "\n- ".join(invalid_durations),
            )
            return None

        if not any(selections.values()):
            self._show_error("Validation Error", "Select at least one test phase.")
            return None

        ram_fill_percent = self._parse_float(self.ram_fill_var.get(), float("nan"))
        ram_safety_margin_gb = self._parse_float(self.ram_margin_var.get(), float("nan"))
        if selections.get("ram", 0) > 0:
            low, high = RAM_FILL_PERCENT_RANGE
            if not (math.isfinite(ram_fill_percent) and low <= ram_fill_percent <= high):
                self._show_error("Validation Error", f"RAM Fill to must be a percentage between {low:g} and {high:g}.")
                return None
            if not (math.isfinite(ram_safety_margin_gb) and ram_safety_margin_gb >= RAM_SAFETY_MARGIN_MIN_GB):
                self._show_error("Validation Error", f"RAM safety margin must be at least {RAM_SAFETY_MARGIN_MIN_GB:g} GB.")
                return None
            # The phase sizes itself when it starts; check now that it would have something to test.
            test_gb = ram_test_size_gb(ram_fill_percent, ram_safety_margin_gb)
            if test_gb < RAM_TEST_MIN_GB:
                in_use_percent = psutil.virtual_memory().percent
                self._show_error(
                    "Validation Error",
                    f"{in_use_percent:.0f}% of memory is already in use, so filling it to {ram_fill_percent:g}% "
                    f"with a {ram_safety_margin_gb:g} GB safety margin leaves only {test_gb:.1f} GB to test.\n"
                    f"Raise Fill to, lower the safety margin or close other programs.",
                )
                return None

        uses_furmark = any(selections.get(key, 0) > 0 for key in ("gpu", "vram", "psu"))
        if uses_furmark and self.orchestrator.parse_resolution(payload["gpu_resolution"]) is None:
            self._show_error("Validation Error", "GPU resolution must look like 1280x720.")
            return None

        vram_gb = payload["vram_gb"] if selections.get("vram", 0) > 0 else 0
        if vram_gb and self.detected_vram_gb and vram_gb > self.detected_vram_gb - VRAM_HEADROOM_GB:
            if not self._ask_yes_no(
                "VRAM Test Size",
                (
                    f"The VRAM test is set to {vram_gb} GB, but this graphics card reports about "
                    f"{self.detected_vram_gb:.1f} GB of video memory.\n\n"
                    "Data that does not fit is moved to system RAM, so part of the test then exercises "
                    "system RAM and the PCIe link instead of the video memory. "
                    f"Recommended size for this card: {recommended_vram_test_gb(self.detected_vram_gb)} GB."
                ),
                confirm_label="Use Anyway",
                cancel_label="Cancel",
            ):
                return None

        return selections, ram_fill_percent, ram_safety_margin_gb, vram_gb, routines

    @staticmethod
    def _parse_float(text: str, default: float) -> float:
        try:
            return float(text.strip())
        except ValueError:
            return default

    def _confirm_thermal_protection(self, selections: dict[str, int]) -> bool:
        mappings = self.settings.get("telemetry_mappings", {}) or {}
        unprotected: list[str] = []
        if not mappings.get("cpu_temp"):
            unprotected.append("CPU Temperature")
        if any(selections.get(key, 0) > 0 for key in ("gpu", "vram", "psu")) and not mappings.get("gpu_temp"):
            unprotected.append("GPU Temperature")
        if not unprotected:
            return True

        return self._ask_yes_no(
            "Thermal Protection Inactive",
            (
                "The following sensors are not assigned:\n- "
                + "\n- ".join(unprotected)
                + "\n\nThe thermal kill switch cannot abort the test if these components overheat. "
                "Assign them via Assign Sensors before starting, or continue at your own risk."
            ),
            confirm_label="Start Anyway",
            cancel_label="Cancel",
        )

    def _start_diagnostics(self) -> None:
        if self.orchestrator.is_session_running():
            self._show_info("Session running", "A diagnostics session is still shutting down. Try again in a moment.")
            return

        payload = self._collect_form_state()
        self.settings["logo_path"] = payload["logo_path"]
        self.settings["include_customer_name"] = payload["include_customer_name"]
        self.settings["customer_name"] = payload["customer_name"]
        self.settings["include_machine_name"] = payload["include_machine_name"]
        self.settings["certificate_machine_name"] = payload["certificate_machine_name"]
        self.orchestrator.configure_telemetry(self.settings.get("telemetry_mappings"))
        try:
            self.orchestrator.save_settings(self.settings)
        except OSError as exc:
            self._show_warning("Settings Not Saved", f"Unable to save settings.json:\n{exc}")

        validated = self._validate_start_inputs(payload)
        if validated is None:
            return
        selections, ram_fill_percent, ram_safety_margin_gb, vram_gb, routines = validated

        if not self._confirm_thermal_protection(selections):
            return

        if not self._confirm_long_furmark_patterns(selections):
            return

        try:
            self.orchestrator.start_session(
                selections,
                self.settings,
                ram_fill_percent=ram_fill_percent,
                ram_safety_margin_gb=ram_safety_margin_gb,
                target_drive=payload["target_drive"],
                gpu_resolution=payload["gpu_resolution"],
                generate_report=payload["generate_report"],
                vram_gb=vram_gb,
                routines=routines,
            )
        except Exception as exc:
            self._show_error("Unable to start", str(exc))
            return

        self.console.clear()
        self.error_flag_label.setText("")
        self.warning_flag_label.setText("")
        self.phase_status_label.setText("")
        self.tested_hardware_label.setText("")
        self.phase_index_label.setText("STARTING")
        self._show_phase_title(display_case("Preparing first phase"), heading_tone())
        self.phase_progress.set_tone("accent")
        self.phase_progress.set(0)
        self.countdown_label.setText("--:--")
        self.full_matrix_countdown_label.setText("--:--")

        self.completed_logs_data = []
        self._set_dashboard_controls(session_running=True)
        self._refresh_completed_logs_ui()

        self.close_core_checklist()
        self._show_screen(self.dashboard_frame)

    def _back_to_setup(self) -> None:
        if self.orchestrator.session_thread and self.orchestrator.session_thread.is_alive():
            self._show_info("Session running", "Abort the current diagnostics session before returning to setup.")
            return
        self._show_screen(self.setup_frame)

    def _drain_events(self) -> None:
        for _ in range(MAX_EVENTS_PER_DRAIN):
            try:
                event = self.orchestrator.event_queue.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_event(event)
            except Exception as exc:  # keep the event pump alive no matter what one event does
                try:
                    self._append_console(f"[UI] Failed to process {event.get('type')} event: {exc}", is_error=True)
                except Exception:
                    pass

    def _handle_event(self, event: dict[str, Any]) -> None:
        event_type = event["type"]
        if event_type == EVENT_LOG:
            self._append_console(event["message"], is_error=event.get("is_error", False))
        elif event_type == EVENT_PHASE:
            self._update_phase(event)
        elif event_type == EVENT_TELEMETRY:
            self._update_telemetry(event["sample"])
        elif event_type == EVENT_ALERT:
            self.error_flag_label.setText("●  Issues detected")
            self._append_console(f"[ALERT] {event['message']}", is_error=True)
        elif event_type == EVENT_WARNING:
            self.warning_flag_label.setText("●  Windows event log warnings worth checking")
            self._append_console(f"[WARNING] {event['message']}", is_warning=True)
        elif event_type == EVENT_STATUS:
            self._append_console(f"[STATUS] {event['message']}")
        elif event_type == EVENT_PHASE_LOGS:
            self._add_completed_log(event["meta"])
        elif event_type == EVENT_FINISHED:
            self.current_summary = event["summary"]
            self._handle_finished(event["summary"])
        elif event_type == EVENT_ABORTED:
            self._handle_aborted(event["message"])

    def _append_console(self, line: str, is_error: bool = False, is_warning: bool = False) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        kind = "error" if is_error else "warning" if is_warning else None
        document = self.console.document()
        cursor = QTextCursor(document)
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if not document.isEmpty():
            cursor.insertBlock()
        cursor.insertText(f"[{timestamp}] {line}", self._console_formats[kind])
        self._scroll_console_to_end()

    def _scroll_console_to_end(self) -> None:
        bar = self.console.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _show_phase_title(self, text: str, tone: str) -> None:
        self.phase_label.setText(text)
        set_tone(self.phase_label, tone)

    def _update_phase(self, event: dict[str, Any]) -> None:
        self.phase_index_label.setText(f"PHASE {event['phase_index']} OF {event['total_phases']}")
        self._show_phase_title(display_case(event["label"]), heading_tone())
        self.tested_hardware_label.setText("     ".join(f"{role}  {name}" for role, name in event.get("tested_hardware", [])))
        phase_seconds = max(1.0, float(event.get("duration_minutes", 0) or 0) * 60)
        if event.get("finishing"):
            # Phase duration is over; engines get a short grace period to exit on their own.
            self.countdown_label.setText("FINISHING")
            self.phase_status_label.setText(
                f"Duration reached - waiting for engines to finish ({int(event.get('finishing_remaining_seconds', 0))}s max)"
            )
            self.phase_progress.set(1.0)
        else:
            # CPU and RAM phases say which routine, and which core, is running.
            activity = str(event.get("activity") or "")
            self.phase_status_label.setText(f"Running: {activity}" if activity else "")
            remaining = int(event["remaining_seconds"])
            mins, secs = divmod(max(0, remaining), 60)
            self.countdown_label.setText(f"{mins:02d}:{secs:02d}")
            self.phase_progress.set(max(0.0, min(1.0, 1.0 - remaining / phase_seconds)))

        total_remaining = int(event.get("total_remaining_seconds", 0))
        t_mins, t_secs = divmod(max(0, total_remaining), 60)
        t_hours, t_mins = divmod(t_mins, 60)
        self.full_matrix_countdown_label.setText(f"{t_hours}:{t_mins:02d}:{t_secs:02d}" if t_hours else f"{t_mins:02d}:{t_secs:02d}")

    def _update_telemetry(self, sample: dict[str, Any]) -> None:
        temperature_limits = {
            "cpu_temp": self.orchestrator.cpu_temp_limit_c,
            "gpu_temp": self.orchestrator.gpu_temp_limit_c,
        }
        scales = {
            "cpu_power": 250.0,
            "gpu_power": 450.0,
        }
        mappings = self.settings.get("telemetry_mappings", {})
        for key, value in sample.items():
            if key not in self.telemetry_labels:
                continue
            label = self.telemetry_labels[key]
            bar = self.telemetry_bars.get(key)
            if value is None:
                label.setText("No data" if mappings.get(key) else "Unassigned")
                set_tone(label, "faint")
                if bar is not None:
                    bar.set(0)
                continue
            category = TELEMETRY_CATEGORY_MAP[key]
            unit = SENSOR_READING_UNITS.get(category.sensor_type, "")
            if category.sensor_type == "Clock":
                label.setText(f"{value:.0f}{unit}")
                set_tone(label, heading_tone())
                continue
            tone = "accent"
            if key in temperature_limits:
                limit = temperature_limits[key]
                # Bars fill towards the abort limit and change colour as it gets close.
                fraction = value / limit if limit else 0.0
                tone = "danger" if value >= limit - 5 else "warning" if value >= limit - 15 else "accent"
            else:
                fraction = value / scales.get(key, 100.0)
            label.setText(f"{value:.1f}{unit}")
            set_tone(label, heading_tone() if tone == "accent" else tone)
            if bar is not None:
                bar.set_tone(tone)
                bar.set(max(0.0, min(1.0, float(fraction))))

    def _add_completed_log(self, meta: dict[str, Any]) -> None:
        log_file_path = str(meta.get("log_file_path", "") or "")
        if log_file_path and any(existing.get("log_file_path") == log_file_path for existing in self.completed_logs_data):
            return
        self.completed_logs_data.append(meta)
        self._refresh_completed_logs_ui()

    def _load_completed_logs_from_disk(self) -> None:
        if self.completed_logs_data:
            return

        run_dir = self.orchestrator.run_dir
        if run_dir is None and self.current_summary:
            run_id = str(self.current_summary.get("run_id", "") or "")
            if run_id:
                run_dir = self.root_path / "results" / run_id

        if run_dir is None:
            return

        payload = self.orchestrator.load_json(run_dir / "logs" / "engine_meta.json", [])
        if not isinstance(payload, list):
            return

        hydrated_logs: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            log_file_path = str(entry.get("log_file_path", "") or "")
            if log_file_path and log_file_path in seen_paths:
                continue
            if log_file_path:
                seen_paths.add(log_file_path)
            hydrated_logs.append(entry)

        if hydrated_logs:
            self.completed_logs_data = hydrated_logs
            self._refresh_completed_logs_ui()

    def _refresh_completed_logs_ui(self) -> None:
        count = len(self.completed_logs_data)
        failed = sum(1 for meta in self.completed_logs_data if meta.get("status") != "PASSED")
        if count == 0:
            status_text = "Each phase appears here when it finishes."
        elif failed:
            status_text = f"{count} finished · {failed} not passed"
        else:
            status_text = f"{count} finished · all passed"
        self.logs_status_label.setText(status_text)

        clear_layout(self.dashboard_logs_layout)
        for meta in self.completed_logs_data:
            row = ClickableFrame()
            row.setObjectName("card")
            row.setCursor(Qt.CursorShape.PointingHandCursor)
            layout = QHBoxLayout(row)
            layout.setContentsMargins(12, 8, 6, 10)
            texts = QVBoxLayout()
            texts.setSpacing(4)
            texts.addWidget(build_elided_label(meta["test_name"], 13, "semibold"))
            detail = QHBoxLayout()
            detail.setSpacing(8)
            detail.addWidget(build_pill(str(meta.get("status", ""))))
            detail.addWidget(build_label(format_duration(float(meta.get("duration_seconds", 0.0) or 0.0)), 12, tone="muted"))
            detail.addStretch(1)
            texts.addLayout(detail)
            layout.addLayout(texts, 1)
            layout.addWidget(build_button("View log", "ghost", lambda meta=meta: self._open_log_modal(meta), width=70, height=28))
            row.clicked.connect(lambda meta=meta: self._open_log_modal(meta))
            self.dashboard_logs_layout.addWidget(row)
        self.dashboard_logs_layout.addStretch(1)

    def _open_log_modal(self, meta: dict[str, Any]) -> None:
        LogViewerModal(self, meta).show()

    def _handle_finished(self, summary: dict[str, Any]) -> None:
        self._load_completed_logs_from_disk()
        verdict = summary["verdict"]
        stable = verdict == "CERTIFIED STABLE"
        self.phase_index_label.setText("RUN COMPLETE")
        self.tested_hardware_label.setText("")
        self._show_phase_title(verdict, "accent" if stable else "danger")
        self.phase_status_label.setText("Review the completed phases on the right.")
        self.phase_progress.set_tone("accent" if stable else "danger")
        self.phase_progress.set(1.0)
        self.countdown_label.setText("DONE")
        self.full_matrix_countdown_label.setText("DONE")
        self._set_dashboard_controls(session_running=False)
        report_path = summary.get("report_path", "")
        report_error = summary.get("report_error", "")
        message = verdict
        if warnings := summary.get("warnings") or []:
            message += (
                f"\n\nWindows logged {len(warnings)} event(s) worth checking. They did not affect the result "
                "and are not on the certificate; see the yellow lines in the console and phase logs."
            )
        if report_path:
            message += f"\n\nReport saved to:\n{report_path}"
        elif report_error:
            message += f"\n\n{report_error}"
        else:
            message += "\n\nCertificate generation was disabled for this run."
        if summary.get("run_id"):
            message += f"\n\nRun artifacts:\n{self.root_path / 'results' / summary['run_id']}"
        # Shown from the event loop rather than from inside the event pump, which keeps running under it.
        show = self._show_warning if report_error else self._show_info
        after(50, self, lambda: show("Diagnostics Complete", message))

    def _handle_aborted(self, message: str) -> None:
        self.current_summary = None
        self._append_console(f"[STATUS] {message}")
        self.phase_index_label.setText("RUN STOPPED")
        self.tested_hardware_label.setText("")
        self._show_phase_title(display_case("Session aborted"), "warning")
        self.phase_status_label.setText("Review the engine output and any completed phases.")
        self.phase_progress.set_tone("warning")
        self.countdown_label.setText("--:--")
        self.full_matrix_countdown_label.setText("--:--")
        self._set_dashboard_controls(session_running=False)

    def _set_dashboard_controls(self, session_running: bool) -> None:
        self.abort_button.setEnabled(session_running)
        self.back_to_setup_button.setEnabled(not session_running)

    def close_without_asking(self) -> None:
        """Close on a signal (Ctrl+C in the terminal, the session ending): stop the run and go."""
        self._close_without_asking = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._close_without_asking and self.orchestrator.is_session_running() and not self._ask_yes_no(
            "Abort Diagnostics",
            "A diagnostics session is running. Closing the app will abort it and no certificate will be generated.",
            confirm_label="Abort And Close",
            cancel_label="Keep Running",
        ):
            event.ignore()
            return
        self._event_pump.stop()
        self.close_core_checklist()
        self.orchestrator.shutdown()
        event.accept()


def run(root_path: Path) -> int:
    """Open the app's window and run until it is closed. Returns the exit code."""
    window = StressTesterApp(root_path)
    for number in (signal.SIGINT, signal.SIGTERM):
        # Python acts on a signal the next time it runs, which the event pump makes soon.
        signal.signal(number, lambda *_args: window.close_without_asking())
    window.showMaximized()
    return QApplication.instance().exec()
