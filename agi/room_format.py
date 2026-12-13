"""Which data format a chat folder is in, checked before anything reads or writes it. Compatibility covers stored
data only: a conversion is written when the stored meaning changes, never kept for caches or interfaces.

`format.json` sits beside the journal: a header line in the journal would clash with message numbers. A folder
without it is either new (it gets the marker) or from alpha.5, which has no marker: that one is checked once, then
marked. A folder marked with a newer format is left byte for byte as it is, with a message naming what reads it.
An older marked format would need a conversion, written only when the stored meaning actually changes; until then
there is none, and such a folder is refused the same way.

alpha.5 can't see the marker, so a format change must stop older writers first and move the new data to its own
folder: alpha.5 treats a missing counter as zero, so renaming a file alone would let it carry on writing."""

import json
import os
import tempfile
from pathlib import Path

FORMAT = 1
MARKER = "format.json"
_checked = None          # (folder, the marker's identity) once this process has accepted it


class RoomFormatError(ValueError):
    pass


def _identity(info):
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _has_data(folder):
    return any((folder / name).exists() for name in ("seq", "chat", "agents.json", "membership.json"))


def _validate_unmarked(folder):
    """An unmarked folder with data is alpha.5's format: its counter, when the file exists, is a number, and its newest
    committed journal line is a record with a numbered id. The counter may be absent or behind the journal (the
    store writes it after the durable append), and an unfinished last line is the store's to recover, so neither
    counts against it. Anything else is refused untouched."""
    problem = "This chat folder isn't in a format AGI knows, and it has no format marker. Nothing was changed."
    seq = folder / "seq"
    try:
        if seq.exists():
            int(seq.read_text(encoding="ascii").strip())    # an empty counter fails the store's first write too
    except (OSError, ValueError, UnicodeDecodeError):
        raise RoomFormatError(problem) from None
    days = sorted((folder / "chat").glob("*.jsonl")) if (folder / "chat").is_dir() else []
    for day in reversed(days):
        data = day.read_bytes()
        committed = data[:data.rfind(b"\n") + 1].splitlines()
        lines = [line for line in committed if line.strip()]
        if not lines:
            continue
        try:
            last = json.loads(lines[-1])
        except ValueError:
            raise RoomFormatError(problem) from None
        if not isinstance(last, dict) or type(last.get("id")) is not int:
            raise RoomFormatError(problem)
        break


def _publish(folder):
    """Write the marker without ever replacing one: a unique temporary file, then a hard link that fails if another
    process or thread published first, whose marker then wins and is read like any other."""
    from agi import __version__
    descriptor, scratch = tempfile.mkstemp(prefix=f".{MARKER}.", dir=folder)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as out:
            out.write(json.dumps({"format": FORMAT, "written_by": __version__}) + "\n")
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(scratch, folder / MARKER)
        except FileExistsError:
            pass
    finally:
        os.unlink(scratch)
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def read(marker_bytes):
    """The format number in a marker's bytes, or RoomFormatError naming why it can't be used."""
    try:
        record = json.loads(marker_bytes)
    except ValueError:
        record = None
    if not isinstance(record, dict) or type(record.get("format")) is not int or record["format"] < 1:
        raise RoomFormatError(f"This chat folder's {MARKER} can't be read. Nothing was changed.")
    number = record["format"]
    if number > FORMAT:
        by = record.get("written_by")
        source = f" (saved by AGI {by})" if isinstance(by, str) and by.isprintable() and len(by) < 40 else ""
        raise RoomFormatError(f"This chat uses a newer format, {number}{source}. Update AGI to open it. "
                              "Nothing was changed.")
    if number < FORMAT:
        raise RoomFormatError(f"This chat uses format {number}, which this AGI no longer reads. Nothing was changed.")
    return number


def check(folder):
    """Accept the folder's format before any read or write, or raise RoomFormatError having changed nothing. A new
    or unmarked alpha.5 folder is marked. Costs one stat once a process has accepted the marker."""
    global _checked
    folder = Path(folder)
    marker = folder / MARKER
    try:
        info = marker.stat()
    except FileNotFoundError:
        info = None
    if info is not None:
        key = (str(folder), _identity(info))
        if _checked == key:
            return
        read(marker.read_bytes())
        _checked = key
        return
    if folder.exists() and _has_data(folder):
        _validate_unmarked(folder)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    _publish(folder)
    info = marker.stat()
    read(marker.read_bytes())               # whichever marker won, checked before it's trusted
    _checked = (str(folder), _identity(info))
