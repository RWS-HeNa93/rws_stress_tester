import importlib.util
import sys
from pathlib import Path


def _get_root() -> Path:
    """Return the application root directory.

    When running from source, this is the folder containing main.py.
    When frozen by PyInstaller (--onefile), __file__ lives in a temporary
    extraction folder, but the Engines folder and config files sit next to
    the .exe, so we use sys.executable's parent instead.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def main() -> None:
    if importlib.util.find_spec("PySide6") is None:
        sys.exit(
            "PySide6 (Qt for Python) is not installed. Install the app's packages with:\n"
            "  .venv\\Scripts\\pip install -r requirements.txt"
        )

    from ui import run

    sys.exit(run(_get_root()))


if __name__ == "__main__":
    main()
