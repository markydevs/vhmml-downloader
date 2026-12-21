# SPDX-License-Identifier: AGPL-3.0-or-later
"""Small, standard-library-only launcher. Dependencies stay in this folder."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys


def main():
    if sys.version_info < (3, 11):
        print("Please install Python 3.11 or newer from https://www.python.org/downloads/")
        return 1
    base = Path(__file__).resolve().parent
    env = base / ".venv"
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    # Test the interpreter that will actually run the app, which can differ
    # from the system python3 used to start this launcher.
    if not any(arg in sys.argv for arg in ("--cli", "--help", "-h")):
        interpreter = python if python.exists() else sys.executable
        probe = subprocess.run([str(interpreter), "-c", "import sys, tkinter; sys.exit(sys.version_info < (3, 11))"],
                               stderr=subprocess.DEVNULL)
        if probe.returncode:
            print("The window needs Python 3.11 or newer with Tcl/Tk.")
            print("On Mac or Windows, install Python from python.org. On Linux, install python3-tk and python3-venv.")
            if python.exists():
                print("After installation, rename this folder's .venv to .venv-old and reopen the launcher.")
            print("You can also run with --cli and a manuscript link.")
            return 1
    if not python.exists():
        print("Setting up vHMML Downloader for the first time...", flush=True)
        subprocess.run([sys.executable, "-m", "venv", str(env)], check=True)
    requirements = base / "requirements.txt"
    signature = hashlib.sha256(requirements.read_bytes()).hexdigest()
    marker = env / ".vhmml-requirements"
    if not marker.exists() or marker.read_text().strip() != signature:
        print("Installing the required packages. This may take a few minutes...", flush=True)
        subprocess.run([str(python), "-m", "pip", "install", "-r", str(requirements)], check=True)
        marker.write_text(signature)
    return subprocess.call([str(python), str(base / "vhmml_downloader.py"), *sys.argv[1:]])


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, subprocess.CalledProcessError) as exc:
        print("Setup could not finish. Check your internet connection and that this folder is writable.")
        print("If the folder was moved, rename its .venv folder to .venv-old and open the launcher again.")
        print(str(exc))
        raise SystemExit(1)
