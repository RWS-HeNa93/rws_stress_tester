"""The windows the app opens over its two screens: messages and questions, the logo picker, the
log viewer, sensor assignment and the thermal limits."""

from __future__ import annotations

import ctypes
import math
import os
import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil
from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QGuiApplication, QImageIOHandler, QImageReader, QPainter, QPixmap, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPlainTextEdit, QVBoxLayout, QWidget

import ui_theme as theme
from orchestrator import STDERR_PREFIX, WARNING_NOTE_PREFIX, describe_exit_code, is_error_line
from telemetry import CPU_TEMP_LIMIT_C, GPU_TEMP_LIMIT_C, TELEMETRY_CATEGORIES
from ui_widgets import (
    ClickableFrame,
    OptionMenu,
    Panel,
    Var,
    build_button,
    build_divider,
    build_elided_label,
    build_entry,
    build_label,
    build_pill,
    build_scroll_area,
    clear_layout,
    format_duration,
    open_with_desktop,
    restyle,
    set_tone,
)

if TYPE_CHECKING:
    from ui import StressTesterApp

UNASSIGNED_SENSOR_OPTION = "Unassigned"
SENSOR_READING_UNITS = {"Temperature": " °C", "Load": "%", "Power": " W", "Clock": " MHz"}
SENSOR_WINDOW_DESCRIPTION = "Choose which LibreHardwareMonitor sensor feeds each reading. Temperatures drive the thermal kill switch."
SENSOR_REVIEW_DESCRIPTION = (
    "Check that each reading names the right device and shows a plausible live value, "
    "change any that look wrong, then click Approve. Temperatures drive the thermal kill switch."
)
# The cap keeps the log viewer quick to open after a multi-hour run with a chatty engine.
LOG_VIEWER_MAX_LINES = 20000
LEFT = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter


def _build_sheet(dialog: QDialog, title: str, tone: str) -> QVBoxLayout:
    """Window chrome shared by the small dialogs: accent strip, title. Returns the content layout."""
    dialog.setObjectName("sheet")
    dialog.setWindowTitle(title)
    outer = QVBoxLayout(dialog)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.setSpacing(0)
    strip = QFrame()
    strip.setObjectName("strip")
    strip.setProperty("tone", tone)
    strip.setFixedHeight(3)
    outer.addWidget(strip)
    content = QVBoxLayout()
    content.setContentsMargins(24, 18, 24, 20)
    content.setSpacing(0)
    outer.addLayout(content, 1)
    terminal = theme.terminal_style()
    content.addWidget(build_label(theme.terminal_title(title), 16 if terminal else 17, "semibold", tone if terminal else "text"))
    return content


def _button_bar(*buttons: QWidget) -> QHBoxLayout:
    bar = QHBoxLayout()
    bar.setSpacing(8)
    bar.addStretch(1)
    for button in buttons:
        bar.addWidget(button)
    return bar


def _read_only_text(name: str) -> QPlainTextEdit:
    box = QPlainTextEdit()
    box.setObjectName(name)
    box.setReadOnly(True)
    box.setUndoRedoEnabled(False)
    return box


class AppMessageDialog(QDialog):
    """A message with one or more answers. `buttons` are (label, role, value); ask() returns the
    value of the one clicked, or `default_result` when the dialog is closed another way."""

    def __init__(
        self,
        master: QWidget,
        title: str,
        message: str,
        dialog_type: str = "info",
        buttons: list[tuple[str, str, Any]] | None = None,
        default_result: Any = None,
        size: tuple[int, int] = (560, 320),
    ) -> None:
        super().__init__(master)
        self.answer = default_result
        self.setModal(True)
        self.resize(*size)
        self.setMinimumSize(480, 260)

        content = _build_sheet(self, title, theme.dialog_tone(dialog_type))
        self.message_box = _read_only_text("message")
        self.message_box.setFrameShape(QFrame.Shape.NoFrame)
        self.message_box.setFont(theme.ui_font(13))
        self.message_box.setPlainText(message)
        content.addSpacing(10)
        content.addWidget(self.message_box, 1)
        content.addSpacing(16)

        made = [
            build_button(label, role, lambda value=value: self._choose(value), width=110)
            for label, role, value in buttons or [("OK", "primary", True)]
        ]
        if buttons is None:
            made[0].setDefault(True)  # Enter closes a plain notice; a question is answered with a click
        content.addLayout(_button_bar(*made))

    def _choose(self, value: Any) -> None:
        self.answer = value
        self.accept()

    def ask(self) -> Any:
        self.exec()
        self.deleteLater()
        return self.answer


