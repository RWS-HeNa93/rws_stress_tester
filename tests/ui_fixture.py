"""The app's window for the interface tests: built once per test class on a throwaway folder, with
a processor of six two-thread cores, and never shown to anyone. Without a choice of platform Qt
draws to memory (offscreen), so no display is needed; QT_QPA_PLATFORM=xcb under xvfb uses a real one."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sysinfo import CpuCore


def _report(_mode, _context, message: str) -> None:
    # The offscreen platform says this for every window that is raised or grabs the keyboard.
    if "This plugin does not support" not in message:
        print(message, file=sys.stderr)


class AppTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            import ui
            from PySide6.QtCore import qInstallMessageHandler
        except Exception as exc:  # no PySide6 on this machine
            raise unittest.SkipTest(f"ui not importable: {exc}")
        qInstallMessageHandler(_report)
        cls.ui = ui
        cls.temp = tempfile.TemporaryDirectory()
        cores = [CpuCore(index, (index * 2, index * 2 + 1), 100 + index) for index in range(6)]
        with mock.patch.object(ui, "cpu_cores", return_value=cores):
            cls.app = ui.StressTesterApp(Path(cls.temp.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.app.close()  # stops the orchestrator
        cls.app.deleteLater()
        cls.temp.cleanup()
