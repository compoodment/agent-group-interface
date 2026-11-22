""

import re
from datetime import datetime, timedelta

NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
TIME = r"(?:at\s+)?(\d{1,2})(?::(\d{2}))?"
FORMS = (
    ("span", re.compile(r"(?:^|\s)(?:in\s+)?(\d+)\s*(m|min|h|d)\Z", re.I)),
    ("date", re.compile(r"(?:^|\s)(\d{4}-\d{2}-\d{2})(?:\s+" + TIME + r")?\Z", re.I)),
    ("day", re.compile(r"(?:^|\s)(today|tomorrow|mon\w*|tue\w*|wed\w*|thu\w*|fri\w*|sat\w*|sun\w*)\s+" + TIME + r"\Z",
                       re.I)),
    ("clock", re.compile(r"(?:^|\s)(?:at\s+)?(\d{1,2}):(\d{2})\Z", re.I)),
)


def _at(day, hour, minute, zone=None):
    ""
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("Use a time like 9:00 or 17:30.")
    naive = day.replace(hour=hour, minute=minute, second=0, microsecond=0, tzinfo=None)
    due = naive.replace(tzinfo=zone) if zone else naive.astimezone()
    back = datetime.fromtimestamp(due.timestamp(), zone or due.tzinfo) if zone else \
        datetime.fromtimestamp(due.timestamp()).astimezone()
    if (back.hour, back.minute) != (hour, minute):
        raise ValueError(f"{hour}:{minute:02d} doesn't exist that day (the clocks change); pick another time.")
    return due


def parse(text, now=None, zone=None):
    ""
    now = now or datetime.now().astimezone()
    text = " ".join(text.split())
    for kind, form in FORMS:
        found = form.search(text)
        if not found:
            continue
        word = found[1].lower() if kind == "day" else ""
        names = [name for name in NAMES if name.startswith(word)] if word not in ("", "today", "tomorrow") else []
        if word not in ("", "today", "tomorrow") and not names:
            continue
        title = text[:found.start()].strip()
        if not title:
            raise ValueError("Say what the to-do is, then when: /todo add check the release tomorrow 9:00")
        if kind == "span":
            amount, unit = int(found[1]), found[2].lower()
            step = {"m": timedelta(minutes=1), "min": timedelta(minutes=1), "h": timedelta(hours=1),
                    "d": timedelta(days=1)}[unit]
            try:
                return title, now + amount * step
            except OverflowError:
                raise ValueError("That's further ahead than a date can go; use something like 2h or 3d.") from None
        if kind == "date":
            try:
                day = datetime.strptime(found[1], "%Y-%m-%d")
            except ValueError:
                raise ValueError("Use a date like 2026-11-25.") from None
            return title, _at(day, int(found[2] or 9), int(found[3] or 0), zone)
        if kind == "clock":
            due = _at(now, int(found[1]), int(found[2]), zone)
            return title, due if due > now else _at(now + timedelta(days=1), int(found[1]), int(found[2]), zone)
        hour, minute = int(found[2]), int(found[3] or 0)
        if word in ("today", "tomorrow"):
            return title, _at(now + timedelta(days=word == "tomorrow"), hour, minute, zone)
        ahead = (NAMES.index(names[0]) - now.weekday()) % 7
        due = _at(now + timedelta(days=ahead), hour, minute, zone)
        return title, due if due > now else _at(now + timedelta(days=ahead + 7), hour, minute, zone)
    return text, None


def say(due):
    ""
    return due.strftime("%a %-d %b %H:%M")
