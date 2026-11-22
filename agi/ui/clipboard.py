""
import os
import subprocess
import sys

from agi.ui.pixbuf import ADDRESS_SPACE, TIMEOUT_S

CHECK_EVERY_S = 10
READY = b"ok"


def _helper(command, data=b"", timeout=TIMEOUT_S):
    try:
        return subprocess.run([sys.executable, "-m", "agi.ui.clipboard", command], input=data, capture_output=True,
                              timeout=timeout,
                              cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    except subprocess.TimeoutExpired:
        raise ValueError("the clipboard took too long; try again") from None
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"the clipboard helper didn't start ({error})") from None


def copy(text):
    ""
    done = _helper("copy", text.encode("utf-8"))
    said = done.stdout.decode("utf-8", "replace").strip()
    if done.returncode != 0 or not said.startswith(READY.decode()):
        raise ValueError(said or "the clipboard helper failed")
    return int(said.split()[1])


def read():
    try:
        done = _helper("read")
    except ValueError as error:
        if "too long" in str(error):
            raise
        return None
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
    import gi
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkX11", "3.0")
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gdk, GdkX11, Gtk
    if not Gtk.init_check([])[0] or Gdk.Display.get_default() is None:
        raise ValueError("no desktop display to copy to")
    return Gdk, Gtk


def _own(text, report):
    ""
    from gi.repository import GLib
    Gdk, Gtk = _gtk()
    board = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    board.set_text(text, -1)
    ours = _owner(Gdk)
    if ours is None:
        raise ValueError("another program kept the clipboard")
    loop = GLib.MainLoop()

    def lost(*_):
        if _owner(Gdk) != ours:
            loop.quit()
        return True

    board.connect("owner-change", lost)
    GLib.timeout_add_seconds(CHECK_EVERY_S, lost)
    os.write(report, READY + f" {os.getpid()}".encode())
    os.close(report)
    loop.run()


def _owner(Gdk):
    ""
    window = Gdk.selection_owner_get(Gdk.SELECTION_CLIPBOARD)
    return window.get_xid() if window is not None else None


def _copy(text):
    ""
    readable, writable = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(readable)
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        try:
            _own(text, writable)
            status = 0
        except Exception as error:
            try:
                os.write(writable, str(error).encode() or b"the clipboard helper failed")
            except OSError:
                pass
            status = 1
        os._exit(status)
    os.close(writable)
    said = b""
    while chunk := os.read(readable, 4096):
        said += chunk
    os.close(readable)
    if not said.startswith(READY):
        os.waitpid(pid, 0)
    return said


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
    command = sys.argv[1:2]
    if command == ["copy"]:
        said = _copy(sys.stdin.buffer.read().decode("utf-8", "replace"))
        sys.stdout.buffer.write(said)
        sys.exit(0 if said.startswith(READY) else 1)
    try:
        sys.stdout.buffer.write(_read() if command == ["read"] else b"")
    except Exception:
        sys.exit(1)
