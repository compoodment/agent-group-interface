""

import re

ENABLE = "\x1b[>1u\x1b[>4;1m"
DISABLE = "\x1b[<u\x1b[>4m"
KITTY = re.compile(r"\[(\d+)(?::[\d:]*)?(?:;(\d+)(?::\d+)?)?(?:;[\d:]*)?u")
XTERM = re.compile(r"\[27;(\d+);(\d+)~")
SHIFT, ALT, CTRL = 1, 2, 4
ENTERS = (13, 57414)


def decode(sequence):
    ""
    kitty, xterm = KITTY.fullmatch(sequence), XTERM.fullmatch(sequence)
    if kitty:
        code, modifiers = int(kitty.group(1)), int(kitty.group(2) or 1) - 1
    elif xterm:
        modifiers, code = int(xterm.group(1)) - 1, int(xterm.group(2))
    else:
        return None
    if code in ENTERS:
        return ("newline",) if modifiers & (SHIFT | ALT | CTRL) else ("key", "\r")
    if code == 27:
        return ("escape",)
    if code == 9:
        return ("key", "\t")
    if code in (8, 127):
        return ("alt", "\x7f") if modifiers & (ALT | CTRL) else ("key", "\x7f")
    if modifiers & CTRL and 64 <= (code & ~32) <= 95:
        return ("key", chr(code & 31))
    if modifiers & ALT and 32 < code < 127:
        return ("alt", chr(code))
    if 32 <= code < 0x110000 and not modifiers & CTRL:
        return ("key", chr(code))
    return None
