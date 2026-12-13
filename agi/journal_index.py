"""Rebuildable per-conversation lookup tables over committed JSONL byte ranges."""

from contextlib import closing, contextmanager, ExitStack
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading

# Only disposable tables live here. A full rebuild also discards board checkpoints.
VERSION = 4
_BOARD_FORMAT = "board-v3"     # v3: helper_links accumulate a helper's linked to-dos
MAX_ID = (1 << 63) - 1
INVALID_COUNT = -1
GUARD_SQL = (
    "CREATE TRIGGER record_update_guard AFTER UPDATE ON record "
    "BEGIN UPDATE meta SET count=-1; END",
    "CREATE TRIGGER record_delete_guard AFTER DELETE ON record "
    "BEGIN UPDATE meta SET count=-1; END",
    "CREATE TRIGGER record_replace_guard BEFORE INSERT ON record "
    "WHEN EXISTS (SELECT 1 FROM record WHERE id=NEW.id OR "
    "(NEW.request IS NOT NULL AND request=NEW.request)) "
    "BEGIN UPDATE meta SET count=-1; END",
)
GUARD_NAMES = frozenset(("record_update_guard", "record_delete_guard", "record_replace_guard"))


class InvalidIndex(Exception):
    pass


@functools.cache
def boot_id():
    """This boot's identity, or None where the system doesn't give a reliable one."""
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None
    return value if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", value) else None


def mount_id(path):
    """The mount holding path, or None. Reconnecting a removable drive mounts it again under a new ID, and the
    unplugged mount's page cache is gone even though Linux kept running."""
    try:
        device = path.stat().st_dev
        target = str(path.resolve())
        best = None
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as table:
            for line in table:
                fields = line.split()
                major, minor = map(int, fields[2].split(":"))
                point = fields[4].replace("\\040", " ")
                inside = target == point or target.startswith(point.rstrip("/") + "/")
                if inside and os.makedev(major, minor) == device and (best is None or len(point) > len(best[1])):
                    best = (fields[0], point)
    except (OSError, ValueError, IndexError):
        return None
    return best and best[0]


class Store:
    def __init__(self, data_dir):
        self.root = Path(data_dir).absolute()
        self.chat = self.root / "chat"
        self.cache = self.root / ".index"
        self.path = self.cache / "journal.sqlite"

    def _check_paths(self):
        if self.cache.is_symlink() or any((self.cache / name).is_symlink()
                for name in ("lock", "identity", "journal.sqlite", "journal.sqlite-wal", "journal.sqlite-shm",
                             "journal.sqlite-journal")):
            raise OSError("Unsafe journal index path")

    def _stamp(self):
        stat = self.path.stat()
        return str((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)).encode()

    def identity(self):
        """Where the unsynced index is valid: this boot and this mount of the drive; None if either is unknown."""
        boot, mount = boot_id(), mount_id(self.cache)
        return f"{boot} {mount}" if boot and mount else None

    def _adopt(self, identity):
        """Under the index lock. The index skips syncs (T23216), so after a power cut or an unplugged drive its
        metadata can survive with stale data pages that still look valid (Codex, #23360): a file built under
        another boot or mount is discarded. A separate file, so older processes keep their stamp (#23372)."""
        saved = self.cache / "identity"
        try:
            known = saved.read_text(encoding="ascii")
        except (OSError, ValueError):
            known = None
        if known != identity:
            self.discard()
            saved.write_text(identity, encoding="ascii")

    def discard(self):
        """Under the exclusive journal or index lock, with all SQLite handles closed."""
        self._check_paths()
        for suffix in ("-shm", "-wal", "-journal", ""):
            self.path.with_name(self.path.name + suffix).unlink(missing_ok=True)

    @contextmanager
    def read(self):
        """Hold this conversation's journal stable, including against a concurrent removal."""
        from agi.store import _file_lock
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _file_lock(self.root / "lock", exclusive=False), self.indexed() as rows:
            yield rows

    @contextmanager
    def indexed(self):
        """Caller holds the journal lock. Serialize WAL writers, readers and checkpoints."""
        from agi.store import _file_lock, _fold_summary, _parse_record
        self.cache.mkdir(mode=0o700, exist_ok=True)
        self._check_paths()
        with _file_lock(self.cache / "lock") as lock:
            # SQLite-consistent edits can silently remove a retry token. Only reuse the
            # exact file from our last clean close, including across process restarts.
            stamp = lock.read(256)
            identity = self.identity()
            # Crossing between unsynced and synced either way discards too: an unsynced file from before the ID
            # became unreadable is as untrustworthy as one from another boot (Codex, #23396).
            self._adopt(identity or "synced")
            if (not self.path.exists() or stamp != self._stamp()
                    or any(self.cache.glob("journal.sqlite-*"))):
                self.discard()
            for attempt in range(2):
                with ExitStack() as stack:
                    try:
                        db = stack.enter_context(closing(sqlite3.connect(self.path, timeout=0)))
                        db.execute("PRAGMA trusted_schema=OFF")
                        db.execute("PRAGMA temp_store=MEMORY")
                        db.execute("PRAGMA cache_size=-1024")
                        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                            raise InvalidIndex()
                        # Within one boot and mount a crash keeps the OS's page cache, so the disposable index
                        # needs no syncs; on a USB drive a checkpoint's sync stalled sends for up to 32 s (T23216).
                        # Without that identity nothing forces a rebuild after a power cut: keep syncing.
                        db.execute("PRAGMA synchronous=OFF" if identity else "PRAGMA synchronous=NORMAL")
                        rows = Journal(db, self.chat, _parse_record, stack)
                        with db:
                            rows.refresh(_fold_summary)
                    except (sqlite3.DatabaseError, InvalidIndex):
                        if attempt:
                            raise
                    else:
                        # Never catch an error from a caller here. In particular, never repeat a send.
                        yield rows
                        break
                self.discard()
            current = self._stamp()
            if stamp != current:
                lock.seek(0)
                lock.write(current)
                lock.truncate()