class AppInputDialog(QDialog):
    def __init__(
        self,
        master: QWidget,
        title: str,
        prompt: str,
        default_value: str = "",
        confirm_label: str = "Save",
        cancel_label: str = "Cancel",
    ) -> None:
        super().__init__(master)
        self.answer: str | None = None
        self.setModal(True)
        self.setFixedSize(480, 220)

        content = _build_sheet(self, title, "accent")
        content.addSpacing(8)
        content.addWidget(build_label(prompt, 13, tone="muted"))
        content.addSpacing(6)
        self.entry = build_entry(None, 380, align=LEFT, expand=True)
        self.entry.setText(default_value)
        self.entry.selectAll()
        self.entry.returnPressed.connect(self._submit)
        content.addWidget(self.entry)
        content.addStretch(1)
        content.addLayout(
            _button_bar(
                build_button(cancel_label, "secondary", self.reject, width=110),
                build_button(confirm_label, "primary", self._submit, width=110),
            )
        )
        self.entry.setFocus()

    def _submit(self) -> None:
        self.answer = self.entry.text().strip() or None
        self.accept()

    def ask(self) -> str | None:
        self.exec()
        self.deleteLater()
        return self.answer


class AppFilePickerDialog(QDialog):
    """Picks an image file: folders and matching files on the left, a preview on the right."""

    THUMBNAIL = (40, 40)
    PREVIEW = (320, 240)

    def __init__(
        self,
        master: QWidget,
        title: str,
        prompt: str,
        initial_path: Path,
        file_extensions: tuple[str, ...],
        shortcut_targets: list[tuple[str, Path]] | None = None,
        confirm_label: str = "Use File",
        cancel_label: str = "Cancel",
    ) -> None:
        super().__init__(master)
        self.answer: str | None = None
        self.image_cache: dict[tuple[str, tuple[int, int]], QPixmap | None] = {}
        self.file_rows: dict[Path, tuple[ClickableFrame, Any]] = {}
        self.file_extensions = {
            suffix.lower() if suffix.startswith(".") else f".{suffix.lower()}"
            for suffix in file_extensions
        }
        self.shortcut_targets: list[tuple[str, Path]] = []
        seen_targets: set[str] = set()
        for label, target in shortcut_targets or []:
            target_path = Path(target)
            if not target_path.exists():
                continue
            target_key = str(target_path)
            if target_key in seen_targets:
                continue
            seen_targets.add(target_key)
            self.shortcut_targets.append((label, target_path))

        self.current_dir = self._resolve_initial_dir(Path(initial_path))
        self.selected_path: Path | None = None
        if Path(initial_path).is_file() and self._is_allowed_file(Path(initial_path)):
            self.selected_path = Path(initial_path)
            self.current_dir = self.selected_path.parent

        self.location_targets = self._build_location_targets()
        self.location_map = {label: path for label, path in self.location_targets}
        self.location_var: Var[str] = Var("")

        self.setWindowTitle(title)
        self.setModal(True)
        self.resize(1080, 760)
        self.setMinimumSize(900, 620)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(0)

        header = QHBoxLayout()
        titles = QVBoxLayout()
        titles.setSpacing(2)
        titles.addWidget(build_label(theme.terminal_title(title), 20, "semibold", theme.heading_tone()))
        titles.addWidget(build_label(prompt, 12, tone="muted"))
        header.addLayout(titles, 1)
        self.location_menu = OptionMenu(self.location_var, list(self.location_map.keys()), width=280, command=self._open_location_from_menu)
        header.addWidget(self.location_menu)
        outer.addLayout(header)
        outer.addSpacing(12)

        listing_body = QHBoxLayout()
        listing_body.setSpacing(12)
        list_frame = QFrame()
        list_frame.setObjectName("listing")
        list_frame_layout = QVBoxLayout(list_frame)
        list_frame_layout.setContentsMargins(4, 6, 4, 6)
        rows = QWidget()
        self.list_layout = QVBoxLayout(rows)
        self.list_layout.setContentsMargins(6, 0, 6, 0)
        self.list_layout.setSpacing(6)
        self.list_area = build_scroll_area(rows)
        list_frame_layout.addWidget(self.list_area)
        listing_body.addWidget(list_frame, 3)

        preview_frame = QFrame()
        preview_frame.setObjectName("listing")
        preview = QVBoxLayout(preview_frame)
        preview.setContentsMargins(16, 14, 16, 16)
        preview.setSpacing(0)
        preview.addWidget(build_label("Preview", 14, "semibold"))
        preview.addSpacing(8)
        self.preview_image_label = build_label("", 12, tone="faint", align=Qt.AlignmentFlag.AlignCenter)
        self.preview_image_label.setObjectName("preview")
        self.preview_image_label.setMinimumSize(self.PREVIEW[0], self.PREVIEW[1] + 20)
        preview.addWidget(self.preview_image_label, 1)
        preview.addSpacing(12)
        self.preview_name_label = build_label("", 14, "semibold", "muted", wrap=True)
        preview.addWidget(self.preview_name_label)
        preview.addSpacing(4)
        self.preview_meta_label = build_label("", 12, tone="faint", wrap=True)
        preview.addWidget(self.preview_meta_label)
        listing_body.addWidget(preview_frame, 2)
        outer.addLayout(listing_body, 1)
        outer.addSpacing(14)

        footer = QHBoxLayout()
        footer.setSpacing(0)
        footer.addWidget(build_label("Selected", 12, tone="muted"))
        footer.addSpacing(10)
        self.selected_entry = build_entry(None, 200, align=LEFT, expand=True)
        self.selected_entry.setReadOnly(True)
        footer.addWidget(self.selected_entry, 1)
        footer.addSpacing(12)
        footer.addWidget(build_button(cancel_label, "secondary", self.reject, width=100))
        footer.addSpacing(8)
        self.confirm_button = build_button(confirm_label, "primary", self._submit, width=110)
        footer.addWidget(self.confirm_button)
        outer.addLayout(footer)

        self._refresh_listing()
        self.location_menu.setFocus()

    def _resolve_initial_dir(self, initial_path: Path) -> Path:
        if initial_path.exists():
            if initial_path.is_dir():
                return initial_path
            if initial_path.is_file():
                return initial_path.parent

        if initial_path.parent.exists():
            return initial_path.parent

        for _label, target in self.shortcut_targets:
            if target.is_dir():
                return target
            if target.parent.exists():
                return target.parent

        home_dir = Path.home()
        return home_dir if home_dir.exists() else Path.cwd()

    def _build_location_targets(self) -> list[tuple[str, Path]]:
        locations: list[tuple[str, Path]] = []
        seen_paths: set[str] = set()

        def add_location(label: str, path: Path) -> None:
            target = Path(path)
            if not target.exists() or not target.is_dir():
                return
            path_key = str(target).casefold()
            if path_key in seen_paths:
                return
            seen_paths.add(path_key)
            locations.append((label, target))

        for label, path in self.shortcut_targets:
            add_location(label, path)

        home_dir = Path.home()
        standard_dirs = [
            ("Desktop", home_dir / "Desktop"),
            ("Documents", home_dir / "Documents"),
            ("Downloads", home_dir / "Downloads"),
            ("Pictures", home_dir / "Pictures"),
            ("Music", home_dir / "Music"),
            ("Videos", home_dir / "Videos"),
        ]
        for label, path in standard_dirs:
            add_location(label, path)

        drive_roots: list[Path] = []
        seen_drives: set[str] = set()
        for partition in psutil.disk_partitions(all=False):
            raw_mount = partition.mountpoint or partition.device
            if not raw_mount:
                continue
            normalized_mount = raw_mount.rstrip("\\/") + "\\"
            drive_key = normalized_mount.casefold()
            if drive_key in seen_drives:
                continue
            seen_drives.add(drive_key)
            drive_path = Path(normalized_mount)
            if drive_path.exists() and drive_path.is_dir():
                drive_roots.append(drive_path)
        for drive_path in sorted(drive_roots, key=lambda item: str(item).upper()):
            add_location(str(drive_path), drive_path)

        if not locations:
            add_location(str(self.current_dir), self.current_dir)

        return locations

    @staticmethod
    def _path_contains(path: Path, candidate: Path) -> bool:
        return path == candidate or candidate in path.parents

    def _sync_location_menu(self) -> None:
        if not self.location_targets:
            return

        best_label = self.location_targets[0][0]
        best_depth = -1
        current_dir = self.current_dir
        for label, target in self.location_targets:
            if self._path_contains(current_dir, target):
                depth = len(target.parts)
                if depth > best_depth:
                    best_label = label
                    best_depth = depth
        self.location_var.set(best_label)

    def _open_location_from_menu(self, selected_label: str) -> None:
        target = self.location_map.get(selected_label)
        if target is not None:
            self._open_directory(target)

    def _is_allowed_file(self, path: Path) -> bool:
        return path.is_file() and path.suffix.lower() in self.file_extensions

    @staticmethod
    def _is_hidden_path(path: Path) -> bool:
        if path.name.startswith("."):
            return True
        if os.name == "nt":
            try:
                attributes = ctypes.windll.kernel32.GetFileAttributesW(str(path))
            except Exception:
                return False
            if attributes == -1:
                return False
            return bool(attributes & 0x2 or attributes & 0x4)  # hidden or system
        return False

    @staticmethod
    def _format_file_size(size_bytes: int) -> str:
        size = float(size_bytes)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024.0 or unit == "GB":
                return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024.0
        return f"{size_bytes} B"

    @staticmethod
    def _format_timestamp(timestamp: float) -> str:
        return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")

    @staticmethod
    def _image_dimensions(path: Path) -> tuple[int, int]:
        """Width and height as the image is shown (a photo's rotation applied). Raises ValueError."""
        reader = QImageReader(str(path))
        reader.setAutoTransform(True)
        if not reader.canRead():
            raise ValueError(reader.errorString())
        size = reader.size()
        if not size.isValid():
            image = reader.read()
            if image.isNull():
                raise ValueError(reader.errorString())
            return image.width(), image.height()
        if reader.transformation() & QImageIOHandler.Transformation.TransformationRotate90:
            size.transpose()
        return size.width(), size.height()

    def _load_pixmap(self, path: Path, size: tuple[int, int]) -> QPixmap | None:
        """The image scaled to fit `size`, or None when it cannot be read."""
        cache_key = (str(path), size)
        if cache_key in self.image_cache:
            return self.image_cache[cache_key]

        ratio = self.devicePixelRatioF()
        box = QSize(round(size[0] * ratio), round(size[1] * ratio))
        reader = QImageReader(str(path))
        reader.setAutoTransform(True)
        full = reader.size()
        longest = max(box.width(), box.height())
        if full.isValid() and max(full.width(), full.height()) > 2 * longest:
            # Decode large photos at a reduced size; the exact fit follows below.
            reader.setScaledSize(full.scaled(2 * longest, 2 * longest, Qt.AspectRatioMode.KeepAspectRatio))
        image = reader.read()
        pixmap: QPixmap | None = None
        if not image.isNull():
            if image.width() > box.width() or image.height() > box.height():
                image = image.scaled(box, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            image.setDevicePixelRatio(ratio)
            pixmap = QPixmap.fromImage(image)

        self.image_cache[cache_key] = pixmap
        return pixmap

    def _get_folder_icon(self, size: tuple[int, int]) -> QPixmap:
        cache_key = ("__folder__", size)
        cached = self.image_cache.get(cache_key)
        if cached is not None:
            return cached

        ratio = self.devicePixelRatioF()
        width, height = size
        pixmap = QPixmap(round(width * ratio), round(height * ratio))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        body_left, body_top = max(3, width * 0.14), max(12, height * 0.34)
        body_right, body_bottom = width - max(3, width * 0.08), height - max(5, height * 0.14)
        tab_left, tab_top = max(5, width * 0.14), max(5, height * 0.18)
        painter.setBrush(theme.qcolor("BORDER_STRONG"))
        painter.drawRoundedRect(QRectF(tab_left, tab_top, width * 0.48 - tab_left, height * 0.42 - tab_top), 4, 4)
        painter.setBrush(theme.qcolor("ACCENT_BG"))
        painter.drawRoundedRect(QRectF(body_left, body_top, body_right - body_left, body_bottom - body_top), 6, 6)
        painter.setBrush(theme.qcolor("ACCENT"))
        painter.drawRect(QRectF(body_left + 6, body_top + 6, body_right - body_left - 12, 2))
        painter.end()

        self.image_cache[cache_key] = pixmap
        return pixmap

    def _set_selected_path(self, path: Path | None) -> None:
        self.selected_path = path
        self.selected_entry.setText(str(path) if path else "")
        self.confirm_button.setEnabled(path is not None)
        for row_path, (row, button) in self.file_rows.items():
            selected = row_path == path
            restyle(row, "selected", selected)
            button.setText("Selected" if selected else "Select")
            button.setFont(theme.ui_font(13, "semibold" if selected else "normal"))
            restyle(button, "role", "primary" if selected else "secondary")
        self._update_preview()

    def _open_directory(self, path: Path) -> None:
        target = Path(path)
        if not target.exists() or not target.is_dir():
            return
        self.current_dir = target
        self.selected_path = None
        self._refresh_listing()

    def _select_file(self, path: Path) -> None:
        if self._is_allowed_file(path):
            self._set_selected_path(path)

    def _submit_selected(self, path: Path) -> None:
        self._set_selected_path(path)
        self._submit()

    def _refresh_listing(self) -> None:
        """List the current folder again, from the top."""
        clear_layout(self.list_layout)
        self.file_rows.clear()
        self._sync_location_menu()
        has_parent = self.current_dir.parent != self.current_dir

        try:
            entries = [entry for entry in self.current_dir.iterdir() if not self._is_hidden_path(entry)]
        except OSError:
            entries = []
        folders = sorted([entry for entry in entries if entry.is_dir()], key=lambda item: item.name.lower())
        files = sorted([entry for entry in entries if self._is_allowed_file(entry)], key=lambda item: item.name.lower())

        if self.selected_path is not None and self.selected_path.parent != self.current_dir:
            self.selected_path = None

        if not folders and not files and not has_parent:
            empty = build_label("No folders or matching image files were found here.", 12, tone="faint", align=Qt.AlignmentFlag.AlignCenter)
            self.list_layout.addWidget(empty)
        if has_parent:
            parent_dir = self.current_dir.parent
            self._add_row(parent_dir, "(...)", f"Go to parent folder | {parent_dir}", "Up", is_directory=True)
        for folder in folders:
            self._add_row(folder, folder.name, "Folder", "Open", is_directory=True)
        for file_path in files:
            try:
                file_size = self._format_file_size(file_path.stat().st_size)
            except OSError:
                file_size = "Unknown size"
            self._add_row(file_path, file_path.name, f"{file_path.suffix.upper().lstrip('.')} image | {file_size}", "Select", is_directory=False)
        self.list_layout.addStretch(1)

        self._set_selected_path(self.selected_path)
        self.list_area.verticalScrollBar().setValue(0)

    def _add_row(self, path: Path, name: str, meta: str, action_label: str, is_directory: bool) -> None:
        row = ClickableFrame()
        row.setObjectName("fileRow")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(12)

        thumbnail = build_label("", 11, "semibold", "muted", align=Qt.AlignmentFlag.AlignCenter)
        thumbnail.setObjectName("thumbnail")
        thumbnail.setFixedSize(44, 44)
        pixmap = self._get_folder_icon(self.THUMBNAIL) if is_directory else self._load_pixmap(path, self.THUMBNAIL)
        if pixmap is not None:
            thumbnail.setPixmap(pixmap)
        else:
            thumbnail.setText("IMG")
        layout.addWidget(thumbnail)

        texts = QVBoxLayout()
        texts.setSpacing(0)
        texts.addWidget(build_elided_label(name, 14, "semibold"))
        texts.addWidget(build_elided_label(meta, 11, tone="faint", mode=Qt.TextElideMode.ElideMiddle))  # a path keeps its end
        layout.addLayout(texts, 1)

        if is_directory:
            button = build_button(action_label, "secondary", lambda: self._open_directory(path), width=84, height=30)
            row.double_clicked.connect(lambda: self._open_directory(path))
        else:
            button = build_button(action_label, "secondary", lambda: self._select_file(path), width=84, height=30)
            row.clicked.connect(lambda: self._select_file(path))
            row.double_clicked.connect(lambda: self._submit_selected(path))
            self.file_rows[path] = (row, button)
        layout.addWidget(button)
        self.list_layout.addWidget(row)

    def _show_preview(self, pixmap: QPixmap | None, text: str, tone: str) -> None:
        if pixmap is not None:
            self.preview_image_label.setPixmap(pixmap)
        else:
            self.preview_image_label.setPixmap(QPixmap())
            self.preview_image_label.setText(text)
            set_tone(self.preview_image_label, tone)

    def _update_preview(self) -> None:
        if self.selected_path is None:
            self._show_preview(None, "Select a logo file to preview.", "faint")
            self.preview_name_label.setText("No file selected")
            set_tone(self.preview_name_label, "muted")
            self.preview_meta_label.setText("PNG and JPG thumbnails appear in the list.")
            set_tone(self.preview_meta_label, "faint")
            return

        path = self.selected_path
        self.preview_name_label.setText(path.name)
        set_tone(self.preview_name_label, "text")
        try:
            file_stat = path.stat()
            width, height = self._image_dimensions(path)
        except (OSError, ValueError) as exc:
            self._show_preview(None, "Preview unavailable", "danger")
            self.preview_meta_label.setText(f"Unable to load image: {exc}")
            set_tone(self.preview_meta_label, "danger")
            return

        self._show_preview(self._load_pixmap(path, self.PREVIEW), "Preview unavailable", "danger")
        self.preview_meta_label.setText(
            f"{width} x {height}px\n"
            f"{self._format_file_size(file_stat.st_size)}\n"
            f"Modified {self._format_timestamp(file_stat.st_mtime)}"
        )
        set_tone(self.preview_meta_label, "muted")

    def _submit(self) -> None:
        if self.selected_path is None:
            return
        self.answer = str(self.selected_path)
        self.accept()

    def ask(self) -> str | None:
        self.exec()
        self.deleteLater()
        return self.answer


class LogViewerModal(QDialog):
    """A finished phase: its status, times, command line and log."""

    def __init__(self, master: QWidget, meta: dict[str, Any]) -> None:
        super().__init__(master)
        self.meta = meta
        self.log_path = Path(str(meta.get("log_file_path", "")))
        native_path = str(meta.get("native_engine_log_file_path", "") or "")
        self.native_log_path = Path(native_path) if native_path else None

        self.setWindowTitle(f"Log Viewer - {meta['test_name']}")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(1000, 760)
        self.setMinimumSize(820, 600)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(12)
        header.addWidget(build_label(theme.terminal_title(meta["test_name"]), 20, "semibold", theme.heading_tone()))
        header.addWidget(build_pill(str(meta.get("status", "-")), 11))
        header.addStretch(1)
        outer.addLayout(header)

        details = Panel()
        grid = QGridLayout(details.body)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(10)
        for column in range(3):
            grid.setColumnStretch(column, 1)
        fields = [
            ("Engine", self._format_engine_name(meta.get("engine_name", "-"))),
            ("Runtime", format_duration(float(meta.get("duration_seconds", 0.0) or 0.0))),
            ("Exit code", describe_exit_code(meta["exit_code"]) if isinstance(meta.get("exit_code"), int) else "-"),
            ("Started", self._format_time(meta.get("started_at", "-"))),
            ("Finished", self._format_time(meta.get("finished_at", "-"))),
        ]
        fields.extend((str(role), str(name)) for role, name in (meta.get("tested_hardware") or {}).items())
        for index, (label, value) in enumerate(fields):
            cell = QVBoxLayout()
            cell.setSpacing(0)
            cell.addWidget(build_label(label.upper(), 10, "semibold", "faint"))
            cell.addWidget(build_label(value, 13, wrap=True))
            row, column = divmod(index, 3)
            grid.addLayout(cell, row, column, Qt.AlignmentFlag.AlignTop)
        # The PSU phase names both a CPU and a GPU, which takes the fields onto a third row.
        next_row = math.ceil(len(fields) / 3)
        if label_issues := [str(issue) for issue in meta.get("phase_issues") or []]:
            issues_text = "\n".join(f"• {issue}" for issue in label_issues[:4])
            if len(label_issues) > 4:
                issues_text += f"\n• ... and {len(label_issues) - 4} more (see the end of the log)"
            grid.addWidget(build_label(issues_text, 12, tone="danger", wrap=True), next_row, 0, 1, 3)
            next_row += 1
        if label_warnings := [str(warning) for warning in meta.get("phase_warnings") or []]:
            warnings_text = "\n".join(f"• {warning}" for warning in label_warnings[:4])
            if len(label_warnings) > 4:
                warnings_text += f"\n• ... and {len(label_warnings) - 4} more (see the end of the log)"
            notice = build_label(f"Worth checking (did not fail the test):\n{warnings_text}", 12, tone="warning", wrap=True)
            grid.addWidget(notice, next_row, 0, 1, 3)
            next_row += 1
        command = QVBoxLayout()
        command.setSpacing(0)
        command.addWidget(build_label("COMMAND", 10, "semibold", "faint"))
        command.addWidget(build_label(self._format_command(meta.get("command_line", "-")), 11, tone="muted", mono=True, wrap=True))
        grid.addLayout(command, next_row, 0, 1, 3)
        outer.addWidget(details)

        self.textbox = _read_only_text("logText")
        self.textbox.setFont(theme.mono_font(12))
        self.textbox.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        outer.addWidget(self.textbox, 1)
        self._formats: dict[str | None, QTextCharFormat] = {None: QTextCharFormat()}
        for name, tone in (("error", "danger"), ("warning", "warning"), ("note", "faint")):
            self._formats[name] = QTextCharFormat()
            self._formats[name].setForeground(theme.tone_color(tone))
        self._load_log()

        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addWidget(build_button("Copy log", command=self._copy_log, width=110))
        actions.addWidget(build_button("Open log folder", command=self._open_folder, width=140))
        if self.native_log_path is not None:
            actions.addWidget(build_button("Open engine log", command=self._open_native_log, width=140))
        actions.addStretch(1)
        actions.addWidget(build_button("Close", "primary", self.reject, width=110))
        outer.addLayout(actions)

    @staticmethod
    def _format_engine_name(engine_name: Any) -> str:
        value = str(engine_name or "-").strip()
        if not value or value == "-":
            return "-"
        return Path(value).name or value

    @staticmethod
    def _format_time(value: Any) -> str:
        text = str(value or "").strip()
        if not text:
            return "-"
        try:
            return datetime.fromisoformat(text).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            return text

    @staticmethod
    def _format_command(command_line: Any) -> str:
        text = str(command_line or "").strip()
        if not text:
            return "-"
        # Hide y-cruncher's log path (the whole argument is quoted when it has spaces).
        text = re.sub(r'(?i)\s*(?:"logfile:[^"]*"|logfile:(?:"[^"]*"|\S+))', "", text)
        text = re.sub(r"[ \t]{2,}", " ", text)
        text = re.sub(r"\s+\|\s+", " | ", text)
        return text.strip() or "-"

    def _insert(self, text: str, kind: str | None) -> None:
        # A cursor of its own, so the view stays at the top of the log.
        cursor = QTextCursor(self.textbox.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text, self._formats[kind])

    def _load_log(self) -> None:
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as handle:
                content_lines = handle.readlines()
        except OSError as exc:
            content_lines = [f"Failed to load log file: {exc}"]

        truncated_count = max(0, len(content_lines) - LOG_VIEWER_MAX_LINES)
        if truncated_count:
            content_lines = content_lines[-LOG_VIEWER_MAX_LINES:]

        if not any(line.strip() for line in content_lines):
            self._insert("This stress engine may not produce console output when it completes successfully without errors.", "note")
            return

        test_key = str(self.meta.get("test_key") or self.log_path.stem.replace("_stdout", "").replace("_ycruncher", ""))

        if truncated_count:
            self._insert(f"[{truncated_count} earlier lines omitted - use Open Log Folder for the full file]\n", "note")

        # Group consecutive lines of the same kind so the text box gets few large inserts.
        chunk: list[str] = []
        chunk_kind: str | None = None
        for line in content_lines:
            text = line[len(STDERR_PREFIX):] if line.startswith(STDERR_PREFIX) else line
            if text.startswith(WARNING_NOTE_PREFIX):
                line_kind = "warning"
            else:
                line_kind = "error" if is_error_line(text, test_key) else None
            if chunk and line_kind != chunk_kind:
                self._insert("".join(chunk), chunk_kind)
                chunk = []
            chunk_kind = line_kind
            chunk.append(line)
        if chunk:
            self._insert("".join(chunk), chunk_kind)

    def _copy_log(self) -> None:
        QGuiApplication.clipboard().setText(self.textbox.toPlainText())

    def _open_folder(self) -> None:
        if self.log_path.parent.exists():
            self._start_file(self.log_path.parent)

    def _open_native_log(self) -> None:
        if self.native_log_path is not None and self.native_log_path.exists():
            self._start_file(self.native_log_path)

    def _start_file(self, path: Path) -> None:
        error = open_with_desktop(path)
        if error:
            AppMessageDialog(self, "Unable to open", f"Could not open {path}:\n{error}", dialog_type="error").ask()


class TelemetrySettingsWindow(QDialog):
    """Assign Sensors: which sensor feeds each reading. With a `review_notice` it is the review of
    an automatic assignment, approved with one click."""

    def __init__(self, master: "StressTesterApp", review_notice: str | None = None) -> None:
        super().__init__(master)
        self.app = master
        self.app.telemetry_window = self
        self.setWindowTitle("Assign Sensors")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(880, 720)
        self.setMinimumSize(760, 560)

        self.mapping_vars: dict[str, Var[str]] = {}
        self.mapping_menus: dict[str, OptionMenu] = {}
        self.reading_labels: dict[str, QLabel] = {}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(0)
        self.heading_label = build_label(theme.terminal_title("Assign Sensors"), 20, "semibold", theme.heading_tone())
        outer.addWidget(self.heading_label)
        outer.addSpacing(2)
        self.description_label = build_label(SENSOR_WINDOW_DESCRIPTION, 12, tone="muted", wrap=True)
        outer.addWidget(self.description_label)
        outer.addSpacing(10)
        self.status_label = build_label("", 12, tone="warning", wrap=True)
        outer.addWidget(self.status_label)
        outer.addSpacing(12)

        mapping_frame = QFrame()
        mapping_frame.setObjectName("listing")
        mapping_frame_layout = QVBoxLayout(mapping_frame)
        mapping_frame_layout.setContentsMargins(4, 6, 4, 6)
        rows = QWidget()
        rows_layout = QVBoxLayout(rows)
        rows_layout.setContentsMargins(8, 0, 8, 0)
        rows_layout.setSpacing(0)
        for row_index, category in enumerate(TELEMETRY_CATEGORIES):
            if row_index:
                rows_layout.addWidget(build_divider())
            row = QHBoxLayout()
            row.setContentsMargins(0, 8, 0, 8)
            row.setSpacing(0)
            row.addWidget(build_label(category.label, 14), 1)
            reading_label = build_label("", 12, tone="faint", mono=True, align=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            reading_label.setMinimumWidth(80)
            row.addSpacing(12)
            row.addWidget(reading_label)
            self.reading_labels[category.key] = reading_label
            variable: Var[str] = Var(UNASSIGNED_SENSOR_OPTION)
            menu = OptionMenu(
                variable,
                [UNASSIGNED_SENSOR_OPTION],
                width=420,
                command=lambda _selected, category_key=category.key: self._on_mapping_changed(category_key),
            )
            row.addSpacing(16)
            row.addWidget(menu)
            self.mapping_vars[category.key] = variable
            self.mapping_menus[category.key] = menu
            rows_layout.addLayout(row)
        rows_layout.addStretch(1)
        mapping_frame_layout.addWidget(build_scroll_area(rows))
        outer.addWidget(mapping_frame, 1)
        outer.addSpacing(14)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        footer.addWidget(build_button("Refresh sensors", command=self._refresh_sensors, width=140))
        footer.addWidget(build_button("Auto-assign", command=self._auto_assign, width=120))
        if self.app.pawnio_installer_path is not None:
            footer.addWidget(build_button("Install PawnIO driver", "danger", self._install_pawnio_driver, width=170))
        footer.addStretch(1)
        self.done_button = build_button("Done", "primary", self._approve, width=110)
        footer.addWidget(self.done_button)
        outer.addLayout(footer)

        if review_notice is None:
            self.app._refresh_telemetry_mapping_state(show_feedback=False, refresh_inventory=True)
        else:
            # The caller has just scanned and assigned; show that result as is.
            self.apply_mapping_state()
            self.set_review_notice(review_notice)

    def set_review_notice(self, notice: str) -> None:
        """Turn the window into the review of an automatic assignment, approved with one click."""
        self.setWindowTitle("Review Sensor Assignment")
        self.heading_label.setText(theme.terminal_title("Review Sensor Assignment"))
        self.description_label.setText(f"{notice} {SENSOR_REVIEW_DESCRIPTION}")
        set_tone(self.description_label, "text")
        self.done_button.setText("Approve")

    def apply_mapping_state(self) -> None:
        for category in TELEMETRY_CATEGORIES:
            options = list(self.app.telemetry_sensor_choices.get(category.key, {UNASSIGNED_SENSOR_OPTION: None}).keys())
            if not options:
                options = [UNASSIGNED_SENSOR_OPTION]
            self.mapping_menus[category.key].set_values(options)
            selected = self.app.telemetry_selected_labels.get(category.key, UNASSIGNED_SENSOR_OPTION)
            if selected not in options:
                selected = UNASSIGNED_SENSOR_OPTION
            self.mapping_vars[category.key].set(selected)
            self._show_reading(category, self.app.telemetry_sensor_choices.get(category.key, {}).get(selected))

        self.status_label.setText(self.app.telemetry_status_summary)
        set_tone(self.status_label, self.app.telemetry_status_tone)

    def _show_reading(self, category: Any, sensor_id: str | None) -> None:
        """Value the selected sensor read at the last scan, so a wrong pick stands out."""
        sensor = next((item for item in self.app.telemetry_inventory if item.get("sensor_id") == sensor_id), None) if sensor_id else None
        if sensor is None:
            text, tone = "", "faint"
        elif sensor.get("value") is None:
            text, tone = "no data", "warning"
        else:
            text, tone = f"{sensor['value']:.0f}{SENSOR_READING_UNITS.get(category.sensor_type, '')}", "accent"
        self.reading_labels[category.key].setText(text)
        set_tone(self.reading_labels[category.key], tone)

    def _refresh_sensors(self) -> None:
        self.app._refresh_telemetry_mapping_state(show_feedback=True, refresh_inventory=True)

    def _auto_assign(self) -> None:
        self.app._apply_auto_assignment(keep_working=False)

    def _install_pawnio_driver(self) -> None:
        self.app._launch_pawnio_installer()

    def _approve(self) -> None:
        self.app._confirm_sensor_assignment()
        self.accept()

    def _on_mapping_changed(self, category_key: str) -> None:
        if category_key not in self.mapping_vars:
            return
        selected_labels = {
            category.key: self.mapping_vars[category.key].get()
            for category in TELEMETRY_CATEGORIES
        }
        mappings = self.app._collect_telemetry_mappings_from_labels(selected_labels)
        self.app._save_telemetry_mappings(mappings)

    def done(self, result: int) -> None:
        # Every way of closing ends here: Done, Escape, the window's close button.
        if self.app.telemetry_window is self:
            self.app.telemetry_window = None
        super().done(result)


class ThermalSettingsWindow(QDialog):
    def __init__(self, master: "StressTesterApp") -> None:
        super().__init__(master)
        self.app = master
        self.app.thermal_window = self
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setFixedSize(440, 270)

        content = _build_sheet(self, "Thermal Settings", "accent")
        content.addSpacing(4)
        content.addWidget(build_label("A running test is stopped when a temperature goes above its limit.", 12, tone="muted", wrap=True))
        content.addSpacing(14)

        fields = QGridLayout()
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setHorizontalSpacing(8)
        fields.setVerticalSpacing(10)
        fields.setColumnStretch(0, 1)
        self.cpu_limit_entry = build_entry(None, 80)
        self.gpu_limit_entry = build_entry(None, 80)
        for row, (label, entry, setting, ceiling) in enumerate(
            (
                ("CPU limit", self.cpu_limit_entry, "cpu_temp_limit_c", CPU_TEMP_LIMIT_C),
                ("GPU limit", self.gpu_limit_entry, "gpu_temp_limit_c", GPU_TEMP_LIMIT_C),
            )
        ):
            entry.setText(str(self.app.settings.get(setting, "")))
            entry.returnPressed.connect(self._save)
            fields.addWidget(build_label(label, 13), row, 0)
            fields.addWidget(entry, row, 1)
            fields.addWidget(build_label(f"°C   (max {ceiling:g})", 12, tone="faint"), row, 2)
        content.addLayout(fields)
        content.addStretch(1)
        content.addLayout(
            _button_bar(
                build_button("Cancel", "secondary", self.reject, width=100),
                build_button("Save", "primary", self._save, width=100),
            )
        )

    def _save(self) -> None:
        try:
            cpu_limit = float(self.cpu_limit_entry.text().strip())
            gpu_limit = float(self.gpu_limit_entry.text().strip())
        except ValueError:
            self.app._show_error("Validation Error", "CPU and GPU thermal limits must be numeric values.")
            return

        if not (math.isfinite(cpu_limit) and math.isfinite(gpu_limit)) or cpu_limit <= 0 or gpu_limit <= 0:
            self.app._show_error("Validation Error", "CPU and GPU thermal limits must be greater than zero.")
            return

        if cpu_limit > CPU_TEMP_LIMIT_C or gpu_limit > GPU_TEMP_LIMIT_C:
            self.app._show_error(
                "Validation Error",
                f"Thermal limits cannot exceed the safety ceilings of {CPU_TEMP_LIMIT_C:g} C (CPU) and {GPU_TEMP_LIMIT_C:g} C (GPU).",
            )
            return

        self.app.settings["cpu_temp_limit_c"] = cpu_limit
        self.app.settings["gpu_temp_limit_c"] = gpu_limit
        self.app.orchestrator.configure_thermal_limits(self.app.settings)
        self.app.orchestrator.save_settings(self.app.settings)
        self.accept()

    def done(self, result: int) -> None:
        if self.app.thermal_window is self:
            self.app.thermal_window = None
        super().done(result)
