""
from dataclasses import dataclass, field

import curses


@dataclass
class Row:
    text: str
    kind: str = "panel"
    item: object = None
    open: object = None


@dataclass
class Action:
    label: object
    keys: tuple
    run: object
    rank: int = 4


@dataclass
class Panel:
    kind: str
    title: str
    rows: list
    actions: list = field(default_factory=list)
    chosen: object = None
    offset: int = 0
    note: str = ""

    def choices(self):
        return [row.item for row in self.rows if row.item is not None and row.open is not None]

    def index(self):
        ""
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
        ""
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
        ""
        steps = {curses.KEY_UP: -1, curses.KEY_DOWN: 1, curses.KEY_PPAGE: -8, curses.KEY_NPAGE: 8}
        if key in steps:
            if self.choices():
                self.move(steps[key])
            else:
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
        ""
        labels = [action.label() if callable(action.label) else action.label
                  for action in sorted(self.actions, key=lambda action: action.rank)]
        return " · ".join(label for label in labels if label)

    def viewport(self, room):
        ""
        at = self.index()
        if at is not None:
            if at < self.offset:
                self.offset = at
            elif at >= self.offset + room:
                self.offset = at - room + 1
        self.offset = max(0, min(self.offset, max(0, len(self.rows) - room)))
        return self.rows[self.offset:self.offset + room]
