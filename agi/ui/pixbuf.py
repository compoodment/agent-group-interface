""
import os
import subprocess
import sys

TIMEOUT_S = 15

MAX_PIXELS = 16_000_000
ADDRESS_SPACE = 1536 << 20


def _helper(*args, timeout=TIMEOUT_S):
    try:
        done = subprocess.run([sys.executable, "-m", "agi.ui.pixbuf", *map(str, args)], capture_output=True,
                              timeout=timeout, stdin=subprocess.DEVNULL,
                              cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    except subprocess.TimeoutExpired:
        raise ValueError("reading the image took too long; try again") from None
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 and done.stdout else None


def clipboard_png():
    return _helper("clipboard")


def file_png(path):
    return _helper("file", path)


def _png(pixbuf):
    ok, buffer = pixbuf.save_to_bufferv("png", [], [])
    return bytes(buffer) if ok else b""


def _main(command, *args):
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (ADDRESS_SPACE, ADDRESS_SPACE))
    import gi
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf
    if command == "clipboard":
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gdk, Gtk
        pixbuf = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).wait_for_image()
        return _png(pixbuf) if pixbuf is not None else b""
    info, width, height = GdkPixbuf.Pixbuf.get_file_info(args[0])
    if info is None or width * height > MAX_PIXELS:
        return b""
    pixbuf = GdkPixbuf.Pixbuf.new_from_file(args[0])
    pixbuf = pixbuf.apply_embedded_orientation() or pixbuf
    if command == "file":
        return _png(pixbuf)
    return b""


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(_main(*sys.argv[1:]))
    except Exception:
        sys.exit(1)
