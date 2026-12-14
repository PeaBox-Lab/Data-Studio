"""Entry point for the packaged desktop app (PyInstaller)."""

from __future__ import annotations

import sys
from pathlib import Path

# When frozen, the package root sits next to the executable bundle.
if getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(sys._MEIPASS)))

from data_studio.ui.app import run

if __name__ == "__main__":
    raise SystemExit(run())
