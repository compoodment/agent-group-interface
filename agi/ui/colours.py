"""Colours for the chat screen: names and #rrggbb to terminal colours, and the readable shade a colour is drawn in
on this terminal's background."""

import colorsys
import curses
import functools

NAMED_COLOURS = {"white": (255, 255, 255), "lightblue": (190, 225, 255), "blue": (106, 134, 242),
                 "cyan": (95, 215, 215), "teal": (0, 175, 175), "green": (135, 215, 135), "yellow": (215, 175, 95),
                 "orange": (255, 175, 95), "red": (255, 95, 95), "pink": (255, 135, 215), "magenta": (215, 95, 215),
                 "violet": (175, 135, 255), "purple": (135, 95, 215), "grey": (178, 178, 178), "gray": (178, 178, 178)}
SWATCHES = ("red", "orange", "yellow", "green", "teal", "blue", "violet", "pink")   # the picker's few choices
FALLBACK = "magenta"            # an agent's default when its profile never had one of its own


def colour_rgb(value):
    """A profile colour: one of NAMED_COLOURS or #rrggbb, as (r, g, b), or None."""
    if isinstance(value, str) and len(value) == 7 and value.startswith("#"):
        try:
            return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))
        except ValueError:
            return None
    return NAMED_COLOURS.get(value)


def parse(text, bare_hex=False):
    """What a person typed as a colour, in the form that is saved: a name from NAMED_COLOURS, or #rrggbb in lower
    case (#abc too). Digits without the # count only when `bare_hex` (the picker's hex field), since "bad" and "fed"
    are words too. None for anything else."""
    text = (text or "").strip().lower()
    if text in NAMED_COLOURS:
        return text
    if not text.startswith("#") and not bare_hex:
        return None
    digits = text[1:] if text.startswith("#") else text
    if len(digits) == 3 and all(ch in "0123456789abcdef" for ch in digits):
        digits = "".join(ch * 2 for ch in digits)
    if len(digits) == 6 and all(ch in "0123456789abcdef" for ch in digits):
        return "#" + digits
    return None


def hex_of(rgb):
    return "#" + "".join(f"{round(max(0, min(255, channel))):02x}" for channel in rgb)


def luminance(rgb):
    return (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255


def readable(rgb, light):
    """The shade actually drawn: a colour too pale for a light background is darkened, one too dark for a dark
    background lightened, so every agent stays legible whatever was chosen."""
    if light and luminance(rgb) > 0.55:
        return tuple(channel * 0.45 for channel in rgb)
    if not light and luminance(rgb) < 0.2:
        return tuple(channel + (255 - channel) * 0.55 for channel in rgb)
    return tuple(rgb)


def nearest_256(rgb):
    """The nearest xterm-256 colour: the 6×6×6 cube or the grey ramp."""
    levels = (0, 95, 135, 175, 215, 255)
    cube = [min(range(6), key=lambda i: abs(levels[i] - channel)) for channel in rgb]
    best = (16 + 36 * cube[0] + 6 * cube[1] + cube[2], tuple(levels[i] for i in cube))
    if max(rgb) - min(rgb) > 24:
        return _nearest_coloured(tuple(rgb))
    grey = min(range(24), key=lambda i: abs(8 + 10 * i - sum(rgb) / 3))
    candidates = [best, (232 + grey, (8 + 10 * grey,) * 3)]
    return min(candidates, key=lambda item: sum((a - b) ** 2 for a, b in zip(item[1], rgb)))[0]


def _hue(rgb):
    return colorsys.rgb_to_hls(*(channel / 255 for channel in rgb))[0] * 360


@functools.lru_cache(maxsize=256)
def _nearest_coloured(rgb):
    """A coloured input stays that colour on a 256-colour terminal. By distance alone the shades a light background
    gets land on greys or mud: violet darkened to #4f3d73 became grey 240, and orange and yellow the same olive. So
    the pick is the nearest cell of the cube that isn't grey, with a hue difference counting 5 per degree."""
    levels = (0, 95, 135, 175, 215, 255)
    hue = _hue(rgb)

    def cost(cell):
        turn = abs(_hue(cell[1]) - hue)
        return sum((a - b) ** 2 for a, b in zip(cell[1], rgb)) + (5 * min(turn, 360 - turn)) ** 2
    return min(((16 + 36 * r + 6 * g + b, (levels[r], levels[g], levels[b]))
                for r in range(6) for g in range(6) for b in range(6) if not r == g == b), key=cost)[0]


def nearest_8(rgb):
    basic = {curses.COLOR_RED: (205, 0, 0), curses.COLOR_GREEN: (0, 205, 0), curses.COLOR_YELLOW: (205, 205, 0),
             curses.COLOR_BLUE: (0, 0, 238), curses.COLOR_MAGENTA: (205, 0, 205), curses.COLOR_CYAN: (0, 205, 205),
             curses.COLOR_WHITE: (229, 229, 229)}
    return min(basic, key=lambda colour: sum((a - b) ** 2 for a, b in zip(basic[colour], rgb)))


def shade_note(value, light):
    """What the picker says when the colour is drawn in a different shade on this background, else None:
    "shown as #5a6d73 on this light terminal"."""
    rgb = colour_rgb(value)
    if rgb is None:
        return None
    shown = readable(rgb, light)
    if hex_of(shown) == hex_of(rgb):
        return None
    return f"shown as {hex_of(shown)} on this {'light' if light else 'dark'} terminal"
