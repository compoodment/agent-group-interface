"""Static checks. Keep environment values, file names and chat content out of the report."""
import os
from pathlib import Path
import shutil
import sys

from agi import runtime, store


def writable(folder):
    """Check permissions on the nearest existing ancestor without creating a room."""
    try:
        while not folder.exists() and not folder.is_symlink() and folder != folder.parent:
            folder = folder.parent
        return folder.is_dir() and os.access(folder, os.W_OK | os.X_OK)
    except OSError:
        return False


def report():
    def available(value):
        return "found" if value else "missing"

    print("Local checks only. No agent or sign-in was started.")
    build = runtime.revision(runtime.ROOT)
    if build is not None:
        print(f"Build: {build}")          # a checkout or a Preview build; a tagged release has only its version
    print("Python 3.11 or newer:", "yes" if sys.version_info >= (3, 11) else "no")
    print("UTF-8 terminal:", "yes" if getattr(sys.stdout, "encoding", "") in ("utf-8", "utf8") else "no")
    print("Chat folder writable:", "yes" if writable(store.DATA_DIR) else "no")
    for name in ("agi", "claude", "codex", "gemini", "opencode", "ollama", "ssh", "secret-tool"):
        print(f"{name} on PATH:", available(shutil.which(name)))
    launcher = Path(__file__).resolve().parents[1] / "bin" / "agi-mcp-ssh"
    print("SSH launcher:", available(launcher.is_file() and os.access(launcher, os.X_OK)))
    print("Desktop session bus variable:", available(os.environ.get("DBUS_SESSION_BUS_ADDRESS")))
    print("Only the clients you use need to be installed. Sign-in and keyring access were not tested.")
