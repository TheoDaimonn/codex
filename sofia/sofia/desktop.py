"""Discover the native resources shipped with the desktop application."""

import sys
from pathlib import Path


def resources():
    if not getattr(sys, "frozen", False):
        return None
    directory = Path(sys.executable).resolve().parent
    if sys.platform == "darwin" and directory.name == "MacOS":
        return directory.parent / "Resources" / "native"
    return directory / "native"


def default_codex():
    folder = resources()
    if folder is None:
        return "codex"
    binary = "codex.exe" if sys.platform == "win32" else "codex"
    return str(folder / "runtime" / "bin" / binary)
