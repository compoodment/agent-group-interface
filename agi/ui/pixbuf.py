"""Convert images to PNG in a short-lived GTK helper process. The chat screen never imports GTK."""
import os
import subprocess
import sys

TIMEOUT_S = 15               # the helper loads GTK cold for each image: ~0.6 s when idle, but over 4 s on a busy
                             # constrained machine, which may then refuse a valid picture (T4218, #5258)
MAX_PIXELS = 16_000_000      # the store's own limit: a bigger file isn't decoded at all
NO_GTK = 3                   # the helper's exit code for "gi or its typelibs aren't installed", not "not an image"
# two notes (Codex, #6145): Ctrl+V can't read any clipboard without GTK, text included; a dropped picture can't be read
CLIPBOARD_NOTE = ("Couldn't read the clipboard: Ctrl+V needs GTK 3 for Python (python3-gi). Your terminal's own "
                  "paste (often Ctrl+Shift+V) works for text.")
MISSING_NOTE = "Attaching pictures needs GTK 3 for Python (python3-gi)."
ADDRESS_SPACE = 1536 << 20   # the helper's memory cap, set before GTK loads or anything is decoded (Codex, #2147)


class ImageSupportMissing(ValueError):
    """This machine can't handle images at all (no GTK 3 for Python), as opposed to "that wasn't an image"."""

    def __init__(self):
        super().__init__(MISSING_NOTE)


def load_gtk(*namespaces):
    """gi.repository modules for the helpers; ImageSupportMissing when gi or a typelib is not installed."""
    try:
        import gi
        for name, version in namespaces:
            gi.require_version(name, version)
        import importlib
        return [importlib.import_module("gi.repository." + name) for name, _ in namespaces]
    except (ImportError, ValueError):       # require_version raises ValueError for a missing typelib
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


def cap_address_space(limit=ADDRESS_SPACE):
    """Lower this process's address space to `limit`, or keep a lower limit it was started under: a process may
    not raise its hard limit, and trying failed every image under a parent capped at 800 MiB (Codex, #24212). Only
    the soft limit changes, which is the one enforced: the inherited hard limit stays, so a long-lived process
    isn't capped for good (OpenCode, #24323). clipboard_owner._own keeps a copy of this rule."""
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = min([limit, *(value for value in (soft, hard) if value != resource.RLIM_INFINITY)])   # 640/800 stays 640
    resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    return limit


def _main(command, *args):
    cap_address_space()
    _, GdkPixbuf = load_gtk(("Gdk", "3.0"), ("GdkPixbuf", "2.0"))
    info, width, height = GdkPixbuf.Pixbuf.get_file_info(args[0])     # the header only: no decode yet
    if info is None or width * height > MAX_PIXELS:
        return b""
    pixbuf = GdkPixbuf.Pixbuf.new_from_file(args[0])
    pixbuf = pixbuf.apply_embedded_orientation() or pixbuf
    if command == "preview":
        import struct
        width, height = pixbuf.get_width(), pixbuf.get_height()
        scale = min(1, 1600 / max(width, height))
        w, h = max(1, round(width * scale)), max(1, round(height * scale))
        image = pixbuf.composite_color_simple(w, h, GdkPixbuf.InterpType.BILINEAR, 255, 8, 0x777777, 0x999999)
        pixels = image.get_pixels()
        stride = image.get_rowstride()
        return struct.pack(">II", w, h) + b"".join(pixels[i:i+w*3] for i in range(0, h*stride, stride))
    if command == "file":
        return _png(pixbuf)
    return b""


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(_main(*sys.argv[1:]))
    except ImageSupportMissing:
        sys.exit(NO_GTK)
    except Exception:          # noqa: BLE001 - no image is the answer, whatever went wrong
        sys.exit(1)
