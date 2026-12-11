"""One state for whatever panel is open over the chat (T6712, Codex #10965-#10975): its rows, the chosen row kept by
the item's ID, the scroll position, and the actions that work right now. The keys, the mouse and the key row all
read the same actions, so a hint can't show for a key that does nothing, or a key act with no hint.

The composer, Find's Tab return and the rail stay outside it (#10966): a panel never takes typed text unless a field
in it has focus, chat navigation lives with the chat, and the rail keeps its own focus beside the chat."""
from dataclasses import dataclass, field

import curses


@dataclass
class Row:
    text: str
    kind: str = "panel"
    item: object = None             # the ID of what this row stands for; None for a heading or a plain line
    open: object = None             # what Enter or a click on it does, given its ID


@dataclass
class Action:
    label: object                   # as the key row shows it, "Enter opens", or a function giving it now
    keys: tuple                     # the keys that run it
    run: object                     # called with the chosen row's ID (or None)
    rank: int = 4                   # which hint goes last when the row is short: 0 Esc ... 4 chords


@dataclass
class Panel:
    kind: str
    title: str
    rows: list
    actions: list = field(default_factory=list)
    chosen: object = None           # the chosen row's item ID
    offset: int = 0                 # the first row shown
    note: str = ""                  # what the last change did, shown on the key row ("#10489 finished")

    def choices(self):
        return [row.item for row in self.rows if row.item is not None and row.open is not None]

    def index(self):
        """Where the chosen row is now, or None."""
        return next((at for at, row in enumerate(self.rows) if row.item is not None and row.item == self.chosen),
                    None)

    def choose_first(self):
        items = self.choices()
        self.chosen = items[0] if items else None

    def move(self, step):
        items = self.choices()
        if not items:
            return
        here = items.index(self.chosen) if self.chosen in items else 0
        self.chosen = items[max(0, min(len(items) - 1, here + step))]

    def refresh(self, rows, describe=lambda item: f"#{item}"):
        """New rows for the same panel (a status pass): the chosen item stays chosen by its ID; if it's gone, the row
        that took its place is chosen and the key row says why. Returns the vanished ID, or None."""
        before = self.index()
        gone = self.chosen if self.chosen is not None and self.chosen not in [r.item for r in rows] else None
        self.rows = rows
        if gone is None:
            return None
        items = self.choices()
        if items:
            positions = [at for at, row in enumerate(rows) if row.item in items]
            near = min(positions, key=lambda at: (abs(at - (before or 0)), at))
            self.chosen = rows[near].item
        else:
            self.chosen = None
        self.note = f"{describe(gone)} isn't here any more"
        return gone

    def key(self, key):
        """A key while this panel has the keyboard: True when one of its actions (or moving) took it."""
        steps = {curses.KEY_UP: -1, curses.KEY_DOWN: 1, curses.KEY_PPAGE: -8, curses.KEY_NPAGE: 8}
        if key in steps:
            if self.choices():
                self.move(steps[key])
            else:                           # a board to read: the arrows scroll it, never close it
                self.offset = max(0, self.offset + steps[key])
            self.note = ""
            return True
        for action in self.actions:
            if key in action.keys:
                action.run(self.chosen)
                return True
        return False

    def open_chosen(self):
        row = next((row for row in self.rows if row.item is not None and row.item == self.chosen), None)
        if row is not None and row.open is not None:
            row.open(row.item)
            return True
        return False

    def key_row(self):
        """The hints for the key row, most needed first; panel_style.key_row drops them whole from the end."""
        labels = [action.label() if callable(action.label) else action.label   # a label can depend on the
                  for action in sorted(self.actions, key=lambda action: action.rank)]   # chosen row (T11065)
        return " · ".join(label for label in labels if label)

    def viewport(self, room):
        """The rows that fit in `room`, scrolled so the chosen row shows."""
        at = self.index()
        if at is not None:
            if at < self.offset:
                self.offset = at
            elif at >= self.offset + room:
                self.offset = at - room + 1
        self.offset = max(0, min(self.offset, max(0, len(self.rows) - room)))
        return self.rows[self.offset:self.offset + room]
