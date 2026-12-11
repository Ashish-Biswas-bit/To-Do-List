"""Build the Windows one-file StudyFlow desktop application with PyInstaller."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from version import APP_NAME, APP_VERSION


PROJECT_ROOT = Path(__file__).resolve().parent
HIDDEN_IMPORTS = (
    "customtkinter",
    "tkcalendar",
    "edge_tts",
    "pyttsx3",
    "pyttsx3.drivers",
    "pyttsx3.drivers.sapi5",
    "pygame",
    "pystray",
    "pystray._win32",
    "plyer",
    "plyer.platforms.win.notification",
    "speech_recognition",
    "babel.numbers",
    "apscheduler.schedulers.background",
)


def build_command() -> list[str]:
    name = f"{APP_NAME}-v{APP_VERSION}"
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        name,
        "--distpath",
        str(PROJECT_ROOT / "dist"),
        "--workpath",
        str(PROJECT_ROOT / "build"),
        "--specpath",
        str(PROJECT_ROOT / "build"),
        "--collect-all",
        "customtkinter",
        "--collect-all",
        "tkcalendar",
    ]
    for module in HIDDEN_IMPORTS:
        command.extend(("--hidden-import", module))

    assets = PROJECT_ROOT / "assets"
    if assets.is_dir():
        command.extend(("--add-data", f"{assets}{os.pathsep}assets"))

    command.append(str(PROJECT_ROOT / "main.py"))
    return command


def main() -> int:
    if sys.version_info[:3] == (3, 10, 0):
        print(
            "PyInstaller cannot analyze this project's assistant bytecode with "
            "Python 3.10.0. Install a patched Python 3.10 release or newer, "
            "then run this build script again.",
            file=sys.stderr,
        )
        return 2
    command = build_command()
    result = subprocess.run(command, cwd=PROJECT_ROOT, check=False)
    if result.returncode:
        return result.returncode

    output = PROJECT_ROOT / "dist" / f"{APP_NAME}-v{APP_VERSION}.exe"
    if not output.is_file():
        raise FileNotFoundError(f"PyInstaller did not create {output}")
    print(f"Built {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
