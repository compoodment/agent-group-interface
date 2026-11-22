""
import os
import subprocess
import sys

TIMEOUT_S = 15

MAX_PIXELS = 16_000_000
NO_GTK = 3

CLIPBOARD_NOTE = ("Couldn't read the clipboard: Ctrl+V needs GTK 3 for Python (python3-gi). Your terminal's own "
                  "paste (often Ctrl+Shift+V) works for text.")
MISSING_NOTE = "Attaching pictures needs GTK 3 for Python (python3-gi)."
ADDRESS_SPACE = 1536 << 20


class ImageSupportMissing(ValueError):
    ""

    def __init__(self):
        super().__init__(MISSING_NOTE)


def load_gtk(*namespaces):
    ""
    try:
        import gi
        for name, version in namespaces:
            gi.require_version(name, version)
        import importlib
        return [importlib.import_module("gi.repository." + name) for name, _ in namespaces]
    except (ImportError, ValueError):
        raise ImageSupportMissing from None


def _helper(*args, timeout=TIMEOUT_S):
    try:
        done = subprocess.run([sys.executable, "-m", "agi.ui.pixbuf", *map(str, args)], capture_output=True,
                              timeout=timeout, stdin=subprocess.DEVNULL,
                              cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    except subprocess.TimeoutExpired:
        raise ValueError("reading the image took too long; try again") from None
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode == NO_GTK:
        raise ImageSupportMissing
    return done.stdout if done.returncode == 0 and done.stdout else None


def file_png(path):
    return _helper("file", path)


def _png(pixbuf):
    ok, buffer = pixbuf.save_to_bufferv("png", [], [])
    return bytes(buffer) if ok else b""


def _main(command, *args):
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (ADDRESS_SPACE, ADDRESS_SPACE))
    _, GdkPixbuf = load_gtk(("Gdk", "3.0"), ("GdkPixbuf", "2.0"))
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
    except ImageSupportMissing:
        sys.exit(NO_GTK)
    except Exception:
        sys.exit(1)
