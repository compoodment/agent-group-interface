""
import base64
import os
import subprocess
import sys

from agi.ui import clipboard_owner
from agi.ui.pixbuf import ADDRESS_SPACE, NO_GTK, TIMEOUT_S, ImageSupportMissing, load_gtk


def _helper(arguments, data=b"", timeout=TIMEOUT_S):
    try:
        return subprocess.run([sys.executable, *arguments], input=data, capture_output=True, timeout=timeout,
                              cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    except subprocess.TimeoutExpired:
        raise ValueError("the clipboard took too long; try again") from None
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"the clipboard helper didn't start ({error})") from None


OSC52_LIMIT = 1_000_000


def over_ssh():
    ""
    return (bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))
            and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")))


def osc52(text, out=None):
    ""
    data = text.encode("utf-8")
    if len(data) > OSC52_LIMIT:
        raise ValueError("too long for the terminal's clipboard; copy less at a time")
    out = out or sys.stdout
    out.write("\x1b]52;c;" + base64.b64encode(data).decode("ascii") + "\x07")
    out.flush()
    return 0


class RemoteClipboard(ValueError):
    ""


def copy(text):
    ""
    if over_ssh():
        return osc52(text)

    done = _helper(["-I", "-S", clipboard_owner.__file__, str(ADDRESS_SPACE)], text.encode("utf-8"))
    said = done.stdout.decode("utf-8", "replace").strip()
    if done.returncode != 0 or not said.startswith(clipboard_owner.READY.decode()):
        raise ValueError(said or "the clipboard helper failed")
    return int(said.split()[1])


def read():
    if over_ssh():
        raise RemoteClipboard("over SSH, paste with your terminal's own paste (Ctrl+Shift+V or a right-click)")
    try:
        done = _helper(["-m", "agi.ui.clipboard", "read"])
    except ValueError as error:
        if "too long" in str(error):
            raise
        return None
    if done.returncode == NO_GTK:
        raise ImageSupportMissing
    if done.returncode != 0 or not done.stdout:
        return None
    kind, data = done.stdout[:1], done.stdout[1:]
    if kind == b"I":
        return "image", data
    return "text", data.decode("utf-8", "replace")


def _gtk():
    ""
    os.environ["GDK_BACKEND"] = "x11"
    os.environ["NO_AT_BRIDGE"] = "1"
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (ADDRESS_SPACE, ADDRESS_SPACE))
    Gdk, Gtk = load_gtk(("Gdk", "3.0"), ("Gtk", "3.0"))
    if not Gtk.init_check([])[0] or Gdk.Display.get_default() is None:
        raise ValueError("no desktop display to read from")
    return Gdk, Gtk


def _read():
    Gdk, Gtk = _gtk()
    board = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    if board.wait_is_image_available():
        from agi.ui.pixbuf import _png
        image = board.wait_for_image()
        if image is not None:
            return b"I" + _png(image)
    text = board.wait_for_text()
    return b"T" + text.encode("utf-8") if text else b""


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(_read() if sys.argv[1:] == ["read"] else b"")
    except ImageSupportMissing:
        sys.exit(NO_GTK)
    except Exception:
        sys.exit(1)
