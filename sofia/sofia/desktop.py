"""Discover bundled resources and open the desktop interface."""

import hashlib
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener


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


def desktop_identity(root):
    return hashlib.sha256(os.fsencode(root.resolve())).hexdigest()


def open_desktop(root, port):
    url = f"http://127.0.0.1:{port}/"
    local = build_opener(ProxyHandler({}))
    expected = desktop_identity(root).encode("ascii")

    def ready():
        try:
            with local.open(url + "api/desktop", timeout=1) as response:
                return response.read(65) == expected
        except (URLError, OSError):
            return False

    if not ready():
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        log_path = root / "startup.log"
        flags = (
            {"creationflags": subprocess.CREATE_NO_WINDOW}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        with log_path.open("ab") as log:
            child = subprocess.Popen(
                [
                    sys.executable,
                    "--no-browser",
                    "--state-dir",
                    str(root),
                    "--port",
                    str(port),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
                **flags,
            )
        deadline = time.monotonic() + 90
        while not ready():
            if child.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Соня не запустилась. Журнал находится в {log_path}"
                )
            time.sleep(0.2)

    if sys.platform == "darwin":
        subprocess.run(["/usr/bin/open", url], check=True)
    elif not webbrowser.open(url):
        raise RuntimeError(f"Открой Соню в браузере по адресу {url}")


def desktop_error(message):
    if sys.platform == "darwin":
        subprocess.run(
            [
                "/usr/bin/osascript",
                "-e",
                "on run argv",
                "-e",
                'display alert "Соня" message (item 1 of argv) as critical',
                "-e",
                "end run",
                "--",
                message,
            ],
            check=False,
        )
    elif os.name == "nt":
        from ctypes import windll

        windll.user32.MessageBoxW(None, message, "Соня", 0x10)
    else:
        print(message, file=sys.stderr)
