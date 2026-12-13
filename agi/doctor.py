"""Static checks. Keep environment values, file names and chat content out of the report."""
import os
from pathlib import Path
import shutil
import sys


def report():
    def available(value):
        return "found" if value else "missing"

    print("Local checks only. No agent or sign-in was started.")
    print("Python 3.11 or newer:", "yes" if sys.version_info >= (3, 11) else "no")
    print("UTF-8 terminal:", "yes" if getattr(sys.stdout, "encoding", "") in ("utf-8", "utf8") else "no")
    for name in ("agi", "claude", "codex", "gemini", "opencode", "ollama", "ssh", "secret-tool"):
        print(f"{name} on PATH:", available(shutil.which(name)))
    launcher = Path(__file__).resolve().parents[1] / "bin" / "agi-mcp-ssh"
    print("SSH launcher:", available(launcher.is_file() and os.access(launcher, os.X_OK)))
    print("Desktop session bus variable:", available(os.environ.get("DBUS_SESSION_BUS_ADDRESS")))
    print("Only the clients you use need to be installed. Sign-in and keyring access were not tested.")
