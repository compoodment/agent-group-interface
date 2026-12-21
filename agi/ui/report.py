"""Read a local report in a terminal that has no desktop connection."""
import curses
from html.parser import HTMLParser
from pathlib import Path
import re
import struct
from urllib.parse import unquote, urlsplit

from agi.ui import pixbuf
from agi.ui.text import clean, cell_width

PICTURES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
TEXT_LIMIT = 256 * 1024


class Page(HTMLParser):
    """Only collect text and picture references. Never render scripts or fetch resources."""

    def __init__(self):
        super().__init__()
        self.parts = []
        self.images = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.hidden = True
        elif tag in ("p", "br", "li", "h1", "h2", "h3", "div", "tr", "figure"):
            self.parts.append("\n")
        elif tag in ("a", "img"):
            self.images.append(dict(attrs).get("src" if tag == "img" else "href") or "")

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def read(path):
    from agi.ui.render import safe_target
    name, error = safe_target(str(path))
    if error:
        raise ValueError(error)
    path = Path(name)
    if not path.is_file():
        raise ValueError("Choose a regular file")
    if path.suffix.lower() in PICTURES:
        data = pixbuf._helper("preview", path)
        if not data:
            raise ValueError("Could not read this picture")
        width, height = struct.unpack(">II", data[:8])
        return (width, height, data[8:]), []
    with path.open("rb") as stream:
        raw = stream.read(TEXT_LIMIT + 1)
    if b"\0" in raw:
        raise ValueError("This file has no text preview")
    text = raw[:TEXT_LIMIT].decode("utf-8", "replace")
    if path.suffix.lower() in (".html", ".htm"):
        page = Page()
        page.feed(text)
        refs = page.images
        text = "\n".join(" ".join(line.split()) for line in "".join(page.parts).splitlines() if line.strip())
    else:
        refs = re.findall(r"\]\(([^)\n]+)\)", text)
    images = {}
    for ref in refs:
        if len(images) >= 100:
            break
        if not ref or ":" in ref or ref.startswith("//"):
            continue
        target = unquote(urlsplit(ref).path)
        if "\0" not in target and Path(target).suffix.lower() in PICTURES:
            images[path.parent / target] = None
    if len(raw) > TEXT_LIMIT:
        text += "\n[Preview ends at 256 KiB]"
    return clean(text), list(images)


def lines(text, width):
    start = used = 0
    for i, char in enumerate(text):
        cells = cell_width(char)
        if char == "\n" or used + cells > width:
            yield text[start:i]
            start = i + (char == "\n")
            used = 0
        if char != "\n":
            used += cells
    yield text[start:]


class Report:
    def __init__(self, path):
        self.paths = [Path(path)]
        self.index = self.x = self.y = 0
        self.zoom = 1
        self.loading = False
        self.content = ""
        self.wrapped = []
        self.width = 0

    def load(self, screen, index):
        if self.loading:
            return
        self.loading = True
        self.index = index % len(self.paths)
        self.x = self.y = self.width = 0
        self.zoom = 1
        self.content = "Opening…"
        path = self.paths[self.index]

        def loaded(result):
            self.loading = False
            if isinstance(result, Exception):
                self.content = "Could not open this file. " + clean(str(result))
            else:
                self.content, images = result
                if not self.index:
                    self.paths[1:] = images
            self.width = 0

        screen.in_background(lambda: read(path), loaded)

    def key(self, screen, key):
        if key == curses.KEY_MOUSE:
            event = screen.mouse_events.popleft() if screen.mouse_events else None
            if not event:
                return
            if event[-1] & curses.BUTTON4_PRESSED:
                self.y = max(0, self.y - 3)
            elif event[-1] & getattr(curses, "BUTTON5_PRESSED", 0):
                self.y += 3
        elif key in ("q", "\x03", "\x1b"):
            screen.escape()
        elif key in ("[", "]", "\t") and len(self.paths) > 1:
            self.load(screen, self.index + (-1 if key == "[" else 1))
        elif key in ("+", "=", "-") and isinstance(self.content, tuple):
            self.zoom = max(1, min(32, self.zoom * 2 if key != "-" else self.zoom // 2))
        else:
            page = max(1, screen.win.getmaxyx()[0] - 3)
            self.y = max(0, self.y + {curses.KEY_UP: -1, curses.KEY_DOWN: 1,
                                     curses.KEY_NPAGE: page, curses.KEY_PPAGE: -page}.get(key, 0))
            self.x = max(0, self.x + {curses.KEY_LEFT: -4, curses.KEY_RIGHT: 4}.get(key, 0))

    def draw(self, screen, height, width):
        label = clean(self.paths[self.index].name).replace("\n", " ")
        count = len(self.paths)
        screen._put(0, 0, f"{self.index + 1}/{count}  {label}", curses.A_BOLD)
        hint = "Esc back  " + ("[ ] files  " if count > 1 else "")
        if isinstance(self.content, tuple):
            self.picture(screen, width, height - 2)
            hint += f"+/- zoom {self.zoom}x  Arrows move"
        else:
            if self.width != width:
                self.wrapped = list(lines(self.content, width))
                self.width = width
            self.y = min(self.y, max(0, len(self.wrapped) - height + 2))
            for y, line in enumerate(self.wrapped[self.y:self.y + height - 2], 1):
                screen._put(y, 0, line)
            hint += f"↑↓ scroll  {self.y + 1}/{len(self.wrapped)}"
        screen._put(height - 1, 0, hint, curses.A_REVERSE)

    def picture(self, screen, width, height):
        w, h, rgb = self.content
        scale = min(width / w, height * 2 / h) * self.zoom
        cols, rows = max(1, int(w * scale)), max(1, int(h * scale / 2))
        self.x = min(self.x, max(0, cols - width))
        self.y = min(self.y, max(0, rows - height))
        rich = getattr(curses, "COLORS", 0) >= 256 and curses.COLOR_PAIRS >= 256
        # The chat palette ends below pair 192. Use the last 64 pairs for a 4 x 4 x 4 cube.
        if rich:
            for i in range(64):
                r, g, b = (int((i >> shift & 3) * 5 / 3 + .5) for shift in (4, 2, 0))
                curses.init_pair(192 + i, 16 + r * 36 + g * 6 + b, -1)
        for y in range(min(height, rows)):
            v = int((y + self.y + .5) * h / rows)
            for x in range(min(width, cols)):
                u = int((x + self.x + .5) * w / cols)
                p = (v * w + u) * 3
                r, g, b = rgb[p:p+3]
                if rich:
                    pair = 192 + (r >> 6) * 16 + (g >> 6) * 4 + (b >> 6)
                    screen._put(y+1, x, "█", curses.color_pair(pair))
                else:
                    screen._put(y+1, x, " .:-=+*#%@"[(r + g + b) * 9 // 765])
