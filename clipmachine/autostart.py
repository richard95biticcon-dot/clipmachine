"""Run hands-free on Windows: start Clip Machine when you log in, and keep the PC awake while it runs.

- Start with Windows: a shortcut to start.bat (minimized, no browser tab) in your Startup folder. Off = shortcut removed.
- Keep awake: while the app runs, Windows won't go to sleep (the screen can still turn off), so scheduled posts and
  autopilot keep running. Turn off with CM_KEEP_AWAKE=0.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

from .config import ROOT

log = logging.getLogger(__name__)


def supported() -> bool:
    return sys.platform == "win32"


def startup_link() -> Path:
    return Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Clip Machine.lnk"


def enabled() -> bool:
    return supported() and startup_link().exists()


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def enable() -> None:
    if not supported():
        raise RuntimeError("Start with Windows only works on Windows.")
    link = startup_link()
    link.parent.mkdir(parents=True, exist_ok=True)
    script = (f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut({_ps_quote(str(link))});"
              f"$s.TargetPath={_ps_quote(str(ROOT / 'start.bat'))};$s.Arguments='/boot';"
              f"$s.WorkingDirectory={_ps_quote(str(ROOT))};$s.WindowStyle=7;$s.Description='Clip Machine';$s.Save()")
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                   check=True, capture_output=True, timeout=60)


def disable() -> None:
    try:
        startup_link().unlink()
    except FileNotFoundError:
        pass


ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001


def keep_awake() -> bool:
    """Ask Windows not to sleep while this thread lives (call from a long-running thread). True if applied."""
    if not supported() or os.environ.get("CM_KEEP_AWAKE", "1") == "0":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED))
    except Exception as e:  # noqa: BLE001 - never stop the worker over this
        log.info("keep-awake unavailable: %s", e)
        return False
