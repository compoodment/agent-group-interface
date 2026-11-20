""

import curses
import re

ENABLE = "\x1b[>1u\x1b[>4;1m"
DISABLE = "\x1b[<u\x1b[>4m"
KITTY = re.compile(r"\[(\d+)(?::[\d:]*)?(?:;(\d+)(?::\d+)?)?(?:;[\d:]*)?u")
XTERM = re.compile(r"\[27;(\d+);(\d+)~")
CURSOR = re.compile(r"[\[O](?:1;(\d+)(?::\d+)?)?([ABCDHF])")
NUMBERED = re.compile(r"\[(\d+)(?:;(\d+)(?::\d+)?)?~")
SHIFT, ALT, CTRL = 1, 2, 4
ENTERS = (13, 57414)
LETTERS = {"A": curses.KEY_UP, "B": curses.KEY_DOWN, "C": curses.KEY_RIGHT, "D": curses.KEY_LEFT,
           "H": curses.KEY_HOME, "F": curses.KEY_END}
NUMBERS = {1: curses.KEY_HOME, 7: curses.KEY_HOME, 4: curses.KEY_END, 8: curses.KEY_END, 3: curses.KEY_DC,
           5: curses.KEY_PPAGE, 6: curses.KEY_NPAGE}
HISTORY = {"A": curses.KEY_SR, "B": curses.KEY_SF}
WORDS = {"D": "b", "C": "f"}
PRIVATE = range(57344, 63744)


def decode(sequence):
    ""
    cursor, numbered = CURSOR.fullmatch(sequence), NUMBERED.fullmatch(sequence)
    if cursor:
        modifiers, letter = int(cursor.group(1) or 1) - 1, cursor.group(2)
        if modifiers & (ALT | CTRL) and letter in WORDS:
            return ("alt", WORDS[letter])
        if modifiers & (SHIFT | ALT | CTRL) and letter in HISTORY:
            return ("key", HISTORY[letter])
        return ("key", LETTERS[letter])
    if numbered:
        key = NUMBERS.get(int(numbered.group(1)))
        return None if key is None else ("key", key)
    kitty, xterm = KITTY.fullmatch(sequence), XTERM.fullmatch(sequence)
    if kitty:
        code, modifiers = int(kitty.group(1)), int(kitty.group(2) or 1) - 1
    elif xterm:
        modifiers, code = int(xterm.group(1)) - 1, int(xterm.group(2))
    else:
        return None
    if code in ENTERS:
        return ("newline",) if modifiers & (SHIFT | ALT | CTRL) else ("key", "\r")
    if code in PRIVATE:
        return None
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