_building_lock = threading.Lock()
_building = 0


def building():
    """True while any thread of this process builds a chat index from the start, so a screen can say why the first
    open is slow (T23236). Read without the journal lock, from any thread."""
    return _building > 0


@contextmanager
def _initial_build():
    global _building
    with _building_lock:
        _building += 1
    try:
        yield
    finally:
        with _building_lock:
            _building -= 1


class Journal:
    def __init__(self, db, chat, parse, stack):
        self.db = db
        self.chat = chat
        self.parse = parse
        self.stack = stack
        self.streams = {}
        self.files = {}
        self.latest = 0
        self._board = None

    def refresh(self, fold):
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version != VERSION:
            if version:
                raise InvalidIndex()
            self.db.executescript("""
                CREATE TABLE file(day TEXT PRIMARY KEY, device INTEGER, inode INTEGER, size INTEGER,
                    modified INTEGER, changed INTEGER, offset INTEGER, lines INTEGER, prefix BLOB);
                CREATE TABLE record(id INTEGER PRIMARY KEY, day TEXT, offset INTEGER, request TEXT, sender TEXT,
                    kind TEXT, folded BLOB, answer INTEGER);
                CREATE INDEX by_answer ON record(answer) WHERE answer IS NOT NULL;
                CREATE INDEX by_sender ON record(sender);
                CREATE UNIQUE INDEX receipt ON record(request) WHERE request IS NOT NULL;
                CREATE TABLE meta(generation BLOB, last_id INTEGER, count INTEGER);
            """)
            for statement in GUARD_SQL:
                self.db.execute(statement)
            self.db.execute(f"PRAGMA user_version={VERSION}")
        elif not GUARD_NAMES <= {name for name, in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")}:
            # Databases built before these transaction-local guards cannot reveal an edit
            # made while the old stat stamp stayed the same. Rebuild once to install them.
            raise InvalidIndex()
        # Open clients may reload at different times. Scope each board snapshot to its
        # projection format so one reader cannot evict another's checkpoint every tick.
        self.db.execute("CREATE TABLE IF NOT EXISTS boards(format TEXT PRIMARY KEY, "
                        "last_id INTEGER, payload BLOB, digest BLOB)")
        try:
            generation = (self.chat / ".message-removal-generation").read_bytes()
        except FileNotFoundError:
            generation = None
        previous = self.db.execute("SELECT generation,last_id,count FROM meta").fetchone()
        if previous is None:            # a first build reads every record; a normal open stays quiet (Codex, #23222)
            with _initial_build():
                return self._read_files(fold, generation, previous)
        return self._read_files(fold, generation, previous)

    def _read_files(self, fold, generation, previous):
        stamps = {}
        for path in sorted(self.chat.glob("*.jsonl")):
            stat = path.stat()
            stamps[path.name] = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        prior = {day: tuple(values) for day, *values in self.db.execute("SELECT * FROM file")}
        if previous:
            if previous[2] == INVALID_COUNT:
                raise InvalidIndex()
            if previous[0] != generation or not prior.keys() <= stamps.keys():
                raise InvalidIndex()
            for day, old in prior.items():
                current = stamps[day]
                if old[:5] == current:
                    continue
                if current[:2] != old[:2]:
                    raise InvalidIndex()
                if current[2] <= old[2]:
                    # A repaired incomplete line can shrink the file without
                    # changing any committed bytes. Only trust a verified prefix.
                    if old[7] is None or current[2] < old[5]:
                        raise InvalidIndex()
                    with (self.chat / day).open("rb") as stream:
                        if _prefix_digest(stream, old[5]) != old[7]:
                            raise InvalidIndex()
            self.latest, count = previous[1:]
            if self.db.execute("SELECT coalesce(max(id),0) FROM record").fetchone()[0] != self.latest:
                raise InvalidIndex()
            if (sum(old[6] for old in prior.values()) != count
                    or self.db.execute("SELECT count(*) FROM record").fetchone()[0] != count):
                raise InvalidIndex()
        else:
            count = 0
        self.files = stamps
        self.revision = (self.chat, generation, tuple(stamps.items()))
        # On an initial build, feed the same verified rows to the board in bounded
        # chunks. If day order differs from ID order, replay via the sorted table.
        batch = [] if previous is None else None
        dirty = previous is None
        for day, stamp in stamps.items():
            old = prior.get(day)
            if old and stamp == old[:5]:
                continue
            dirty = True
            offset, lines = old[5:7] if old else (0, 0)
            prefix = None
            with (self.chat / day).open("rb") as stream:
                stream.seek(offset)
                for line in stream:
                    if not line.endswith(b"\n"):
                        prefix = _prefix_digest(stream, offset)
                        break
                    lines += 1
                    row = self.parse(line, f"{day}:{lines}")
                    if previous and row["id"] <= previous[1]:
                        raise InvalidIndex()
                    if batch is not None:
                        if row["id"] <= self.latest:
                            batch = self._board = None
                        else:
                            batch.append(row)
                            if len(batch) == 1024:
                                batch = self._fold_batch(fold, batch)
                    self.latest = max(self.latest, row["id"])
                    try:
                        self.db.execute("INSERT INTO record VALUES (?,?,?,?,?,?,?,?)", (
                            row["id"], day, offset, row.get("request_id"), row["sender"], row["kind"],
                            row["text"].casefold().encode(), row.get("primary_answer")))
                    except sqlite3.IntegrityError as error:
                        field = "request" if "record.request" in str(error) else "message"
                        raise ValueError(f"Invalid log record at {day}: duplicate {field} id") from None
                    offset += len(line)
                    count += 1
            self.db.execute("INSERT OR REPLACE INTO file VALUES (?,?,?,?,?,?,?,?,?)",
                            (day, *stamp, offset, lines, prefix))
        if dirty:
            self.db.execute("DELETE FROM meta")
            self.db.execute("INSERT INTO meta VALUES (?,?,?)", (generation, self.latest, count))

        if batch is not None and self._fold_batch(fold, batch) is not None:
            self._save_board(self._board)

    def _fold_batch(self, fold, batch):
        try:
            self._board = fold(self._board, batch)
        except (KeyError, ValueError):
            # A cause in a later day file can precede its effect in ID order.
            # Only a replay in that order can diagnose a malformed board.
            self._board = None
            return None
        return []

    def _row(self, entry):
        if entry is None:
            return None
        number, day, offset = entry
        if day not in self.files or not 0 <= offset < self.files[day][2]:
            raise InvalidIndex()
        if day not in self.streams:
            self.streams[day] = self.stack.enter_context((self.chat / day).open("rb"))
        stream = self.streams[day]
        stream.seek(offset)
        line = stream.readline()
        if not line.endswith(b"\n"):
            raise InvalidIndex()
        try:
            row = self.parse(line, day)
        except ValueError as error:
            raise InvalidIndex() from error
        if row["id"] != number:
            raise InvalidIndex()
        return row

    def get(self, number):
        if number > MAX_ID:
            return None
        return self._row(self.db.execute("SELECT id,day,offset FROM record WHERE id=?", (number,)).fetchone())

    def receipt(self, request):
        row = self._row(self.db.execute("SELECT id,day,offset FROM record WHERE request=?", (request,)).fetchone())
        if row is not None and row.get("request_id") != request:
            raise InvalidIndex()
        return row

    def answer(self, target):
        return self._row(self.db.execute("SELECT id,day,offset FROM record WHERE answer=? ORDER BY id LIMIT 1",
                                         (target,)).fetchone())

    def missed(self, sender, after, before):
        return [number for number, in self.db.execute(
            "SELECT id FROM record WHERE id>? AND id<? AND sender<>? ORDER BY id LIMIT 26",
            (after, before, sender))]

    def __reversed__(self):
        return map(self._row, self.db.execute("SELECT id,day,offset FROM record ORDER BY id DESC"))

    def after(self, number, limit=None):
        rows = self.db.execute("SELECT id,day,offset FROM record WHERE id>? ORDER BY id LIMIT ?",
                               (min(MAX_ID, number), -1 if limit is None else min(MAX_ID, limit)))
        return map(self._row, rows)

    def before(self, number, limit):
        """The `limit` records just older than `number`, oldest first: scrolling back a page at a time."""
        rows = self.db.execute("SELECT id,day,offset FROM record WHERE id<? ORDER BY id DESC LIMIT ?",
                               (min(MAX_ID, number), min(MAX_ID, limit)))
        return [self._row(entry) for entry in rows][::-1]

    def has_sender(self, sender):
        return self.db.execute("SELECT 1 FROM record WHERE sender=? LIMIT 1", (sender,)).fetchone() is not None

    def search(self, needle, kind, before, limit):
        last = self.latest if before is None else min(self.latest, before - 1)
        rows = self.db.execute("""SELECT id,day,offset FROM record
            WHERE id<=? AND (? IS NULL OR kind=?) AND instr(folded,?)>0 ORDER BY id DESC LIMIT ?""",
            (last, kind, kind, needle.encode(), min(MAX_ID, limit)))
        return [self._row(entry) for entry in rows][::-1]

    def find(self, query, sender, before, limit):
        last = self.latest if before is None else min(self.latest, before - 1)
        rows = self.db.execute("""SELECT id,day,offset FROM record
            WHERE id<=? AND kind IN ('msg','system') AND (? IS NULL OR sender=?)
            AND instr(folded,?)>0 ORDER BY id DESC LIMIT ?""",
            (last, sender, sender, query.casefold().encode(), min(MAX_ID, limit + 1)))
        found = [self._row(entry) for entry in rows]
        if any(query.casefold() not in row["text"].casefold() or row["kind"] not in ("msg", "system")
               or (sender is not None and row["sender"] != sender) for row in found):
            raise InvalidIndex()
        return dict(messages=found[:limit], more=len(found) > limit)

    def summary(self, fold):
        """A checkpoint can lag the index. Replay only its missing suffix in ID order."""
        if self._board is None:
            self._board = self._load_board(fold)
        return self._board

    def _load_board(self, fold):
        saved = self.db.execute("SELECT last_id,payload,digest FROM boards WHERE format=?",
                                (_BOARD_FORMAT,)).fetchone()
        old, last = None, 0
        if saved:
            number, payload, digest = saved
            if (type(number) is int and 0 <= number <= self.latest and isinstance(payload, bytes)
                    and _digest(number, payload) == digest):
                old, last = _decode(payload), number
                if last == self.latest:
                    return old
        result = fold(old, self.after(last))
        # Amortize the checkpoint over multiple sends. The log is always authoritative.
        if old is None or self.latest - last >= 128:
            with self.db:
                self._save_board(result)
        return result

    def _save_board(self, result):
        payload = _encode(result)
        self.db.execute("INSERT OR REPLACE INTO boards VALUES (?,?,?,?)",
                        (_BOARD_FORMAT, self.latest, payload, _digest(self.latest, payload)))


def _prefix_digest(stream, length):
    """Only incomplete days need a fingerprint for recognizing subsequent repairs."""
    stream.seek(0)
    digest = hashlib.sha256()
    while length:
        chunk = stream.read(min(length, 128 * 1024))
        if not chunk:
            raise InvalidIndex()
        digest.update(chunk)
        length -= len(chunk)
    return digest.digest()


def _digest(number, payload):
    # A new board projection only invalidates derived checkpoints, not the message index.
    h = hashlib.sha256(f"{_BOARD_FORMAT}:{number}".encode())
    h.update(payload)
    return h.digest()


def _encode(summary):
    packed = dict(summary, reminded=sorted(summary["reminded"]), task_helpers=list(summary["task_helpers"].items()),
                  helper_links=list(summary["helper_links"].items()))
    return json.dumps(packed, ensure_ascii=False, separators=(",", ":")).encode()


def _decode(payload):
    summary = json.loads(payload)
    summary["reminded"] = set(summary["reminded"])
    summary["task_helpers"] = {tuple(key): value for key, value in summary["task_helpers"]}
    summary["helper_links"] = {tuple(role): {int(k): v for k, v in ids.items()}
                               for role, ids in summary["helper_links"]}
    for name in ("todos", "todo_checks", "decisions", "todo_answers", "todo_pauses", "resumed_checks", "resumed_triage"):
        summary[name] = {int(key): value for key, value in summary[name].items()}
    return summary
