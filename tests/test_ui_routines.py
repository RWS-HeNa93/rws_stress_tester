"""The Advanced sections of the CPU and RAM phases on the setup screen: what Automatic shows, what
Custom collects for the run, and how presets keep it."""

import unittest
from unittest import mock

from routines import CORE_CYCLE, SINGLE_CORE, RoutineSelection
from tests.ui_fixture import AppTestCase


class RoutineUiTest(AppTestCase):
    def setUp(self) -> None:
        self.app._reset_test_settings()
        self.cpu = self.app.routine_panels["cpu"]
        self.assertIsNone(self.app.core_checklist)  # the drop-down list of cores closes with whatever opened it

    def shares(self, phase: str) -> dict[str, str]:
        return {key: widgets["share"].text() for key, widgets in self.app.routine_panels[phase].rows.items()}

    def picked(self, phase: str) -> list[str]:
        return [key for key, widgets in self.app.routine_panels[phase].rows.items() if widgets["checkbox"].isChecked()]

    def test_automatic_shows_what_fits_the_phase(self) -> None:
        self.app.duration_vars["cpu"].set("2")
        self.assertEqual(self.picked("cpu"), ["SFTv4", "BKT"])
        self.assertEqual(self.shares("cpu")[CORE_CYCLE], "does not fit")
        self.assertIn("Core cycling joins when the phase has room for its 1 min", self.cpu.hint_label.text())
        # The six cores of this processor need a minute between them: from three minutes on they are cycled.
        self.app.duration_vars["cpu"].set("3")
        self.assertEqual(self.picked("cpu"), ["SFTv4", "BKT", CORE_CYCLE])
        shares = self.shares("cpu")
        self.assertEqual((shares["SFTv4"], shares[CORE_CYCLE], shares["VT3"], shares[SINGLE_CORE]), ("1m 00s", "1m 00s", "does not fit", "Custom only"))
        hint = self.cpu.hint_label.text()
        self.assertIn("3 of 7 routines fit the phase's 3 min", hint)
        self.assertIn("Core cycling runs first", hint)
        self.assertIn("Single core runs only when chosen under Custom", hint)
        self.app.duration_vars["cpu"].set("12")
        self.assertEqual(len(self.picked("cpu")), 7)
        self.assertEqual((self.shares("cpu")["NTT63"], self.shares("cpu")[CORE_CYCLE]), ("1m 42s", "1m 43s"))
        self.app.duration_vars["ram"].set("5")
        self.assertEqual(self.picked("ram"), ["VT3", "FFTv4"])
        self.assertNotIn("Core cycling", self.app.routine_panels["ram"].hint_label.text())
        # Automatic leaves the operator's own choice alone, and sends nothing special to the run.
        self.assertFalse(any(var.get() for var in self.app.routine_enabled_vars["cpu"].values()))
        self.assertTrue(self.app.phase_cards["cpu"].duration_entry.isEnabled())

    def test_custom_starts_from_the_automatic_pick_and_sets_the_phase_time(self) -> None:
        self.app.duration_vars["cpu"].set("10")
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        enabled = {key: var.get() for key, var in self.app.routine_enabled_vars["cpu"].items()}
        self.assertEqual([key for key, on in enabled.items() if on], ["SFTv4", "BKT", CORE_CYCLE, "VT3", "SNT", "SVT", "NTT63"])
        self.assertEqual(self.app.duration_vars["cpu"].get(), "10")

        self.app.routine_enabled_vars["cpu"]["SVT"].set(False)
        self.app.routine_enabled_vars["cpu"][SINGLE_CORE].set(True)
        self.app.routine_minutes_vars["cpu"][CORE_CYCLE].set("12")
        self.assertEqual(self.app.duration_vars["cpu"].get(), "25")
        # The phase's own minutes are a readout now, and the row says why.
        card = self.app.phase_cards["cpu"]
        self.assertFalse(card.duration_entry.isEnabled())
        self.assertEqual(card.description_label.text(), "y-cruncher · custom: 7 routines chosen under Advanced")
        self.assertIn("25 min", self.cpu.hint_label.text())
        self.assertFalse(self.cpu.rows["SVT"]["entry"].isEnabled())
        self.assertTrue(self.cpu.rows[CORE_CYCLE]["entry"].isEnabled())

        # Back to Automatic: the minutes are the operator's again, and the choice is remembered.
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_AUTOMATIC)
        self.assertTrue(card.duration_entry.isEnabled())
        self.assertEqual(card.description_label.text(), card.description)
        self.app.duration_vars["cpu"].set("4")
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        self.assertEqual(self.app.duration_vars["cpu"].get(), "25")

    def test_the_run_gets_the_ticked_routines_in_order(self) -> None:
        self.app.test_vars["cpu"].set(True)
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        for key, var in self.app.routine_enabled_vars["cpu"].items():
            var.set(key in ("BKT", SINGLE_CORE, CORE_CYCLE))
        self.app.routine_minutes_vars["cpu"]["BKT"].set("3")
        self.app.routine_minutes_vars["cpu"][SINGLE_CORE].set("4")
        self.app.routine_minutes_vars["cpu"][CORE_CYCLE].set("6")
        self.app.single_core_var.set("Core 4")
        expected = [RoutineSelection("BKT", 3), RoutineSelection(CORE_CYCLE, 6), RoutineSelection(SINGLE_CORE, 4, core=4)]
        self.assertEqual(self.app._collect_routines("cpu"), expected)
        selections, _fill, _margin, _vram, routines = self.app._validate_start_inputs(self.app._collect_form_state())
        self.assertEqual(selections["cpu"], 13)
        self.assertEqual(routines, {"cpu": expected})

        self.app.single_core_var.set(self.ui.AUTO_CORE_OPTION)
        self.assertIsNone(self.app._collect_routines("cpu")[2].core)

    def test_automatic_phase_sends_no_routines(self) -> None:
        self.app.test_vars["cpu"].set(True)
        self.app.duration_vars["cpu"].set("7")
        selections, _fill, _margin, _vram, routines = self.app._validate_start_inputs(self.app._collect_form_state())
        self.assertEqual((selections["cpu"], routines), (7, {}))

    def test_a_selection_that_cannot_run_is_explained_at_start(self) -> None:
        self.app.test_vars["cpu"].set(True)
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        for var in self.app.routine_enabled_vars["cpu"].values():
            var.set(False)
        self.assertIn("tick at least one routine", self.app._collect_routines("cpu"))
        self.app.routine_enabled_vars["cpu"]["BKT"].set(True)
        self.app.routine_minutes_vars["cpu"]["BKT"].set("abc")
        self.assertEqual(self.app._collect_routines("cpu"), "BKT needs a whole number of minutes greater than zero")
        with mock.patch.object(self.app, "_show_error") as show_error:
            self.assertIsNone(self.app._validate_start_inputs(self.app._collect_form_state()))
        show_error.assert_called_once_with("Validation Error", "CPU Stress: BKT needs a whole number of minutes greater than zero.")

    def test_presets_keep_the_routines(self) -> None:
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        for key, var in self.app.routine_enabled_vars["cpu"].items():
            var.set(key in ("SFTv4", CORE_CYCLE))
        self.app.routine_minutes_vars["cpu"]["SFTv4"].set("8")
        self.app.routine_minutes_vars["cpu"][CORE_CYCLE].set("15")
        self.app.single_core_var.set("Core 2")
        self.app.duration_vars["ram"].set("9")
        self.app.presets["mine"] = self.app._collect_form_state()

        self.app._reset_test_settings()
        self.assertEqual(self.app.routine_mode_vars["cpu"].get(), self.ui.ROUTINES_AUTOMATIC)
        self.assertEqual(self.app.duration_vars["cpu"].get(), "5")
        self.assertEqual(self.app.single_core_var.get(), self.ui.AUTO_CORE_OPTION)

        self.app._apply_preset("mine")
        self.assertEqual(self.app.routine_mode_vars["cpu"].get(), self.ui.ROUTINES_CUSTOM)
        self.assertEqual(self.app._collect_routines("cpu"), [RoutineSelection("SFTv4", 8), RoutineSelection(CORE_CYCLE, 15)])
        self.assertEqual(self.app.duration_vars["cpu"].get(), "23")
        self.assertEqual(self.app.single_core_var.get(), "Core 2")
        self.assertEqual((self.app.routine_mode_vars["ram"].get(), self.app.duration_vars["ram"].get()), (self.ui.ROUTINES_AUTOMATIC, "9"))

    def test_presets_from_before_routines_run_them_automatically(self) -> None:
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        self.app.presets["old"] = {"enabled": {"cpu": True}, "durations": {"cpu": 30}}
        self.app._apply_preset("old")
        self.assertEqual(self.app.routine_mode_vars["cpu"].get(), self.ui.ROUTINES_AUTOMATIC)
        self.assertEqual(self.app.duration_vars["cpu"].get(), "30")
        self.assertEqual(len(self.picked("cpu")), 7)

    def test_every_routine_explains_itself(self) -> None:
        with mock.patch.object(self.app, "_show_dialog") as show_dialog:
            for phase, panel in self.app.routine_panels.items():
                for widgets in panel.rows.values():
                    panel._show_info(widgets["routine"])
        self.assertEqual(show_dialog.call_count, 11)
        messages = {call.args[0]: call.args[1] for call in show_dialog.call_args_list}
        self.assertIn("Tests the most:", messages["SFTv4 routine"])
        self.assertIn("On this processor Auto is core 5 (CPU 10).", messages["Single core routine"])
        self.assertIn("This processor has 6 cores, so the routine needs at least 1 min", messages["Core cycling routine"])
        self.assertNotIn("As set now", messages["Core cycling routine"])  # nothing is set under Automatic

    def test_core_cycling_takes_a_time_per_core(self) -> None:
        self.app.test_vars["cpu"].set(True)
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        for key, var in self.app.routine_enabled_vars["cpu"].items():
            var.set(key == CORE_CYCLE)
        self.app.routine_minutes_vars["cpu"][CORE_CYCLE].set("2")
        summary = self.cpu.rows[CORE_CYCLE]["summary"]

        # Auto: the two minutes are divided by the six cores.
        self.assertEqual(self.app._collect_routines("cpu"), [RoutineSelection(CORE_CYCLE, 2)])
        self.assertTrue(summary.text().endswith("\n6 cores, 20s each"))

        # 10 seconds per core for two minutes: twice round the cores.
        self.app.core_turn_var.set("10")
        self.assertEqual(self.app._collect_routines("cpu"), [RoutineSelection(CORE_CYCLE, 2, turn_seconds=10)])
        self.assertTrue(summary.text().endswith("\n6 cores, 10s each, 2 rounds"))
        selections, _fill, _margin, _vram, routines = self.app._validate_start_inputs(self.app._collect_form_state())
        self.assertEqual((selections["cpu"], routines["cpu"][0].turn_seconds), (2, 10))
        with mock.patch.object(self.app, "_show_dialog") as show_dialog:
            self.cpu._show_info(self.cpu.rows[CORE_CYCLE]["routine"])
        self.assertIn("As set now: 6 cores, 10s each, 2 rounds.", show_dialog.call_args.args[1])

        self.app.routine_minutes_vars["cpu"][CORE_CYCLE].set("5")
        self.app.core_turn_var.set("20 s")
        self.assertEqual(self.app._collect_routines("cpu")[0].turn_seconds, 20)
        self.assertTrue(summary.text().endswith("\n6 cores, 20s each, 15 turns (2.5 rounds)"))

        # What cannot run is said in the row and again at Start.
        self.app.core_turn_var.set("60")
        self.assertTrue(summary.text().endswith("\nneeds at least 6 min for 6 cores at 60 s each"))
        self.assertEqual(self.app._collect_routines("cpu"), "Core cycling needs at least 6 min on this processor (6 cores, 60 seconds each)")
        for text, problem in (("5", "Per core must be at least 10 seconds"), ("fast", "Per core must be Auto or a whole number of seconds")):
            self.app.core_turn_var.set(text)
            self.assertEqual(self.app._collect_routines("cpu"), f"Core cycling: {problem}")
            self.assertTrue(summary.text().endswith(f"\n{problem}"))
        for text in ("", "auto", "Auto"):
            self.app.core_turn_var.set(text)
            self.assertIsNone(self.app._collect_routines("cpu")[0].turn_seconds)

        # Automatic has no such setting: the field is hidden and the summary is the plain one.
        self.app.core_turn_var.set("10")
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_AUTOMATIC)
        self.assertEqual(summary.text(), self.cpu.rows[CORE_CYCLE]["routine"].summary)

    def test_core_cycling_takes_the_ticked_cores(self) -> None:
        self.app.test_vars["cpu"].set(True)
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        for key, var in self.app.routine_enabled_vars["cpu"].items():
            var.set(key == CORE_CYCLE)
        self.app.routine_minutes_vars["cpu"][CORE_CYCLE].set("2")
        summary = self.cpu.rows[CORE_CYCLE]["summary"]
        button = self.cpu.cores_button

        # Every core ticked: nothing special is sent, and the button says All.
        self.assertIsNone(self.app._collect_routines("cpu")[0].cores)
        self.assertTrue(button.text().startswith("All"))

        for index in (1, 4):
            self.app.cycle_core_vars[index].set(False)
        self.assertEqual(self.app._collect_routines("cpu"), [RoutineSelection(CORE_CYCLE, 2, cores=(0, 2, 3, 5))])
        self.assertTrue(button.text().startswith("0, 2, 3, 5"))
        self.assertTrue(summary.text().endswith("\n4 cores of 6, 30s each"))
        self.app.core_turn_var.set("10")
        self.assertTrue(summary.text().endswith("\n4 cores of 6, 10s each, 3 rounds"))
        selections, _fill, _margin, _vram, routines = self.app._validate_start_inputs(self.app._collect_form_state())
        self.assertEqual(routines["cpu"], [RoutineSelection(CORE_CYCLE, 2, turn_seconds=10, cores=(0, 2, 3, 5))])

        # Fewer cores need less time: one core at 60 s fits one minute, six would need six.
        self.app.routine_minutes_vars["cpu"][CORE_CYCLE].set("1")
        self.app.core_turn_var.set("60")
        self.assertIn("needs at least 4 min for 4 cores at 60 s each", summary.text())
        for index in (0, 2, 3):
            self.app.cycle_core_vars[index].set(False)
        self.assertEqual(self.app._collect_routines("cpu"), [RoutineSelection(CORE_CYCLE, 1, turn_seconds=60, cores=(5,))])
        self.assertTrue(summary.text().endswith("\n1 core of 6, 1m 00s each"))
        self.assertTrue(button.text().startswith("5"))

        # No core ticked cannot run: the row and Start say so.
        self.app.cycle_core_vars[5].set(False)
        self.assertTrue(button.text().startswith("None"))
        self.assertTrue(summary.text().endswith("\ntick at least one core under Cores"))
        self.assertEqual(self.app._collect_routines("cpu"), "Core cycling: tick at least one core under Cores")

        # Single core keeps its own choice of core; the two do not mix.
        self.app.routine_enabled_vars["cpu"][SINGLE_CORE].set(True)
        self.app.cycle_core_vars[3].set(True)
        cycle, single = self.app._collect_routines("cpu")
        self.assertEqual((cycle.cores, single.cores, single.core), ((3,), None, None))

    def test_presets_keep_the_ticked_cores(self) -> None:
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        self.app.routine_enabled_vars["cpu"][CORE_CYCLE].set(True)
        for index in (0, 1, 2):
            self.app.cycle_core_vars[index].set(False)
        self.app.presets["upper"] = self.app._collect_form_state()
        self.assertEqual(self.app.presets["upper"]["routines"]["cycle_cores"], [3, 4, 5])
        self.app._reset_test_settings()
        self.assertTrue(all(variable.get() for variable in self.app.cycle_core_vars.values()))
        self.assertEqual(self.app._collect_form_state()["routines"]["cycle_cores"], "all")
        self.app._apply_preset("upper")
        self.assertEqual([index for index, variable in self.app.cycle_core_vars.items() if variable.get()], [3, 4, 5])
        # A preset from a processor with more cores: the cores this one has are kept...
        self.app.presets["upper"]["routines"]["cycle_cores"] = [4, 5, 12, 13]
        self.app._apply_preset("upper")
        self.assertEqual([index for index, variable in self.app.cycle_core_vars.items() if variable.get()], [4, 5])
        # ...and with none of them here, or nothing readable saved, all cores are ticked.
        for saved in ([12, 13], [], "all", None, "0-2"):
            self.app.presets["upper"]["routines"]["cycle_cores"] = saved
            self.app._apply_preset("upper")
            self.assertTrue(all(variable.get() for variable in self.app.cycle_core_vars.values()), saved)

    def test_presets_keep_the_time_per_core(self) -> None:
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        self.app.routine_enabled_vars["cpu"][CORE_CYCLE].set(True)
        self.app.core_turn_var.set("15")
        self.app.presets["quick"] = self.app._collect_form_state()
        self.app._reset_test_settings()
        self.assertEqual(self.app.core_turn_var.get(), self.ui.AUTO_CORE_OPTION)
        self.app._apply_preset("quick")
        self.assertEqual(self.app.core_turn_var.get(), "15")
        # A preset edited by hand into something that cannot be read goes back to Auto.
        self.app.presets["quick"]["routines"]["core_turn"] = "soon"
        self.app._apply_preset("quick")
        self.assertEqual(self.app.core_turn_var.get(), self.ui.AUTO_CORE_OPTION)

    def test_another_theme_keeps_the_choices(self) -> None:
        self.app.routine_mode_vars["cpu"].set(self.ui.ROUTINES_CUSTOM)
        self.app.routine_enabled_vars["cpu"][CORE_CYCLE].set(True)
        self.app.routine_minutes_vars["cpu"][CORE_CYCLE].set("9")
        self.app.phase_cards["cpu"].toggle_advanced()
        before = self.app._collect_routines("cpu")
        theme = self.ui.current_theme()
        try:
            with mock.patch.object(self.app.orchestrator, "save_settings"):
                self.app._set_theme("modern" if theme == "retro" else "retro")
            self.assertEqual(self.app._collect_routines("cpu"), before)
            card = self.app.phase_cards["cpu"]
            self.assertTrue(card.advanced_open)  # the rebuilt screen shows the section open again
            self.assertFalse(card.duration_entry.isEnabled())
            self.assertTrue(self.app.routine_panels["cpu"].rows[CORE_CYCLE]["entry"].isEnabled())
            card.toggle_advanced()
        finally:
            with mock.patch.object(self.app.orchestrator, "save_settings"):
                self.app._set_theme(theme)

    def test_the_section_opens_and_closes(self) -> None:
        card = self.app.phase_cards["cpu"]
        self.assertFalse(card.advanced_open)
        card.toggle_advanced()
        self.assertTrue(self.app.advanced_open["cpu"])
        self.assertEqual(card.advanced_button.text(), "Hide advanced")
        card.toggle_advanced()
        self.assertEqual(card.advanced_button.text(), "Advanced")
        self.assertIsNone(self.app.phase_cards["gpu"].advanced_panel)


if __name__ == "__main__":
    unittest.main()
