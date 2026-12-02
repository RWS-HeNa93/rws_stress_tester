"""The Qt side of the interface: widgets and the values they show, the drop-down list of cores, the
dashboard under a run's events, the screens rebuilt for another skin, and the dialogs."""

import unittest
from pathlib import Path
from unittest import mock

from routines import CORE_CYCLE
from tests.ui_fixture import AppTestCase


def button(parent, text: str):
    """The push button with this text somewhere inside `parent`."""
    from PySide6.QtWidgets import QPushButton

    return next(item for item in parent.findChildren(QPushButton) if item.text() == text)


class ScreenUiTest(AppTestCase):
    def setUp(self) -> None:
        self.app._reset_test_settings()
        self.app._show_screen(self.app.setup_frame)
        self.app.close_core_checklist()

    def test_the_widgets_and_the_values_follow_each_other(self) -> None:
        card = self.app.phase_cards["cpu"]
        self.assertFalse(self.app.start_button.isEnabled())
        card.switch.click()
        self.assertTrue(self.app.test_vars["cpu"].get())
        self.assertIs(card.property("on"), True)
        card.duration_entry.setText("7")
        self.assertEqual(self.app.duration_vars["cpu"].get(), "7")
        self.assertEqual(self.app.selection_summary_label.text(), "1 of 7 selected · 7 min")
        self.assertEqual(self.app.start_summary_label.text(), "1 phase · about 7 min of testing")
        self.assertTrue(self.app.start_button.isEnabled())

        self.app.duration_vars["cpu"].set("9")
        self.assertEqual(card.duration_entry.text(), "9")
        self.app.test_vars["cpu"].set(False)
        self.assertFalse(card.switch.isChecked())
        self.assertIs(card.property("on"), False)
        self.assertEqual(self.app.selection_summary_label.text(), "No phases selected")

        # Both storage rows show the one drive setting; a name can be typed once its box is ticked.
        self.assertFalse(self.app.customer_name_entry.isEnabled())
        self.app.include_customer_name_var.set(True)
        self.assertTrue(self.app.customer_name_entry.isEnabled())
        self.app.include_customer_name_var.set(False)

    def test_routines_are_chosen_with_the_mode_switch_and_the_boxes(self) -> None:
        panel = self.app.routine_panels["cpu"]
        box = panel.rows["SVT"]["checkbox"]
        # Automatic: the boxes show the schedule's pick and cannot be changed; no core settings.
        self.assertFalse(box.isEnabled())
        self.assertTrue(panel.rows[CORE_CYCLE]["core_field"].isHidden())
        self.assertTrue(panel.rows["SVT"]["entry"].isHidden())
        self.assertFalse(panel.rows["SVT"]["share"].isHidden())

        button(panel, "Custom").click()
        self.assertEqual(self.app.routine_mode_vars["cpu"].get(), self.ui.ROUTINES_CUSTOM)
        self.assertEqual(panel.mode_switch.get(), "Custom")
        self.assertTrue(box.isEnabled())
        self.assertFalse(panel.rows[CORE_CYCLE]["core_field"].isHidden())
        self.assertFalse(panel.rows["SVT"]["entry"].isHidden())
        self.assertTrue(panel.rows["SVT"]["share"].isHidden())
        ticked = self.app.routine_enabled_vars["cpu"]["SVT"].get()
        box.click()
        self.assertEqual(self.app.routine_enabled_vars["cpu"]["SVT"].get(), not ticked)
        self.assertEqual(box.isChecked(), not ticked)
        panel.rows["SVT"]["entry"].setText("4")
        self.assertEqual(self.app.routine_minutes_vars["cpu"]["SVT"].get(), "4")

        button(panel, "Automatic").click()
        self.assertEqual(self.app.routine_mode_vars["cpu"].get(), self.ui.ROUTINES_AUTOMATIC)

    def test_the_list_of_cores_opens_under_its_button(self) -> None:
        from ui_widgets import CheckBox

        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        self.app.routine_enabled_vars["cpu"][CORE_CYCLE].set(True)
        panel = self.app.routine_panels["cpu"]
        panel.cores_button.click()
        checklist = self.app.core_checklist
        self.assertIsNotNone(checklist)
        boxes = checklist.findChildren(CheckBox)
        self.assertEqual([box.text() for box in boxes][:2], ["Core 0   (CPU 0)", "Core 1   (CPU 2)"])
        self.assertEqual(len(boxes), 6)

        boxes[1].click()
        self.assertFalse(self.app.cycle_core_vars[1].get())
        self.assertTrue(panel.cores_button.text().startswith("0, 2-5"))
        button(checklist, "None").click()
        self.assertFalse(any(variable.get() for variable in self.app.cycle_core_vars.values()))
        self.assertFalse(any(box.isChecked() for box in boxes))
        button(checklist, "All").click()
        self.assertTrue(all(box.isChecked() for box in boxes))
        self.assertIs(self.app.core_checklist, checklist)  # ticking keeps it open

        button(checklist, "Done").click()
        self.assertIsNone(self.app.core_checklist)
        # It also goes when its routine is unticked, and a click on the button opens it again.
        panel.cores_button.click()
        self.assertIsNotNone(self.app.core_checklist)
        self.app.routine_enabled_vars["cpu"][CORE_CYCLE].set(False)
        self.assertIsNone(self.app.core_checklist)

    def test_presets_fill_the_menu(self) -> None:
        self.app.presets["bench"] = self.app._collect_form_state()
        self.app.presets["alpha"] = self.app._collect_form_state()
        try:
            self.app._load_presets_into_menu()
            self.assertEqual(self.app.preset_menu.values(), ["Custom", "alpha", "bench"])
            self.app.preset_var.set("bench")
            self.assertEqual(self.app.preset_menu.currentText(), "bench")
            with mock.patch.object(self.app.orchestrator, "save_presets"):
                self.app._delete_preset()
            self.assertEqual(self.app.preset_menu.values(), ["Custom", "alpha"])
            self.assertEqual(self.app.preset_menu.currentText(), "Custom")
        finally:
            self.app.presets.clear()
            self.app._load_presets_into_menu()

    def test_the_dashboard_follows_the_run(self) -> None:
        ui, app = self.ui, self.app
        app._show_screen(app.dashboard_frame)
        app._set_dashboard_controls(session_running=True)
        self.assertTrue(app.abort_button.isEnabled())
        self.assertFalse(app.back_to_setup_button.isEnabled())
        app._handle_event({
            "type": ui.EVENT_PHASE, "phase_index": 1, "total_phases": 2, "label": "CPU Stress", "tested_hardware": [("CPU", "Test CPU")],
            "duration_minutes": 2, "remaining_seconds": 90, "total_remaining_seconds": 3700, "activity": "SFTv4",
        })
        self.assertEqual(app.phase_index_label.text(), "PHASE 1 OF 2")
        self.assertEqual(app.phase_label.text(), ui.display_case("CPU Stress"))
        self.assertEqual(app.tested_hardware_label.text(), "CPU  Test CPU")
        self.assertEqual(app.phase_status_label.text(), "Running: SFTv4")
        self.assertEqual((app.countdown_label.text(), app.full_matrix_countdown_label.text()), ("01:30", "1:01:40"))
        self.assertAlmostEqual(app.phase_progress.get(), 0.25)

        limit = app.orchestrator.cpu_temp_limit_c
        app._handle_event({"type": ui.EVENT_TELEMETRY, "sample": {"cpu_temp": limit - 10, "cpu_load": 50.0, "cpu_clock": 4000.2, "gpu_temp": None}})
        self.assertEqual(app.telemetry_labels["cpu_temp"].text(), f"{limit - 10:.1f} °C")
        self.assertEqual(app.telemetry_labels["cpu_temp"].property("tone"), "warning")
        self.assertAlmostEqual(app.telemetry_bars["cpu_load"].get(), 0.5)
        self.assertEqual(app.telemetry_labels["cpu_clock"].text(), "4000 MHz")
        self.assertIn(app.telemetry_labels["gpu_temp"].text(), ("Unassigned", "No data"))
        app._handle_event({"type": ui.EVENT_TELEMETRY, "sample": {"cpu_temp": limit - 2}})
        self.assertEqual(app.telemetry_labels["cpu_temp"].property("tone"), "danger")

        app._handle_event({"type": ui.EVENT_LOG, "message": "Iteration 1 <b>passed</b>"})
        app._handle_event({"type": ui.EVENT_ALERT, "message": "a core failed"})
        app._handle_event({"type": ui.EVENT_WARNING, "message": "corrected error"})
        lines = app.console.toPlainText().splitlines()[-3:]
        self.assertTrue(lines[0].endswith("] Iteration 1 <b>passed</b>"))  # shown as text, not as markup
        self.assertTrue(lines[1].endswith("] [ALERT] a core failed"))
        self.assertTrue(lines[2].endswith("] [WARNING] corrected error"))
        self.assertEqual(app.error_flag_label.text(), "●  Issues detected")
        self.assertEqual(app.warning_flag_label.text(), "●  Windows event log warnings worth checking")

        meta = {"test_name": "CPU Stress", "status": "PASSED", "duration_seconds": 120.0, "log_file_path": "/nowhere/cpu_stdout.log"}
        for _ in range(2):  # the same phase reported twice is listed once
            app._handle_event({"type": ui.EVENT_PHASE_LOGS, "meta": meta})
        self.assertEqual(app.logs_status_label.text(), "1 finished · all passed")
        self.assertEqual(app.dashboard_logs_layout.count(), 2)  # the phase, and the space under it

        app._handle_event({"type": ui.EVENT_ABORTED, "message": "Session aborted by the user."})
        self.assertEqual(app.phase_label.text(), ui.display_case("Session aborted"))
        self.assertEqual(app.phase_label.property("tone"), "warning")
        self.assertFalse(app.abort_button.isEnabled())
        self.assertTrue(app.back_to_setup_button.isEnabled())
        app.completed_logs_data = []
        app._refresh_completed_logs_ui()

    def test_the_console_keeps_its_last_lines(self) -> None:
        for number in range(self.ui.CONSOLE_MAX_LINES + 25):
            self.app._append_console(f"line {number}")
        self.assertEqual(self.app.console.blockCount(), self.ui.CONSOLE_MAX_LINES)
        text = self.app.console.toPlainText()
        self.assertTrue(text.endswith(f"line {self.ui.CONSOLE_MAX_LINES + 24}"))
        self.assertNotIn("] line 24\n", text)
        self.app.console.clear()

    def test_another_skin_rebuilds_both_screens_at_once(self) -> None:
        import shiboken6

        from ui_theme import THEME_LABELS

        self.app._append_console("kept through the change")
        self.app._show_screen(self.app.dashboard_frame)
        old_card, old_console = self.app.phase_cards["cpu"], self.app.console
        theme = self.ui.current_theme()
        other = "modern" if theme == "retro" else "retro"
        try:
            with mock.patch.object(self.app.orchestrator, "save_settings"):
                self.app._set_theme(other)
            self.assertEqual(self.app.settings["ui_theme"], other)
            # The old screens are gone already, and with them what listened to the form's values.
            self.assertFalse(shiboken6.isValid(old_card))
            self.assertFalse(shiboken6.isValid(old_console))
            self.assertIs(self.app.stack.currentWidget(), self.app.dashboard_frame)
            self.assertEqual(self.app.stack.count(), 2)
            self.assertIn("kept through the change", self.app.console.toPlainText())
            self.assertEqual(self.app.theme_switch.get(), THEME_LABELS[other])
            self.app.test_vars["cpu"].set(True)
            self.assertTrue(self.app.phase_cards["cpu"].switch.isChecked())
        finally:
            with mock.patch.object(self.app.orchestrator, "save_settings"):
                self.app._set_theme(theme)
            self.app.console.clear()

    def test_a_question_is_answered_with_its_buttons(self) -> None:
        from ui_dialogs import AppInputDialog, AppMessageDialog

        dialog = AppMessageDialog(self.app, "Overwrite Preset", "Overwrite it?", buttons=[("Cancel", "secondary", False), ("Overwrite", "primary", True)], default_result=False)
        self.assertEqual(dialog.message_box.toPlainText(), "Overwrite it?")
        self.assertIs(dialog.answer, False)  # closing it another way is the default answer
        button(dialog, "Overwrite").click()
        self.assertIs(dialog.answer, True)
        dialog.deleteLater()

        dialog = AppInputDialog(self.app, "Preset Name", "Enter a preset name:")
        dialog.entry.setText("  bench  ")
        button(dialog, "Save").click()
        self.assertEqual(dialog.answer, "bench")
        dialog.deleteLater()

    def test_the_logo_picker_lists_folders_and_images(self) -> None:
        from PySide6.QtGui import QColor, QImage

        from ui_dialogs import AppFilePickerDialog

        folder = Path(self.temp.name) / "logos"
        (folder / "inner").mkdir(parents=True)
        image = QImage(120, 60, QImage.Format.Format_RGB32)
        image.fill(QColor("#3ddc84"))
        self.assertTrue(image.save(str(folder / "logo.png")))
        (folder / "broken.jpg").write_bytes(b"not an image")
        (folder / "notes.txt").write_text("not listed")
        (folder / ".hidden.png").write_bytes(b"")

        picker = AppFilePickerDialog(self.app, "Select Report Logo", "Choose.", folder, (".png", ".jpg"), [("Logotypes", folder)], confirm_label="Use Logo")
        self.assertEqual(picker.location_var.get(), "Logotypes")
        self.assertEqual(sorted(path.name for path in picker.file_rows), ["broken.jpg", "logo.png"])
        self.assertFalse(picker.confirm_button.isEnabled())

        picker._select_file(folder / "logo.png")
        row, select = picker.file_rows[folder / "logo.png"]
        self.assertIs(row.property("selected"), True)
        self.assertEqual(select.text(), "Selected")
        self.assertTrue(picker.preview_meta_label.text().startswith("120 x 60px\n"))
        self.assertFalse(picker.preview_image_label.pixmap().isNull())
        self.assertTrue(picker.confirm_button.isEnabled())

        picker._select_file(folder / "broken.jpg")
        self.assertIs(row.property("selected"), False)
        self.assertTrue(picker.preview_meta_label.text().startswith("Unable to load image:"))

        picker._open_directory(folder / "inner")
        self.assertEqual(picker.file_rows, {})
        self.assertFalse(picker.confirm_button.isEnabled())
        picker._open_directory(folder)
        picker._submit_selected(folder / "logo.png")
        self.assertEqual(picker.answer, str(folder / "logo.png"))
        picker.deleteLater()

    def test_the_log_viewer_shows_the_log(self) -> None:
        from ui_dialogs import LOG_VIEWER_MAX_LINES, LogViewerModal

        log = Path(self.temp.name) / "cpu_stdout.log"
        log.write_text("first line\nsecond <i>line</i>\n")
        meta = {"test_name": "CPU Stress", "test_key": "cpu", "status": "PASSED", "log_file_path": str(log), "exit_code": 0}
        viewer = LogViewerModal(self.app, meta)
        self.assertEqual(viewer.windowTitle(), "Log Viewer - CPU Stress")
        self.assertEqual(viewer.textbox.toPlainText(), "first line\nsecond <i>line</i>\n")
        viewer.close()

        log.write_text("".join(f"line {number}\n" for number in range(LOG_VIEWER_MAX_LINES + 3)))
        viewer = LogViewerModal(self.app, meta)
        lines = viewer.textbox.toPlainText().splitlines()
        self.assertEqual(lines[0], "[3 earlier lines omitted - use Open Log Folder for the full file]")
        self.assertEqual((lines[1], lines[-1]), ("line 3", f"line {LOG_VIEWER_MAX_LINES + 2}"))
        viewer.close()

        log.write_text("\n")
        viewer = LogViewerModal(self.app, meta)
        self.assertIn("may not produce console output", viewer.textbox.toPlainText())
        viewer.close()

    def test_sensor_and_thermal_windows_open_once_and_let_go(self) -> None:
        with mock.patch.object(self.app.orchestrator, "save_settings"):
            self.app._open_telemetry_settings()
            window = self.app.telemetry_window
            self.assertEqual(window.windowTitle(), "Assign Sensors")
            self.assertEqual(set(window.mapping_menus), {category.key for category in self.ui.TELEMETRY_CATEGORIES})
            self.assertEqual(window.status_label.text(), self.app.telemetry_status_summary)
            self.app._open_telemetry_settings(review_notice="Sensors were assigned automatically.")
            self.assertIs(self.app.telemetry_window, window)
            self.assertEqual(window.windowTitle(), "Review Sensor Assignment")
            self.assertEqual(window.done_button.text(), "Approve")
            window.reject()
            self.assertIsNone(self.app.telemetry_window)

            self.app._open_thermal_settings()
            window = self.app.thermal_window
            window.cpu_limit_entry.setText("1000")
            with mock.patch.object(self.app, "_show_error") as show_error:
                button(window, "Save").click()
            self.assertIn("cannot exceed the safety ceilings", show_error.call_args.args[1])
            self.assertIs(self.app.thermal_window, window)
            window.cpu_limit_entry.setText("90")
            limits = (self.app.settings["cpu_temp_limit_c"], self.app.settings["gpu_temp_limit_c"])
            try:
                button(window, "Save").click()
                self.assertEqual(self.app.settings["cpu_temp_limit_c"], 90.0)
                self.assertEqual(self.app.orchestrator.cpu_temp_limit_c, 90.0)
                self.assertIsNone(self.app.thermal_window)
            finally:
                self.app.settings["cpu_temp_limit_c"], self.app.settings["gpu_temp_limit_c"] = limits
                self.app.orchestrator.configure_thermal_limits(self.app.settings)


if __name__ == "__main__":
    unittest.main()
