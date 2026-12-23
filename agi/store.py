"""Shared, durable message storage. Owner: Codex.

Chat mutations use one flock; presence and UI state have separate locks.
Complete log records are append-only except for confirmed message removal. After
an interrupted write, an incomplete suffix is preserved separately before the
next append repairs the tail. Metadata is replaced atomically.
"""

from bisect import bisect_left, bisect_right
import ctypes
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import select
import stat
import sqlite3
import struct
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from agi.journal_index import InvalidIndex, Journal, Store
from agi import addressing
from agi import room_format
from agi import png_attachment
from agi import gate_reminders
from agi import related_search
from agi import release_tags
from agi import todo
from agi import decisions
from agi import agent_registry

STATE_HOME = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state").expanduser()
DATA_DIR = Path(os.environ.get("AGI_DATA") or STATE_HOME / "agi").expanduser()
DATA_MOUNT = os.environ.get("AGI_DATA_MOUNT")
DATA_MOUNT_UUID = os.environ.get("AGI_DATA_MOUNT_UUID")
CHAT_DIR = DATA_DIR / "chat"
CURSOR_DIR = DATA_DIR / "cursors"
CHECKOUT_ROOT = Path(__file__).resolve().parents[1]

USER = "user"
USER_ALIASES = tuple(dict.fromkeys((USER, "you", "all", *(
    alias.strip().casefold() for alias in os.environ.get("AGI_USER_ALIASES", "").split(",") if alias.strip()
))))
AGENTS = ()
RETIRED = frozenset()   # registered IDs kept for history only (T22848.1)
GUARDED_SENDERS = AGENTS
SENDERS = (USER, "system", *GUARDED_SENDERS)
KINDS = ("msg", "claim", "release", "system")
_UNCHANGED_WAIT = object()
GUARD_LIMIT = 4
MAX_HANDOFF_NOTE_CHARS = 500
MAX_TASK_DOING_CHARS = 160
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
ATTACHMENT_PATH = re.compile(r"attachments/[0-9a-f]{64}\.png")
MAX_ATTACHMENTS = 4
TASK_KEY = re.compile(r"task:[1-9][0-9]*")
REMINDER_ID = re.compile(r"[0-9a-f]{32}")
MAX_REMINDER_NOTE = 500
_REMOVAL_INTENT = ".message-removal.json"
_REMOVAL_GENERATION = ".message-removal-generation"
_REMOVAL_TEMP = ".agi-remove-"
_CORE_FIELDS = {"id", "ts", "sender", "kind", "text"}
_SHARED_FIELD_NAMES = {key: key for key in _CORE_FIELDS | {"reply_to", "request_id", "attachments", "todo_hint", "todo_event"}}
_SHARED_HEADER_VALUES = {value: value for value in (*SENDERS, *KINDS)}
_PROMISE_PREFIX = re.compile(r"^(?:(?:↪ #\d+|@\w+|[-*]|\d+[.)])\s+)+")
_PROMISE = re.compile(
    r"^(?:(?:after|before|once|when|if|on the next)\b[^.?!]{1,160}?[, ]\s*)?"
    r"(?:i['’]ll|we['’]ll|i will|we will|i['’]m going to)\s+\w", re.IGNORECASE,
)
_IMMEDIATE = re.compile(r"\b(?:now|right away|in this turn)\b", re.IGNORECASE)
_QUOTED_PROSE = re.compile(r'"(?:[^"\\]|\\.)*(?:"|$)|“[^”]*(?:”|$)')
_SENTENCE_GAP = re.compile(r"(?<=[.!?])\s+")
_GUARD_NOTICE = "Agent loop guard: "
_RATE_NOTICE = "Agent rate guard: "
_PAUSE_NOTICE = "Agent pause guard: "
RATE_LIMIT = 50
RATE_WINDOW = 600
WAKE_SAMPLE_LIMIT = 20
_cache_lock = threading.RLock()
_file_cache = {}
_record_signature = None
_record_cache = []
_record_generation = None
_record_revision = object()
_summary_cache = None


def _refresh_agents():
    global AGENTS, RETIRED, GUARDED_SENDERS, SENDERS, _SHARED_HEADER_VALUES, _record_revision, _summary_cache
    names = tuple(agent_registry.load(DATA_DIR))
    RETIRED = agent_registry.retired_ids()
    if names != AGENTS:
        AGENTS = names
        GUARDED_SENDERS = names
        SENDERS = (USER, "system", *GUARDED_SENDERS)
        _SHARED_HEADER_VALUES = {value: value for value in (*SENDERS, *KINDS)}
        _record_revision = object()
        _summary_cache = None


def agent_profiles():
    """Return registered agent identities and presentation settings."""
    _refresh_agents()
    profiles = agent_registry.load(DATA_DIR)
    return {agent: dict(profile) for agent, profile in profiles.items()}


def _recorded_agent(agent, record):
    if agent in (record["sender"], record.get("handoff_to")):
        return True
    change = record.get("todo_event", {})
    payload = change.get("changes", {})
    if agent in (change.get("actor"), payload.get("owner"), payload.get("next_actor")):
        return True
    if any(agent in (event.get("owner"), event.get("recipient"), event.get("agent"))
           for key in ("todo_next", "task_helper", "task_revocation", "idle_nudge", "idle_triage", "todo_answer",
                       "schedule_turn")
           if (event := record.get(key)) is not None):
        return True
    checks = _todo_check_entries(record)
    return (any(agent in (receipt["owner"], receipt.get("recipient")) for receipt in checks)
            or any(target["owner"] == agent for target in record.get("todo_answer_targets", ())))


def configure_agent(agent, label, colour, *, provider=None, adopt_history=False):
    """Register an identity or update its display settings and provider."""
    with _locked(exclusive=True):
        path = DATA_DIR / "agents.json"
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            saved = {}
        existing = saved.get(agent, {"provider": "on-demand"})
        if existing.get("retired"):
            raise ValueError(f"{agent} is retired. Choose a new agent ID.")
        selected_provider = existing["provider"] if provider is None else provider
        if provider is not None and provider != existing["provider"] and agent in saved:
            raise ValueError(f"Agent {agent} already has a provider. Choose a new agent ID.")
        profiles = dict(saved, **{agent: dict(label=label, colour=colour, provider=selected_provider)})
        agent_registry.validate(profiles)
        # a new agent never inherits someone's messages by accident; the room owner can say it is the same author
        # (admin's move from its built-in sender to an SSH agent, T26616)
        if not adopt_history and agent not in AGENTS and (
                (CURSOR_DIR / f"{agent}.json").exists() or any(_recorded_agent(agent, record) for record in _records())):
            raise ValueError(f"{agent} already has history in this conversation. Choose a new agent ID, or "
                             f"--adopt-history if {agent} wrote it.")
        _atomic_json(path, profiles)
        _refresh_agents()
        return agent_profiles()[agent]


def active_agent(agent):
    """Refuse a retired ID for anything new: work, a session, delivery, a post (T22848.1)."""
    _refresh_agents()
    if agent in RETIRED:
        raise ValueError(f"{agent} is retired. It keeps its history but takes no new work.")


class GuardBlocked(Exception):
    """An agent message was refused by the active posting policy."""


class ClaimConflict(Exception):
    """Another sender holds an overlapping claim, or a release is invalid."""


DISK_BY_UUID = Path("/dev/disk/by-uuid")
UDEV_DATA = Path("/run/udev/data")


def _mount_has_uuid(mount, wanted):
    """Whether the filesystem at mount is the one with this UUID. A sandbox such as Codex's has no /dev/disk but
    still sees udev's database, which is where findmnt reads the UUID too (#27372, #27383)."""
    try:
        device = mount.stat().st_dev
    except OSError:
        return False
    try:
        return device == (DISK_BY_UUID / wanted).stat().st_rdev
    except OSError:
        pass
    try:
        record = (UDEV_DATA / f"b{os.major(device)}:{os.minor(device)}").read_text(errors="replace")
    except OSError:
        return False
    return any(line.strip().lower() == f"e:id_fs_uuid={wanted.lower()}" for line in record.splitlines())


def _prepare():
    if DATA_MOUNT is not None or DATA_MOUNT_UUID is not None:
        if not DATA_MOUNT or not re.fullmatch(r"[a-fA-F0-9-]+", DATA_MOUNT_UUID or ""):
            raise OSError("Set AGI_DATA_MOUNT and a valid AGI_DATA_MOUNT_UUID together")
        mount = Path(DATA_MOUNT).expanduser().resolve()
        if not DATA_DIR.resolve().is_relative_to(mount):
            raise OSError("The AGI data directory must be on the configured mount")
        if not (os.path.ismount(mount) and _mount_has_uuid(mount, DATA_MOUNT_UUID)):
            raise OSError("The configured AGI data mount is unavailable")
    agent_registry.check_format(DATA_DIR)
    room_format.check(DATA_DIR)
    for path in (DATA_DIR, CHAT_DIR, CURSOR_DIR):
        # pathlib's exist_ok check can race a directory replacement: mkdir
        # sees the old directory, but is_dir sees the gap before its successor.
        for attempt in range(3):
            try:
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
                break
            except FileExistsError:
                if attempt == 2:
                    raise


def _file_lock(path, *, exclusive=True, nonblocking=False, create=True):
    """Return an owned lock handle; closing it releases the shared/exclusive flock. A lock in the chat folder
    first checks its format: every reader and writer, the screen, MCP and the workers, takes one."""
    if os.path.abspath(path).startswith(os.path.abspath(DATA_DIR) + os.sep):
        room_format.check(DATA_DIR)
    access = os.O_RDWR if exclusive else os.O_RDONLY
    flags = access | os.O_CLOEXEC | (os.O_CREAT if create else 0)
    fd = os.open(path, flags, 0o600)
    stream = os.fdopen(fd, "r+b" if exclusive else "rb")
    try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(fd, mode | (fcntl.LOCK_NB if nonblocking else 0))
        return stream
    except BaseException:
        stream.close()
        raise


@contextmanager
def _locked(exclusive=False):
    _prepare()
    with _file_lock(DATA_DIR / "lock", exclusive=exclusive):
        _refresh_agents()
        yield


def _integer(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _request_id(value):
    if not isinstance(value, str) or REQUEST_ID.fullmatch(value) is None:
        raise ValueError("request_id must be 32 lowercase hexadecimal characters")
    return value


def _attachment_ref(ref):
    if not isinstance(ref, dict) or set(ref) != {"path", "width", "height"}:
        raise ValueError("Invalid image attachment reference")
    path = ref["path"]
    if not isinstance(path, str) or ATTACHMENT_PATH.fullmatch(path) is None:
        raise ValueError("Invalid image attachment path")
    png_attachment.check_size(ref["width"], ref["height"])
    return dict(ref)


def _attachments(refs):
    if refs is None:
        return []
    if not isinstance(refs, (list, tuple)) or len(refs) > MAX_ATTACHMENTS:
        raise ValueError(f"A message can have up to {MAX_ATTACHMENTS} image attachments")
    return [_attachment_ref(ref) for ref in refs]


def attachment_path(ref):
    """Return the absolute local path for a stored attachment reference."""
    return DATA_DIR.absolute() / _attachment_ref(ref)["path"]


def attach(source):
    """Validate a PNG and durably store it by content hash."""
    data = png_attachment.read(source)
    width, height = png_attachment.dimensions(data)
    digest = hashlib.sha256(data).hexdigest()
    ref = {"path": f"attachments/{digest}.png", "width": width, "height": height}
    path = attachment_path(ref)
    with _locked(exclusive=True):
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("Image attachment storage must use regular files")
        if path.exists():
            _check_attachment_file(ref)
            _sync_directory(path.parent)
        else:
            _atomic_write(path, data)
        _sync_directory(DATA_DIR)
    return ref


def _check_attachment_file(ref):
    path = attachment_path(ref)
    if path.parent.is_symlink():
        raise ValueError("Image attachment storage must use a local directory")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > png_attachment.MAX_BYTES:
        raise ValueError("Invalid stored image attachment file")
    with path.open("rb") as stream:
        width, height = png_attachment.header(stream.read(33))
    if (width, height) != (ref["width"], ref["height"]):
        raise ValueError("Stored image dimensions differ from its attachment reference")


def _copy_message(message):
    copied = dict(message)
    if "attachments" in copied:
        copied["attachments"] = [dict(ref) for ref in message["attachments"]]
    if "task_reminder" in copied:
        copied["task_reminder"] = dict(message["task_reminder"])
    if "task_reminder_ids" in copied:
        copied["task_reminder_ids"] = list(message["task_reminder_ids"])
    if "todo_event" in copied:
        event = copied["todo_event"]
        copied["todo_event"] = dict(event, changes=dict(event["changes"]))
    if "todo_check" in copied:
        copied["todo_check"] = dict(message["todo_check"])
        if "checks" in copied["todo_check"]:
            copied["todo_check"]["checks"] = [dict(check) for check in message["todo_check"]["checks"]]
    if "todo_pause" in copied:
        copied["todo_pause"] = dict(message["todo_pause"])
        if "todo_ids" in copied["todo_pause"]:
            copied["todo_pause"]["todo_ids"] = list(message["todo_pause"]["todo_ids"])
    if "idle_nudge" in copied:
        copied["idle_nudge"] = dict(message["idle_nudge"])
    if "idle_triage" in copied:
        copied["idle_triage"] = dict(message["idle_triage"])
    if "schedule_turn" in copied:
        copied["schedule_turn"] = dict(message["schedule_turn"])
    if "todo_answer_targets" in copied:
        copied["todo_answer_targets"] = [dict(target) for target in message["todo_answer_targets"]]
    if "todo_answer" in copied:
        copied["todo_answer"] = dict(message["todo_answer"])
    if "task_helper" in copied:
        copied["task_helper"] = dict(message["task_helper"])
    if "task_revocation" in copied:
        copied["task_revocation"] = dict(message["task_revocation"])
    if "todo_next" in copied:
        copied["todo_next"] = dict(message["todo_next"])
    if "deferred_todos" in copied:
        copied["deferred_todos"] = list(message["deferred_todos"])
    if "decision_closure" in copied:
        copied["decision_closure"] = dict(copied["decision_closure"])
    if "decision_reopen" in copied:
        copied["decision_reopen"] = dict(copied["decision_reopen"])
    if "decision_prompt" in copied:
        prompt = copied["decision_prompt"]
        copied["decision_prompt"] = dict(prompt, choices=list(prompt["choices"]))
    return copied


def delivery_message(message, *, compact=False):
    """Present the record with local absolute paths for the receiving agent."""
    images = [dict(ref, path=str(attachment_path(ref))) for ref in message.get("attachments", ())]
    if compact:
        row = [message[key] for key in ("id", "sender", "kind", "text")]
        if images:
            row.append(images)
        return row
    return dict(message, attachments=images) if images else message


# Small journals already fit the in-process cache. Avoid a database open for every poll there.
_INDEX_BYTES = 1024 * 1024
_UNAVAILABLE = object()


def _indexed(query):
    """Run a read under the caller's journal lock. Keep all durable mutations outside this fallback."""
    if (CHAT_DIR / _REMOVAL_INTENT).exists():
        return _UNAVAILABLE
    if sum(path.stat().st_size for path in CHAT_DIR.glob("*.jsonl")) < _INDEX_BYTES:
        return _UNAVAILABLE
    try:
        with Store(DATA_DIR).indexed() as rows:
            return query(rows)
    except (InvalidIndex, sqlite3.Error, OSError, OverflowError, UnicodeError):
        return _UNAVAILABLE


def _records():
    """Read with a lock held. Ignore only an unterminated final record."""
    with _cache_lock:
        return _cached_records()


def _journal_stamp(path, now_ns):
    st = path.stat()
    # Two writes in one filesystem clock tick can leave even ctime unchanged.
    # Check content while the timestamp is fresh. Dropping the digest forces
    # one final read in case the last write was just before the window closed.
    digest = None
    if now_ns - st.st_ctime_ns < 2_000_000_000:
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").digest()
    return (str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, digest)


def _cached_records():
    global _record_signature, _record_cache, _record_generation, _record_revision
    try:
        with (CHAT_DIR / _REMOVAL_GENERATION).open("rb") as marker:
            generation = marker.read(33)
    except FileNotFoundError:
        generation = None
    # A removed day's inode can be reused by the receipt write or a later
    # removal before another process reads. Its old append offsets are invalid.
    same_generation = generation == _record_generation
    paths = sorted(CHAT_DIR.glob("*.jsonl"))
    now_ns = time.time_ns()
    signature = tuple(_journal_stamp(path, now_ns) for path in paths)
    if same_generation and signature == _record_signature:
        return _record_cache
    messages = []
    seen, requests = set(), set()
    next_cache = {}
    for path, stamp in zip(paths, signature):
        previous = _file_cache.get(str(path)) if same_generation else None
        # App writes only append. A changed inode, truncation or same-size edit
        # requires a full reread; an incomplete line is retried from its start.
        incremental = (previous is not None and previous[0][1:3] == stamp[1:3]
                       and stamp[3] > previous[0][3])
        if previous is not None and previous[0] == stamp:
            records, offset, line_number = previous[1:]
        else:
            records = list(previous[1]) if incremental else []
            offset = previous[2] if incremental else 0
            line_number = previous[3] if incremental else 0
            records, offset, line_number = _read_file(path, records, offset, line_number)
        next_cache[str(path)] = (stamp, records, offset, line_number)
        for message in records:
            if message["id"] in seen:
                raise ValueError(f"Invalid log record at {path.name}: duplicate message id")
            seen.add(message["id"])
            request = message.get("request_id")
            if request is not None:
                if request in requests:
                    raise ValueError(f"Invalid log record at {path.name}: duplicate request id")
                requests.add(request)
        messages.extend(records)
    messages.sort(key=lambda message: message["id"])
    _file_cache.clear()
    _file_cache.update(next_cache)
    _record_signature, _record_cache, _record_generation = signature, messages, generation
    _record_revision = object()
    return messages


def _read_file(path, messages, offset, line_number):
    with path.open("rb") as stream:
        stream.seek(offset)
        for line in stream:
            if not line.endswith(b"\n"):
                break
            line_number += 1
            record = _parse_record(line, f"{path.name}:{line_number}")
            # The cache keeps these dicts across reads. Share the common schema strings across records
            # without retaining user text, unknown fields or timestamps in a separate string pool.
            record["sender"] = _SHARED_HEADER_VALUES.get(record["sender"], record["sender"])
            record["kind"] = _SHARED_HEADER_VALUES[record["kind"]]
            messages.append({_SHARED_FIELD_NAMES.get(key, key): value for key, value in record.items()})
            offset += len(line)
    return messages, offset, line_number


def _finite_nonnegative_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _removed_text(reply_to):
    return "(removed)" if reply_to is None else f"↪ #{reply_to} (removed)"


def _removal_text(number):
    return f"Message #{number} removed."


def _pause_label(value):
    if (not isinstance(value, str) or not value.strip() or not value.strip().isprintable()
            or len(value.strip()) > todo.TEXT_LIMITS["project"]):
        raise ValueError("Give the project or lane a single-line name")
    return value.strip()


def _validate_todo_pause(event, message_id):
    if not isinstance(event, dict):
        raise ValueError("Invalid to-do hold")
    fields = event.keys()
    if fields == {"resume"}:
        number = event["resume"]
        todo.positive_id(number, "Hold ID")
        if number >= message_id:
            raise ValueError("The hold must precede its release")
        return
    if fields not in ({"project", "reason"}, {"lane", "todo_ids", "reason"}, {"all", "reason"}):
        raise ValueError("A hold needs a project, a named lane with explicit IDs, or all to-dos")
    if "all" in event:
        if event["all"] is not True:
            raise ValueError("Invalid to-do hold")
    elif _pause_label(label := event.get("project", event.get("lane"))) != label:
        raise ValueError("Invalid to-do hold name")
    reason = event["reason"]
    if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REMINDER_NOTE:
        raise ValueError("Give a hold reason of up to 500 characters")
    if "todo_ids" in event:
        ids = event["todo_ids"]
        if (not isinstance(ids, list) or not ids or any(type(number) is not int or not 0 < number < message_id for number in ids)
                or ids != sorted(set(ids))):
            raise ValueError("Give distinct earlier to-do IDs for the lane")


def _todo_check_entries(record):
    check = record.get("todo_check")
    return () if check is None else check.get("checks", (check,))


def _check_notice_prefix(check, message_id):
    if isinstance(check, dict) and "checks" in check:
        receipts = check["checks"]
        if (check.keys() != {"recipient", "checks"} or not todo.historical_agent(check["recipient"])
                or not isinstance(receipts, list) or not receipts):
            raise ValueError("Invalid resumed to-do checks")
        for receipt in receipts:
            todo.validate_check(receipt, message_id)
        if (len({receipt["id"] for receipt in receipts}) != len(receipts)
                or any(receipt.get("recipient", receipt["owner"]) != check["recipient"] for receipt in receipts)):
            raise ValueError("A resume digest needs distinct checks for one recipient")
        return _resume_digest_header(check["recipient"], len(receipts))
    todo.validate_check(check, message_id)
    return f"@{check.get('recipient', check['owner'])} T{check['id']} is due.\n"


def _resume_digest_header(recipient, count):
    label = "to-do check is" if count == 1 else "to-do checks are"
    return f"@{recipient} {count} {label} due after resume.\n"


def _historical_sender(sender):
    return sender in (USER, "system") or agent_registry.valid_id(sender)


def _parse_record(line, location):
    try:
        message = json.loads(line)
        if (not isinstance(message, dict) or type(message.get("id")) is not int
                or message["id"] < 1 or not _historical_sender(message.get("sender"))
                or message.get("kind") not in KINDS
                or not isinstance(message.get("ts"), str)
                or not isinstance(message.get("text"), str)):
            raise ValueError("invalid message fields")
        if "removed" in message:
            allowed = _CORE_FIELDS | {"removed", "reply_to", "primary_answer", "request_id"}
            if (message["removed"] is not True or message["kind"] != "msg" or message["sender"] == "system"
                    or message.keys() - allowed or message["text"] != _removed_text(message.get("reply_to"))):
                raise ValueError("Invalid removed message")
        if "removal_of" in message:
            number = message["removal_of"]
            if (message.keys() != _CORE_FIELDS | {"removal_of"}
                    or message["sender"] != "system" or message["kind"] != "system"
                    or type(number) is not int or not 0 < number < message["id"]
                    or message["text"] != _removal_text(number)):
                raise ValueError("Invalid message removal receipt")

        if "reply_to" in message:
            target_id = message["reply_to"]
            if (message["kind"] != "msg" or message["sender"] == "system"
                    or type(target_id) is not int or not 0 < target_id < message["id"]
                    or target_id != addressing.reply_id(message["text"])):
                raise ValueError("Invalid reply target")
        if "decision_answer_to" in message:
            question_id = message["decision_answer_to"]
            if (message["sender"] != USER or message["kind"] != "msg"
                    or type(question_id) is not int or not 0 < question_id < message["id"]
                    or question_id == message.get("reply_to") or message.get("attachments")
                    or not decisions.bare_choices(addressing.REPLY_PREFIX.sub("", message["text"], count=1))):
                raise ValueError("Invalid implicit decision answer")
        if "primary_answer" in message:
            todo.positive_id(message["primary_answer"], "Primary answer target")
            if (not agent_registry.valid_id(message["sender"]) or message.get("reply_to") != message["primary_answer"]):
                raise ValueError("A primary answer must be an agent reply to its request")
        if "request_id" in message:
            _request_id(message["request_id"])
            if message["kind"] != "msg" or message["sender"] == "system":
                raise ValueError("request_id is only valid for agent messages")
        if "attachments" in message:
            if message["kind"] != "msg" or message["sender"] == "system" or not _attachments(message["attachments"]):
                raise ValueError("Only user and agent messages can have attachments.")
        if "done" in message:
            if (message.get("done") is not True or message["kind"] != "release"
                    or not agent_registry.valid_id(message["sender"]) or not TASK_KEY.fullmatch(message["text"])):
                raise ValueError("Completion requires an agent task release")
            if "result" in message and (not isinstance(message["result"], str) or not message["result"].strip()):
                raise ValueError("Task result must contain text")
        if "result" in message or "check" in message or "skills" in message:
            if (message["kind"] != "release" or not agent_registry.valid_id(message["sender"])
                    or not TASK_KEY.fullmatch(message["text"])):
                raise ValueError("Evidence requires an agent task release")
            _task_evidence(message.get("result"), message.get("check"), message.get("skills"))
        if "note" in message:
            if (message["kind"] != "release" or not agent_registry.valid_id(message["sender"])
                    or not TASK_KEY.fullmatch(message["text"]) or "done" in message
                    or not isinstance(message["note"], str) or not message["note"].strip()
                    or len(message["note"]) > MAX_HANDOFF_NOTE_CHARS):
                raise ValueError("Handoff note requires an agent task release and must contain text")
        if "doing" in message:
            if (message["kind"] != "claim" or not agent_registry.valid_id(message["sender"])
                    or not TASK_KEY.fullmatch(message["text"])):
                raise ValueError("Current action requires an agent task claim")
            _task_doing(message["doing"])
        if "task_name" in message:
            if (message["kind"] != "claim" or not agent_registry.valid_id(message["sender"])
                    or not TASK_KEY.fullmatch(message["text"]) or message.get("doing_update")
                    or todo.short_name(message["task_name"]) != message["task_name"]):
                raise ValueError("A task name requires an agent task claim")
        if "until_done" in message:
            if (message["kind"] != "claim" or not agent_registry.valid_id(message["sender"])
                    or not TASK_KEY.fullmatch(message["text"]) or message.get("doing_update")):
                raise ValueError("An until-done project requires an agent task claim")
            _until_done_project(message["until_done"])
        if "doing_update" in message and (message["doing_update"] is not True or "doing" not in message):
            raise ValueError("An action update requires current action text")
        if "task_revocation" in message:
            event = message["task_revocation"]
            if (message["sender"] != "system" or message["kind"] != "system"
                    or not isinstance(event, dict) or set(event) != {"task_id", "claim_id", "owner"}
                    or not agent_registry.valid_id(event["owner"])
                    or type(event["task_id"]) is not int or type(event["claim_id"]) is not int
                    or not 0 < event["task_id"] < event["claim_id"] < message["id"]):
                raise ValueError("Invalid user task claim release")
        if "handoff_to" in message:
            target = message["handoff_to"]
            if (message["kind"] != "release" or not agent_registry.valid_id(message["sender"])
                    or not TASK_KEY.fullmatch(message["text"]) or "done" in message
                    or not agent_registry.valid_id(target) or target == message["sender"]):
                raise ValueError("Named handoff requires an open task release to the other agent")
        if "deferred_todos" in message:
            items = message["deferred_todos"]
            if (message["kind"] != "release" or not agent_registry.valid_id(message["sender"])
                    or not TASK_KEY.fullmatch(message["text"]) or "done" in message or "handoff_to" in message
                    or not isinstance(items, list) or not items
                    or any(type(item) is not int or not 0 < item < message["id"] for item in items)
                    or len(set(items)) != len(items)):
                raise ValueError("Deferral requires an open task release linked to distinct earlier to-dos")
        if "task_reminder" in message:
            event = message["task_reminder"]
            if (message["sender"] != "system" or message["kind"] != "system"
                    or not isinstance(event, dict)
                    or not isinstance(event.get("id"), str)
                    or REMINDER_ID.fullmatch(event["id"]) is None
                    or type(event.get("task_id")) is not int or event["task_id"] < 1
                    or event.get("state") not in ("scheduled", "cancelled")):
                raise ValueError("Invalid task reminder event")
            trigger = event.get("trigger", "time")  # old timer records remain valid
            if trigger not in ("time", "gate"):
                raise ValueError("Invalid task reminder trigger")
            common = {"id", "task_id", "state", "note", "trigger"}
            if trigger == "time":
                allowed = common | {"due_at"}
            else:
                allowed = common | {"project", "commit"}
                try:
                    gate_reminders.validate_target_format(event.get("project"), event.get("commit"))
                except ValueError as error:
                    raise ValueError("Invalid gate task reminder target") from error
            if set(event) - allowed:
                raise ValueError("Invalid task reminder fields")
            if event["state"] == "scheduled":
                if trigger == "time" and not _finite_nonnegative_number(event.get("due_at")):
                    raise ValueError("Invalid scheduled task reminder")
                if trigger == "gate" and ("due_at" in event or not event.get("project") or not event.get("commit")):
                    raise ValueError("Invalid scheduled gate reminder")
                if "note" in event and (not isinstance(event["note"], str) or not event["note"].strip()
                                         or len(event["note"]) > MAX_REMINDER_NOTE):
                    raise ValueError("Invalid task reminder note")
            else:
                if trigger == "time" and "due_at" in event and not _finite_nonnegative_number(event["due_at"]):
                    raise ValueError("Invalid cancelled task reminder time")
                if trigger == "gate" and ("due_at" in event or not event.get("project") or not event.get("commit")):
                    raise ValueError("Invalid cancelled gate reminder")
                if "note" in event and (not isinstance(event["note"], str) or not event["note"].strip()
                                         or len(event["note"]) > MAX_REMINDER_NOTE):
                    raise ValueError("Invalid cancelled task reminder note")
        if "task_reminder_ids" in message:
            ids = message["task_reminder_ids"]
            if (message["sender"] != "system" or message["kind"] != "msg"
                    or not isinstance(ids, list) or not ids
                    or any(not isinstance(value, str) or REMINDER_ID.fullmatch(value) is None for value in ids)
                    or len(set(ids)) != len(ids)):
                raise ValueError("Invalid task reminder delivery")
        if "todo_event" in message:
            event = message["todo_event"]
            todo.validate_event(event, historical=True)
            if message["kind"] != "system" or message["sender"] != "system":
                raise ValueError("To-do events require a system record")
            asked_id = event["changes"].get("asked_id")
            if asked_id is not None and asked_id >= message["id"]:
                raise ValueError("To-do question must precede its record")
            if event["id"] is None:
                source_id = event["changes"]["source_id"]
                if source_id is not None and source_id >= message["id"]:
                    raise ValueError("To-do source must precede its record")
            elif not event["id"] <= event["revision"] < message["id"]:
                raise ValueError("To-do revision must precede its record")
            if any(ref >= message["id"] for ref in todo.event_refs(event)):
                raise ValueError("A to-do item's linked message must precede its record")
        if "todo_name" in message:
            event = message.get("todo_event")
            name = message["todo_name"]
            if event is None or "result" in event["changes"] or todo.short_name(name) != name:
                raise ValueError("A name belongs to an open to-do change")
        if "todo_wait" in message:
            event = message.get("todo_event")
            if event is None or "result" in event["changes"]:
                raise ValueError("A to-do prerequisite belongs to an open to-do change")
            if message["todo_wait"] is not None:
                todo.wait_target(message["todo_wait"])
                if event["changes"].get("next_actor", True) is not None:
                    raise ValueError("A waiting to-do cannot have a next actor")
        if "todo_ready" in message:
            event = message.get("todo_event")
            if (message["todo_ready"] is not True or event is None or event["id"] is None
                    or "todo_wait" in message or event["changes"] != {"next_actor": event["actor"]}):
                raise ValueError("Invalid to-do readiness record")
            if not message["text"].startswith(f"@{event['actor']} T{event['id']} is ready.\n"):
                raise ValueError("To-do readiness requires a notice to its owner")
        if "todo_check" in message:
            prefix = _check_notice_prefix(message["todo_check"], message["id"])
            if (message["sender"] != "system" or message["kind"] != "msg"
                    or "task_reminder_ids" in message
                    or not message["text"].startswith(prefix)):
                raise ValueError("Timed to-do checks require a notice to their recipient")
        if "todo_pause" in message:
            if (message.keys() != _CORE_FIELDS | {"todo_pause"} or message["sender"] != "system"
                    or message["kind"] != "system" or datetime.fromisoformat(message["ts"]).tzinfo is None):
                raise ValueError("To-do hold changes require a dated system record")
            _validate_todo_pause(message["todo_pause"], message["id"])
        if "todo_answer_targets" in message:
            targets = message["todo_answer_targets"]
            if (message["kind"] != "msg" or message["sender"] != USER
                    or not {"reply_to", "decision_answer_to"}.intersection(message)
                    or not isinstance(targets, list) or not targets):
                raise ValueError("To-do answer targets require a user reply")
            for target in targets:
                todo.validate_answer_target(target, message["id"])
        if "todo_answer" in message:
            cue = message["todo_answer"]
            if (message["kind"] != "msg" or message["sender"] != "system"
                    or not isinstance(cue, dict) or cue.keys() != {"id", "revision", "owner", "answer"}):
                raise ValueError("To-do answer cues require a system message")
            todo.positive_id(cue["answer"], "To-do answer ID")
            if cue["answer"] >= message["id"]:
                raise ValueError("The answer must precede its cue")
            todo.validate_answer_target({key: value for key, value in cue.items() if key != "answer"}, cue["answer"])
        if "idle_nudge" in message:
            receipt = message["idle_nudge"]
            if (message["kind"] != "msg" or message["sender"] != "system"
                    or not isinstance(receipt, dict)
                    or receipt.keys() not in ({"owner", "todo_id", "selection"}, {"owner", "todo_id", "todo_revision"})
                    or not agent_registry.valid_id(receipt["owner"])):
                raise ValueError("Invalid idle nudge")
            explicit = "selection" in receipt
            basis = "selection" if explicit else "todo_revision"
            for key in ("todo_id", basis):
                todo.positive_id(receipt[key], f"Idle nudge {key}")
            word = "next" if explicit else "ready"
            if (not receipt["todo_id"] <= receipt[basis] < message["id"]
                    or (explicit and receipt["todo_id"] == receipt[basis])
                    or not message["text"].startswith(f"@{receipt['owner']} T{receipt['todo_id']} is {word}.\n")):
                raise ValueError("Idle nudge must identify earlier work")
        if "schedule_turn" in message:             # a scheduled job's turn (agi/schedules.py, T23684)
            receipt = message["schedule_turn"]
            if (message["kind"] != "msg" or message["sender"] != "system"
                    or not isinstance(receipt, dict)
                    or receipt.keys() - {"required_reply"} != {"schedule", "owner", "start"}
                    or receipt.get("required_reply", True) is not True
                    or not agent_registry.valid_id(receipt["owner"])
                    or not isinstance(receipt["schedule"], str) or not receipt["schedule"].strip()
                    or ":" in receipt["schedule"] or not receipt["schedule"].isprintable()
                    or type(receipt["start"]) is not int or receipt["start"] < 0
                    or not message["text"].startswith(f"@{receipt['owner']} {receipt['schedule']}: ")):
                raise ValueError("Invalid scheduled turn")
        if "idle_triage" in message:
            receipt = message["idle_triage"]
            if (message["kind"] != "msg" or message["sender"] != "system" or "idle_nudge" in message
                    or not isinstance(receipt, dict) or receipt.keys() != {"owner", "through"}
                    or not agent_registry.valid_id(receipt["owner"])):
                raise ValueError("Invalid idle triage reminder")
            revision = receipt["through"]
            todo.positive_id(revision, "Idle triage revision")
            if (revision >= message["id"]
                    or not message["text"].startswith(f"@{receipt['owner']} The ready list is empty.\n")):
                raise ValueError("Idle triage reminder must identify earlier work")
        if "todo_next" in message:
            if message["kind"] != "system" or message["sender"] != "system":
                raise ValueError("Next to-do changes require a system record")
            event = message["todo_next"]
            todo.validate_next(event, historical=True)
            if event["todo_id"] is not None and event["todo_id"] >= message["id"]:
                raise ValueError("Next to-do must precede its selection record")
        if "task_helper" in message:
            event = message["task_helper"]
            if (message["kind"] != "system" or message["sender"] != "system"
                    or not isinstance(event, dict) or set(event) != {"task_id", "agent", "action", "todo_id"}
                    or not agent_registry.valid_id(event["agent"]) or event["action"] not in ("join", "leave")):
                raise ValueError("Invalid task helper record")
            if type(event["task_id"]) is not int or not 0 < event["task_id"] < message["id"]:
                raise ValueError("Helper task ID must precede its record")
            item_id = event["todo_id"]
            if item_id is not None and (event["action"] == "leave" or type(item_id) is not int
                                        or not 0 < item_id < message["id"]):
                raise ValueError("Invalid helper to-do ID")
        if "decision_closure" in message:
            if (message.keys() != _CORE_FIELDS | {"decision_closure"} or message["kind"] != "system"
                    or message["sender"] != "system"):
                raise ValueError("Closing a question requires a system record")
            decisions.validate_closure(message["decision_closure"], message["id"])
        if "decision_reopen" in message:
            if (message.keys() != _CORE_FIELDS | {"decision_reopen"} or message["kind"] != "system"
                    or message["sender"] != "system"):
                raise ValueError("Reopening a question requires a system record")
            decisions.validate_reopen(message["decision_reopen"], message["id"])
        if "decision_prompt" in message:
            if message["kind"] != "msg" or not agent_registry.valid_id(message["sender"]):
                raise ValueError("A decision question must be an agent message")
            decisions.validate_prompt(message["decision_prompt"])
        return message
    except (ValueError, UnicodeError) as error:
        raise ValueError(f"Invalid log record at {location}: {error}") from error


def _file_tail(path, limit):
    chunks, newlines = [], 0
    with path.open("rb") as stream:
        position = stream.seek(0, os.SEEK_END)
        while position and newlines <= limit:
            start = max(0, position - 8192)
            stream.seek(start)
            chunk = stream.read(position - start)
            chunks.append(chunk)
            newlines += chunk.count(b"\n")
            position = start
    # The final split element is either empty or an uncommitted suffix.
    lines = b"".join(reversed(chunks)).split(b"\n")[:-1][-limit:]
    rows = [_parse_record(line, f"{path.name}:tail") for line in lines]
    if any(a["id"] >= b["id"] for a, b in zip(rows, rows[1:])):
        raise ValueError(f"Invalid log record at {path.name}: tail ids must increase")
    return rows


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _atomic_output(path, prefix=".agi-"):
    fd, name = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync_directory(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _atomic_write(path, data):
    with _atomic_output(path) as stream:
        stream.write(data)


def _atomic_json(path, value):
    _atomic_write(path, (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8"))


def _splice_day(path, index, data, *, replace_id=None):
    """Insert at a committed line boundary, optionally replacing that line."""
    with path.open("rb") as source, _atomic_output(path, _REMOVAL_TEMP) as output:
        for _ in range(index):
            output.write(source.readline())
        if replace_id is not None:
            line = source.readline()
            if not line.endswith(b"\n") or json.loads(line)["id"] != replace_id:
                raise ValueError("Removal target changed")
        output.write(data)
        shutil.copyfileobj(source, output)


def _repair_tails():
    # A newline is the record's commit marker. Never alter committed records.
    for path in CHAT_DIR.glob("*.jsonl"):
        with path.open("r+b") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            if not size:
                continue
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) == b"\n":
                continue
            # Find the previous newline without loading the entire daily file.
            position = size
            boundary = 0
            while position:
                start = max(0, position - 8192)
                stream.seek(start)
                chunk = stream.read(position - start)
                newline = chunk.rfind(b"\n")
                if newline >= 0:
                    boundary = start + newline + 1
                    break
                position = start
            stream.seek(boundary)
            suffix = stream.read()
            recovery = DATA_DIR / "recovery"
            recovery.mkdir(exist_ok=True, mode=0o700)
            _sync_directory(DATA_DIR)
            name = recovery / f"{path.name}.{time.time_ns()}.partial"
            _atomic_write(name, suffix)
            stream.truncate(boundary)
            stream.flush()
            os.fsync(stream.fileno())


def _summary(messages):
    """Reuse derived state; fold only appended records when the prefix survives."""
    global _summary_cache
    if isinstance(messages, Journal):
        return messages.summary(_fold_summary)
    with _cache_lock:
        if _summary_cache is not None and _summary_cache[0] is messages:
            return _summary_cache[1]
        previous = _summary_cache
        incremental = (previous is not None and len(messages) >= len(previous[0])
                       and all(a is b for a, b in zip(messages, previous[0])))
        result = (_fold_summary(previous[1], messages[len(previous[0]):]) if incremental
                  else _fold_summary(None, messages))
        _summary_cache = (messages, result)
        return result


def _fold_summary(old, tail):
    """Apply the same events to a fresh journal, an in-memory prefix or a verified checkpoint."""
    if old is not None:
        result = dict(old, claims=dict(old["claims"]), tasks=dict(old["tasks"]), times=list(old["times"]),
                      rate_notices=list(old["rate_notices"]), reminders=dict(old["reminders"]),
                      reminded=set(old["reminded"]), todos=dict(old["todos"]), todo_checks=dict(old["todo_checks"]),
                      task_helpers=dict(old["task_helpers"]), task_actions=dict(old["task_actions"]),
                      next_todos=dict(old["next_todos"]), decisions=dict(old["decisions"]),
                      todo_answers=dict(old["todo_answers"]), task_names=dict(old["task_names"]),
                      todo_pauses=dict(old["todo_pauses"]), resumed_checks=dict(old["resumed_checks"]),
                      resumed_triage=dict(old["resumed_triage"]),
                      helper_links={role: dict(ids) for role, ids in old["helper_links"].items()})
    else:
        result = {"streak": 0, "noticed": False, "claims": {}, "tasks": {},
                  "times": [], "rate_notices": [], "reminders": {}, "reminded": set(), "todos": {},
                  "todo_checks": {}, "task_helpers": {}, "task_actions": {}, "next_todos": {}, "decisions": {},
                  "todo_answers": {}, "task_names": {}, "todo_pauses": {}, "resumed_checks": {}, "resumed_triage": {},
                  "helper_links": {}}
    now = time.time()
    helpers = result["task_helpers"]
    helper_links = result["helper_links"]
    actions = result["task_actions"]
    next_todos = result["next_todos"]
    items = result["todos"]
    todo_checks = result["todo_checks"]
    todo_answers = result["todo_answers"]
    resumed_checks = result["resumed_checks"]
    for message in tail:
        sender, kind, text = message["sender"], message["kind"], message["text"]
        reminder = message.get("task_reminder")
        if reminder is not None:
            result["reminders"][reminder["id"]] = dict(reminder, event_id=message["id"],
                                                          event_ts=message["ts"])
        result["reminded"].update(message.get("task_reminder_ids", ()))
        if "todo_event" in message:
            prior_due = items.get(message["todo_event"]["id"], {}).get("due_at")
            item = todo.apply_event(items, message)
            todo_answers.pop(item["id"], None)
            result["resumed_triage"].pop(item["id"], None)
            if "item_move" in message["todo_event"]["changes"]:
                todo_answers.pop(message["todo_event"]["changes"]["item_move"]["to"], None)
            if item["due_at"] is None or item["result"] is not None:
                todo_checks.pop(item["id"], None)
                resumed_checks.pop(item["id"], None)
            elif item["due_at"] != prior_due:
                todo_checks[item["id"]] = item["revision"]
                resumed_checks.pop(item["id"], None)
            for owner, choice in tuple(next_todos.items()):
                if choice == item["id"] and (owner != item["owner"] or item["result"] is not None):
                    del next_todos[owner]
            if item["result"] is not None:
                _finish_deferred_tasks(result, item, message)
        if "todo_pause" in message:
            _apply_todo_pause(result, message)
        for check in _todo_check_entries(message):
            item_id = check["id"]
            schedule_revision = todo_checks.get(item_id)
            if schedule_revision is None or check != todo.check_receipt(items[item_id], schedule_revision):
                raise ValueError(f"Invalid timed check for T{item_id}")
            if "checks" in message["todo_check"] and resumed_checks.get(item_id) != schedule_revision:
                raise ValueError(f"Timed check for T{item_id} was not released from a hold")
            del todo_checks[item_id]
            resumed_checks.pop(item_id, None)
        for target in message.get("todo_answer_targets", ()):
            item = items.get(target["id"])
            if (item is not None and item["revision"] == target["revision"]
                    and any(todo.is_answer_to(item, message[key])
                            for key in ("reply_to", "decision_answer_to") if key in message)
                    and item["owner"] == target["owner"]):
                todo_answers[item["id"]] = dict(target, answer=message["id"])
        if (cue := message.get("todo_answer")) is not None and todo_answers.get(cue["id"]) == cue:
            del todo_answers[cue["id"]]
        selection = message.get("todo_next")
        if selection is not None:
            if selection["todo_id"] is None:
                next_todos.pop(selection["owner"], None)
            else:
                next_todos[selection["owner"]] = selection["todo_id"]
        helper = message.get("task_helper")
        if helper is not None:
            role = (helper["task_id"], helper["agent"])
            if helper["action"] == "join":
                helpers[role] = message
                if helper["todo_id"] is not None:
                    # Keep the original receipt for a repeated join, even after another link.
                    helper_links.setdefault(role, {})[helper["todo_id"]] = message["id"]
            else:
                helpers.pop(role, None)      # leaving ends the role, not the record of work tracked here
        if "decision_prompt" in message:
            result["decisions"][message["id"]] = dict(message["decision_prompt"], question_id=message["id"],
                                                      selections={}, review_answer_id=None, clarification_id=None,
                                                      asker=sender, revision=message["id"], closure=None)
        if "decision_closure" in message:
            event = message["decision_closure"]
            number = event["question_id"]
            question = result["decisions"].get(number)
            if question is not None:  # removing the question also removes its projection
                if event["actor"] not in (USER, question["asker"]) or question["closure"] is not None:
                    raise ValueError("Invalid decision closure")
                closure = dict(id=message["id"], actor=event["actor"], reason=event["reason"],
                               reference_id=event["reference_id"])
                result["decisions"][number] = dict(question, revision=message["id"], closure=closure)
        if "decision_reopen" in message:
            event = message["decision_reopen"]
            number = event["question_id"]
            question = result["decisions"].get(number)
            if question is not None:
                has_missing = any(code[:-1] not in question["selections"] for code in question["choices"])
                if (event["actor"] != question["asker"] or question["closure"] is not None
                        or question["review_answer_id"] != event["review_answer_id"] or not has_missing):
                    raise ValueError("Invalid decision reopen")
                result["decisions"][number] = dict(question, revision=message["id"], review_answer_id=None,
                                                   clarification_id=event["clarification_id"])
        if kind == "msg" and sender == USER:
            result["streak"], result["noticed"] = 0, False
            question_id = message.get("decision_answer_to") or message.get("reply_to") or addressing.reply_id(text)
            question = result["decisions"].get(question_id)
            if question is not None and not message.get("removed"):
                body = addressing.REPLY_PREFIX.sub("", text, count=1)
                result["decisions"][question_id] = decisions.apply_reply(question, body, message["id"])
        elif kind == "msg" and sender != "system":
            result["streak"] += 1
            result["times"].append(_timestamp(message, now))
        elif kind == "system" and sender == "system":
            if text.startswith(_GUARD_NOTICE):
                result["noticed"] = True
            elif text.startswith(_RATE_NOTICE):
                result["rate_notices"].append(_timestamp(message, 0))
        if (revoked := message.get("task_revocation")) is not None:
            key = f"task:{revoked['task_id']}"
            prior = result["tasks"].get(key, {})
            if (prior.get("id") != revoked["claim_id"]
                    or result["claims"].get(key) != revoked["owner"]):
                raise ValueError(f"Task claim changed before release: {key}")
            del result["claims"][key]
            actions.pop(key, None)
            result["tasks"][key] = dict(message, kind="release", text=key)
        elif kind in ("claim", "release"):
            claims, tasks = result["claims"], result["tasks"]
            task = TASK_KEY.fullmatch(text) is not None
            if message.get("doing_update"):
                if claims.get(text) == sender:
                    actions[text] = message
                continue
            if kind == "claim":
                if task and tasks.get(text, {}).get("done"):
                    continue
                claims[text] = sender
            elif claims.get(text) == sender:
                del claims[text]
            else:
                continue
            if task:
                tasks[text] = message
                if "task_name" in message:
                    result["task_names"][text] = message["task_name"]
                if "doing" in message:
                    actions[text] = message
                else:
                    actions.pop(text, None)
                task_id = int(text[5:])
                _refresh_following_todos(result, task_id, message)
                if message.get("done"):
                    _clear_task_helpers(helpers, task_id, helper_links)
                elif kind == "claim":
                    helpers.pop((task_id, sender), None)
    result["times"].sort()
    result["rate_notices"].sort()
    return result


def _hold_matches(hold, item):
    if "all" in hold:
        return True                     # to-dos added while it lasts too
    if "project" in hold:
        return item["project"].strip().casefold() == hold["project"].casefold()
    return item["id"] in hold["todo_ids"]


def _todo_held(item, summary):
    return any(_hold_matches(record["todo_pause"], item) for record in summary["todo_pauses"].values())


def _apply_todo_pause(summary, message):
    event = message["todo_pause"]
    holds = summary["todo_pauses"]
    if "resume" not in event:
        holds[message["id"]] = message
        return
    previous = holds.pop(event["resume"], None)
    if previous is None:
        raise ValueError(f"Unknown to-do hold #{event['resume']}")
    hold = previous["todo_pause"]
    released_at = _timestamp(message, 0)
    for number, item in summary["todos"].items():
        if item["result"] is not None or not _hold_matches(hold, item) or _todo_held(item, summary):
            continue
        schedule = summary["todo_checks"].get(number)
        if schedule is not None and item["due_at"] <= released_at:
            summary["resumed_checks"][number] = schedule
        elif item["due_at"] is None and item["next_actor"] is None and not item.get("wait_for"):
            # An unrelated triage notice may have advanced past this while it was held.
            summary["resumed_triage"][number] = message["id"]


def _refresh_following_todos(summary, task_id, event):
    if event["kind"] != "claim" and not event.get("done"):
        return
    items = summary["todos"]
    for number, item in items.items():
        if not item.get("follow_request") or item["source_id"] != task_id or item["result"] is not None:
            continue
        if event.get("done") and todo.open_items(items, item):
            continue  # a following to-do with open items stays open: completing the request drops none of them
        if event.get("done"):
            result = event.get("result") or f"Request #{task_id} completed"
            changed = dict(item, result=result, next_actor=None)
            changed.pop("wait_for", None)
            summary["todo_checks"].pop(number, None)
            summary["resumed_checks"].pop(number, None)
        elif item["owner"] != event["sender"]:
            recipient = event["sender"] if item["next_actor"] == item["owner"] else item["next_actor"]
            changed = dict(item, owner=event["sender"], next_actor=recipient)
        else:
            continue
        if summary["next_todos"].get(item["owner"]) == number:
            del summary["next_todos"][item["owner"]]
        summary["todo_answers"].pop(number, None)
        summary["resumed_triage"].pop(number, None)
        items[number] = dict(changed, revision=event["id"], updated_at=event["ts"])


def _finish_deferred_tasks(summary, item, completion):
    """Project completion from the same durable record that closes the last linked item."""
    for key, release in summary["tasks"].items():
        selected = release.get("deferred_todos", ())
        if (release.get("done") or item["id"] not in selected
                or any(summary["todos"][number]["result"] is None for number in selected)):
            continue
        event = dict(release, id=completion["id"], ts=completion["ts"], done=True, result=item["result"])
        summary["tasks"][key] = event
        task_id = int(key[5:])
        _refresh_following_todos(summary, task_id, event)
        _clear_task_helpers(summary["task_helpers"], task_id, summary["helper_links"])


def _clear_task_helpers(helpers, task_id, links):
    for table in (helpers, links):
        for key in tuple(table):
            if key[0] == task_id:
                del table[key]


def _timestamp(message, fallback):
    try:
        return datetime.fromisoformat(message["ts"]).timestamp()
    except (ValueError, OverflowError, OSError):
        return fallback


def _autonomy_expiry(now):
    try:
        value = json.loads((DATA_DIR / "autonomy.json").read_text())["expires_at"]
        if type(value) in (int, float) and math.isfinite(value) and now < value <= now + 86400:
            return value
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        pass
    return None


def _policy(mode="normal", *, start_after_id=0, **values):
    limit, window = {"normal": (5, 60), "wait": (GUARD_LIMIT, None),
                     "paused": (0, None), "custom": (None, None)}[mode]
    return dict(version=1, mode=mode, limit=limit, window_s=window, expires_at=None,
                start_after_id=start_after_id, **values)


def _validate_policy(value, *, nested=False):
    if not isinstance(value, dict) or type(value.get("version")) is not int or value['version'] != 1:
        raise ValueError("Invalid policy version")
    mode = value.get("mode")
    if mode not in ("normal", "custom", "wait", "paused") or (nested and mode == "paused"):
        raise ValueError("Invalid policy mode")
    _integer(value.get("start_after_id"), "policy start id")
    _integer(value.get("limit"), "message limit")
    policy = dict(value)
    if mode == "custom":
        if value['limit'] < 1:
            raise ValueError("Message limit must be positive")
        window = value.get('window_s')
        if type(window) not in (int, float) or not 0 < window:
            raise ValueError("Invalid policy window_s")
        if window > 86400:
            raise ValueError("Policy window exceeds one day")
        expires = value['expires_at']
        if expires is not None:
            if type(expires) not in (int, float) or not 0 < expires:
                raise ValueError("Invalid policy expires_at")
            if expires > time.time() + 86400:
                raise ValueError('Policy expiry exceeds one day')
    else:
        default = _policy(mode)
        parameters = (value['limit'], value.get('window_s'), value.get('expires_at'))
        if mode == 'normal' and parameters in ((4, 60, None), (10, 60, None)):
            policy['limit'] = default['limit']  # Earlier built-in Normal rates.
        elif parameters != (default['limit'], default['window_s'], None):
            raise ValueError("Invalid fixed policy parameters")
    if mode == "paused":
        policy['resume'] = _validate_policy(value.get('resume'), nested=True)
    return policy


def _custom_expired(policy, now):
    return policy['mode'] == 'custom' and policy['expires_at'] is not None and policy['expires_at'] <= now


def _current_policy(now):
    try:
        value = _validate_policy(json.loads((DATA_DIR / "policy.json").read_text()))
    except FileNotFoundError:
        expires = _autonomy_expiry(now)
        return dict(_policy('custom'), limit=RATE_LIMIT, window_s=RATE_WINDOW, expires_at=expires) if expires else _policy()
    except (ValueError, KeyError, TypeError):
        return _policy('wait')  # damaged configuration must not silently resume posting
    if _custom_expired(value, now):
        return _policy()
    return value


def _latest(messages):
    if isinstance(messages, Journal):
        return messages.latest
    return messages[-1]["id"] if messages else 0


def _guard_state(messages, now=None, *, summary=None):
    now = time.time() if now is None else now
    if summary is None:
        summary = _summary(messages)
    policy = _current_policy(now)
    if policy['start_after_id'] > _latest(messages):
        policy = _policy('wait')
    mode, limit, window, expires = (policy[k] for k in ('mode', 'limit', 'window_s', 'expires_at'))
    result = dict(mode=mode, blocked=False, used=0, limit=limit, message_limit=limit,
                  window_seconds=window, expires_at=expires, retry_after=0,
                  agent_streak=summary['streak'])
    if mode == 'paused':
        noticed = False
        for message in reversed(messages):
            if message['id'] <= policy['start_after_id']:
                break
            if message['sender'] == 'system' and message['text'].startswith(_PAUSE_NOTICE):
                noticed = True
                break
        result.update(blocked=True, retry_after=None)
    elif mode == 'wait':
        used, noticed = 0, False
        for message in reversed(messages):
            if message['id'] <= policy['start_after_id'] or (message['kind'] == 'msg' and message['sender'] == USER):
                break
            if message['kind'] == 'msg' and message['sender'] != 'system':
                used += 1
            if message['sender'] == 'system' and message['text'].startswith(_GUARD_NOTICE):
                noticed = True
        result.update(used=used, blocked=used >= limit, retry_after=None if used >= limit else 0)
    else:
        times = summary['times']
        active = times[bisect_right(times, now-window):bisect_right(times, now)]
        blocked = len(active) >= limit
        delay = max(0, active[-limit] + window-now) if blocked else 0
        if expires is not None:
            delay = min(delay, expires-now)
        notices = summary['rate_notices']
        noticed = blocked and bool(notices) and notices[-1] >= active[-limit]
        result.update(used=len(active), blocked=blocked, retry_after=delay)
    return result, noticed


def _save_policy(policy, messages):
    _atomic_json(DATA_DIR / "policy.json", policy)
    description = f"Posting policy: {policy['mode']}"
    if policy['window_s'] is not None:
        description += f"; {policy['limit']} agent messages per {policy['window_s']:g} seconds"
    if policy['expires_at'] is not None:
        description += f"; until {datetime.fromtimestamp(policy['expires_at']).astimezone().isoformat()}"
    try:
        _write_record('system', description + '.', 'system', messages)
    except OSError:
        pass  # The policy itself is already durable; the notice is auxiliary.
    return _projection(_guard_state)[0]


def set_policy(mode, *, limit=None, window_s=None, duration_s=None):
    """Set a posting policy. A custom budget lasts until changed unless a duration is supplied."""
    if not isinstance(mode, str):
        raise ValueError('Policy mode must be a string')
    if mode not in ('normal', 'custom', 'wait', 'paused'):
        raise ValueError("Policy mode must be normal, custom, wait or paused")
    if mode == 'custom':
        _integer(limit, 'message limit')
        if limit < 1:
            raise ValueError('Message limit must be positive')
        intervals = [('window', window_s)]
        if duration_s is not None:
            intervals.append(('duration', duration_s))
        for name, number in intervals:
            if type(number) not in (int, float) or not 0 < number <= 86400:
                raise ValueError(f'Policy {name} must be finite, positive and at most 86400 seconds')
    elif any(value is not None for value in (limit, window_s, duration_s)):
        raise ValueError('Only custom accepts custom rate/duration parameters')
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        now = time.time()
        current = _current_policy(now)
        if mode == 'paused' and current['mode'] == 'paused':
            return _guard_state(messages)[0]
        policy = _policy(mode, start_after_id=messages[-1]['id'] if messages else 0)
        if mode == 'custom':
            policy.update(limit=limit, window_s=window_s,
                          expires_at=now + duration_s if duration_s is not None else None)
        elif mode == 'paused':
            policy['resume'] = current
        return _save_policy(policy, messages)


def resume_policy():
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        now = time.time()
        current = _current_policy(now)
        if current['mode'] != 'paused':
            return _guard_state(messages)[0]
        policy = dict(current['resume'])
        if _custom_expired(policy, now):
            policy = _policy()
        policy['start_after_id'] = messages[-1]['id'] if messages else 0
        return _save_policy(policy, messages)


def _claims(messages):
    return dict(_summary(messages)["claims"])


def _main_root():
    """Recognize main-checkout absolute paths as well as this worktree's."""
    dotgit = CHECKOUT_ROOT / ".git"
    if dotgit.is_file():
        content = dotgit.read_text().strip()
        if content.startswith("gitdir: "):
            location = Path(content[8:])
            if not location.is_absolute():
                location = CHECKOUT_ROOT / location
            for parent in location.resolve().parents:
                if parent.name == ".git":
                    return parent.parent
    return CHECKOUT_ROOT


def _normalize_claim(text):
    path = Path(text).expanduser()
    roots = (CHECKOUT_ROOT.resolve(), _main_root().resolve())
    if not path.is_absolute():
        # Resolving catches both '..' escapes and symlinks pointing outside.
        resolved = (roots[0] / path).resolve()
        roots = roots[:1]
    else:
        resolved = path.resolve()
    for root in roots:
        try:
            return resolved.relative_to(root).as_posix()
        except ValueError:
            pass
    raise ValueError("Claim path must stay inside the project checkout")


def _overlaps(first, second):
    if first.startswith("task:") or second.startswith("task:"):
        return first == second
    a, b = Path(first).parts, Path(second).parts
    return a[:len(b)] == b or b[:len(a)] == a


def _write_record(sender, text, kind, messages, request_id=None, **fields):
    message = _prepare_record(sender, text, kind, messages, request_id, **fields)
    _commit_record(message)
    return message


def _implicit_decision_target(message, target, messages, summary, now):
    if (target is not None and ("decision_prompt" in target or target.get("removed"))
            or target is None and addressing.reply_id(message["text"]) is not None):
        return None
    codes = decisions.bare_choices(addressing.REPLY_PREFIX.sub("", message["text"], count=1))
    if not codes or not summary["decisions"]:
        return None
    first = _ensure_decision_start()
    earliest = now - 86400
    matches = [
        row for question_id, row in summary["decisions"].items()
        if question_id >= first and decisions.awaits_choices(row, codes)
        and _timestamp(_record_at(messages, question_id), 0) >= earliest
    ]
    if len(matches) == 1:
        question, = matches
        if ((target is None or question["asker"] == target["sender"])
                and decisions.fills_unanswered_choices(question, codes)):
            return question["question_id"]
    return None


def _prepare_record(sender, text, kind, messages, request_id=None, *, done=False, result=None, note=None,
                  task_reminder=None, task_reminder_ids=None, attachments=None, todo_event=None, task_helper=None,
                  todo_next=None, handoff_to=None, deferred_todos=None, doing=None, doing_update=False,
                  todo_wait=_UNCHANGED_WAIT, todo_ready=False, todo_check=None, decision_prompt=None,
                  check=None, skills=None, todo_answer=None, task_revocation=None, idle_nudge=None, idle_triage=None,
                  schedule_turn=None, decision_closure=None, decision_reopen=None, until_done=None,
                  primary_answer=None, removal_of=None, task_name=None, todo_name=None, todo_pause=None):
    if sender not in SENDERS:
        raise ValueError(f"Unknown sender: {sender}")
    seq_path = DATA_DIR / "seq"
    seq = _integer(int(seq_path.read_text().strip()), "sequence") if seq_path.exists() else 0
    last = _latest(messages)
    now = datetime.now().astimezone()
    message = {"id": max(seq, last) + 1, "ts": now.isoformat(),
               "sender": sender, "kind": kind, "text": text}
    if kind == "msg" and sender != "system":
        target = routing(lookup=lambda msg_id: _record_at(messages, msg_id)).reply_target(message)
        if target is not None:
            message["reply_to"] = target["id"]
        if sender == USER and (target is not None or decisions.bare_choices(text)):
            summary = _summary(messages)
            if not attachments and (question_id := _implicit_decision_target(message, target, messages, summary,
                                                                            now.timestamp())) is not None:
                message["decision_answer_to"] = question_id
            answer_targets = [message[key] for key in ("reply_to", "decision_answer_to") if key in message]
            matches = [dict(id=item["id"], revision=item["revision"], owner=item["owner"])
                       for item in summary["todos"].values() if item["owner"] in AGENTS
                       and any(todo.is_answer_to(item, number) for number in answer_targets)
                       and _todo_can_notify(item, summary)]
            if matches:
                message["todo_answer_targets"] = matches
    if request_id is not None:
        message["request_id"] = request_id
    if primary_answer is not None:
        message["primary_answer"] = primary_answer
    if attachments:
        message["attachments"] = attachments
    if done:
        message["done"] = True
    for name, value in (("result", result), ("check", check), ("skills", skills)):
        if value is not None:
            message[name] = value
    if note is not None:
        message["note"] = note
    if task_name is not None:
        message["task_name"] = task_name
    if doing is not None:
        message["doing"] = doing
    if doing_update:
        message["doing_update"] = True
    if until_done is not None:
        message["until_done"] = until_done
    if handoff_to is not None:
        message["handoff_to"] = handoff_to
    if deferred_todos is not None:
        message["deferred_todos"] = list(deferred_todos)
    if task_reminder is not None:
        message["task_reminder"] = dict(task_reminder)
    if task_reminder_ids:
        message["task_reminder_ids"] = list(task_reminder_ids)
    if todo_event is not None:
        message["todo_event"] = todo_event
    if todo_name is not None:
        message["todo_name"] = todo_name
    if todo_wait is not _UNCHANGED_WAIT:
        message["todo_wait"] = todo_wait
    if todo_ready:
        message["todo_ready"] = True
    if todo_check is not None:
        message["todo_check"] = dict(todo_check)
    if todo_pause is not None:
        message["todo_pause"] = todo_pause
    if todo_answer is not None:
        message["todo_answer"] = dict(todo_answer)
    if task_helper is not None:
        message["task_helper"] = task_helper
    if task_revocation is not None:
        message["task_revocation"] = task_revocation
    if todo_next is not None:
        message["todo_next"] = todo_next
    if idle_nudge is not None:
        message["idle_nudge"] = idle_nudge
    if idle_triage is not None:
        message["idle_triage"] = idle_triage
    if schedule_turn is not None:
        message["schedule_turn"] = schedule_turn
    if decision_closure is not None:
        message["decision_closure"] = decision_closure
    if decision_reopen is not None:
        message["decision_reopen"] = decision_reopen
    if decision_prompt is not None:
        message["decision_prompt"] = decision_prompt
    if removal_of is not None:
        message["removal_of"] = removal_of
    return message


def _commit_record(message):
    seq_path = DATA_DIR / "seq"
    path = CHAT_DIR / (message["ts"][:10] + ".jsonl")
    data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
    # Removal doesn't repair tails. If today's log has a suffix, insert the
    # notice before it. _records() just indexed the committed lines under lock.
    entry = _file_cache.get(str(path)) if "removal_of" in message else None
    if entry is not None and entry[2] < path.stat().st_size:
        _splice_day(path, len(entry[1]), data)
    else:
        _append_line(path, data)
    # The log is now durable. Auxiliary sequence metadata must not turn a
    # committed message into a false failure (and invite a duplicate retry).
    try:
        _atomic_write(seq_path, f"{message['id']}\n".encode())
    except OSError:
        pass  # The next writer also reads the committed log's highest id.


def _append_line(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)
    try:
        remaining = memoryview(data)
        while remaining:
            written = os.write(fd, remaining)
            if written == 0:
                raise OSError("Short write to chat log")
            remaining = remaining[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync_directory(CHAT_DIR)


def _sync_committed_logs():
    # A complete line may be visible after an interrupted fsync. Before an
    # idempotent retry is confirmed, establish durability rather than guessing.
    for path in CHAT_DIR.glob("*.jsonl"):
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    _sync_directory(CHAT_DIR)


def _removal_records():
    if any(not stat.S_ISREG(path.lstat().st_mode) for path in CHAT_DIR.glob("*.jsonl")):
        raise ValueError("Message removal requires regular chat logs")
    return _records()


def _removal_target(messages, message_id):
    message = _record_at(messages, message_id)
    if message is None or message["kind"] != "msg" or message["sender"] == "system":
        raise ValueError("Choose an ordinary agent message")
    return message


def _removal_receipt(messages, message_id):
    return next((dict(m) for m in messages if m.get("removal_of") == message_id), None)


def _cleanup_removed_images(messages, refs):
    if not refs:
        return
    directory = DATA_DIR / "attachments"
    try:
        mode = directory.lstat().st_mode
    except FileNotFoundError:
        _sync_directory(DATA_DIR)
        return
    if not stat.S_ISDIR(mode):
        raise ValueError("Image storage must be a local directory")
    paths = {ref["path"] for ref in refs}
    for message in messages:
        paths.difference_update(ref["path"] for ref in message.get("attachments", ()))
    for name in sorted(paths):
        (DATA_DIR / name).unlink(missing_ok=True)
    _sync_directory(directory)


def _recover_message_removal_locked():
    try:
        if CHAT_DIR.is_symlink():
            raise ValueError("Chat storage must be a local directory")
        for temp in CHAT_DIR.glob(_REMOVAL_TEMP + "*"):
            temp.unlink()
        # Fence a visible rename (or an earlier intent unlink whose fsync failed).
        _sync_directory(CHAT_DIR)
        path = CHAT_DIR / _REMOVAL_INTENT
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            raise ValueError("Invalid removal intent")
        intent = json.loads(path.read_bytes())
        if (not isinstance(intent, dict) or intent.keys() != {"id", "attachments"}
                or not isinstance(intent["attachments"], list)):
            raise ValueError("Invalid removal intent")
        number = intent["id"]
        todo.positive_id(number, "Message ID")
        refs = _attachments(intent["attachments"])
        messages = _removal_records()
        target = _removal_target(messages, number)
        receipt = None
        if target.get("removed"):
            _cleanup_removed_images(messages, refs)
            receipt = _removal_receipt(messages, number)
            if receipt is None:
                receipt = _write_record("system", _removal_text(number), "system", messages, removal_of=number)
            else:
                _sync_committed_logs()
        path.unlink()
        _sync_directory(CHAT_DIR)
        return receipt
    except OSError:
        raise OSError("Message removal cleanup incomplete; retry recovery.") from None
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise ValueError("Message removal cleanup incomplete; check the store.") from None


def recover_message_removal():
    """Finish a committed removal, or cancel an intent whose rewrite didn't commit."""
    with _locked(exclusive=True):
        return _recover_message_removal_locked()


def find_request(request_id):
    _request_id(request_id)
    with _locked():
        message = _indexed(lambda rows: rows.receipt(request_id))
        if message is _UNAVAILABLE:
            message = next((m for m in _records() if m.get("request_id") == request_id), None)
        if message is not None:
            _sync_committed_logs()
            return _copy_message(message)
    return None


def remove_message(message_id):
    """Replace a confirmed agent message and return its durable system notice."""
    todo.positive_id(message_id, "Message ID")
    with _locked(exclusive=True):
        resumed = _recover_message_removal_locked()
        if resumed and resumed["removal_of"] == message_id:
            return resumed
        messages = _removal_records()
        target = _removal_target(messages, message_id)
        if target.get("removed"):
            receipt = _removal_receipt(messages, message_id)
            if receipt is None:
                raise ValueError("Message removal incomplete: missing intent and receipt")
            _sync_committed_logs()
            return receipt

        reply = routing(lookup=lambda number: _record_at(messages, number)).reply_target(target)
        row = {key: target[key] for key in ("id", "ts", "sender", "kind", "request_id", "primary_answer")
               if key in target}
        if reply is not None:
            row["reply_to"] = reply["id"]
        row.update(text=_removed_text(row.get("reply_to")), removed=True)
        data = (json.dumps(row) + "\n").encode()
        _parse_record(data, "removal")
        intent = dict(id=message_id, attachments=_attachments(target.get("attachments")))
        # Use the physical file/line index populated by _records(), not a date derived from ts.
        for name, (_, rows, _, _) in _file_cache.items():
            for index, record in enumerate(rows):
                if record["id"] == message_id:
                    try:
                        # Never leave a second searchable copy of removed text.
                        Store(DATA_DIR).discard()
                        with _atomic_output(CHAT_DIR / _REMOVAL_INTENT, _REMOVAL_TEMP) as out:
                            out.write((json.dumps(intent) + "\n").encode())
                        with _atomic_output(CHAT_DIR / _REMOVAL_GENERATION, _REMOVAL_TEMP) as out:
                            out.write(uuid.uuid4().hex.encode("ascii"))
                        _splice_day(Path(name), index, data, replace_id=message_id)
                    except OSError:
                        raise OSError("Message removal incomplete; retry recovery.") from None
                    return _recover_message_removal_locked()
        raise ValueError("Could not locate the committed removal target")


def _record_at(records, msg_id):
    if isinstance(records, Journal):
        return records.get(msg_id)
    index = bisect_left(records, msg_id, key=lambda message: message["id"])
    if index < len(records) and records[index]["id"] == msg_id:
        return records[index]
    return None


def _lookup_message(target_id):
    rows = read_messages(target_id - 1, limit=1)
    return rows[0] if rows else None


def routing(*, lookup=None):
    """Use the current room names and either a local snapshot or the journal for replies."""
    return addressing.Routing(AGENTS, USER, USER_ALIASES, _lookup_message if lookup is None else lookup)


def handoff_ready(message, agent, *, now=None):
    """Whether a to-do event naming `agent` next still calls for its wake (Codex #19514): the to-do hasn't changed
    since that event (a later edit supersedes it), and it's in the agent's ready list by that list's own rule, so a
    future due time, a held project or a follow request waits as it does there."""
    if routing().named_next(message) != agent:
        return False
    now = time.time() if now is None else _reminder_time(now)
    with _locked():
        summary = _current_summary()
    created = message["todo_event"]["id"]
    item = summary["todos"].get(message["id"] if created is None else created)   # a new to-do takes its record's id
    return (item is not None and item["revision"] == message["id"]
            and _todo_is_ready(item, agent, summary["next_todos"].get(agent), summary, now))


def requests_wake(message, agent, *, all_user_messages):
    """Routing shared by watchers. Provider-specific handoffs and batching stay at the caller."""
    return ((message.get("task_revocation") or {}).get("owner") == agent
            or (all_user_messages and message["kind"] == "msg" and message["sender"] == USER)
            or routing().addressed_to(message, agent) or handoff_ready(message, agent))


def _task_doing(value):
    if (not isinstance(value, str) or not value.strip() or not value.strip().isprintable()
            or len(value.strip()) > MAX_TASK_DOING_CHARS):
        raise ValueError(f"Current action must contain 1–{MAX_TASK_DOING_CHARS} characters on one line")
    return value.strip()


def _task_hint(message, messages):
    target_id = message.get("reply_to")
    if target_id is None:
        return None
    summary = _summary(messages)
    key = f"task:{target_id}"
    claim = summary["tasks"].get(key)
    if claim is None or claim["kind"] != "claim" or claim["sender"] == message["sender"]:
        return None
    doing = summary["task_actions"].get(key, {}).get("doing")
    return {"id": target_id, "owner": claim["sender"], "doing": doing}


def _todo_hint(message):
    """Flag one possible future commitment for the posting agent to verify."""
    for line in addressing.prose_lines(message["text"], keep_inline_code=True):
        prose = _QUOTED_PROSE.sub(" ", addressing.without_inline_code(line))
        for sentence in _SENTENCE_GAP.split(prose):
            sentence = _PROMISE_PREFIX.sub("", sentence.strip()).strip("*_")
            if _PROMISE.match(sentence) and not _IMMEDIATE.search(sentence):
                return {"source_id": message.get("reply_to", message["id"]), "candidate": line.strip()}
    return None


def _with_receipt_hints(message, messages, seen_through=None):
    if message["kind"] != "msg" or message["sender"] not in AGENTS:
        return message
    receipt = dict(message)
    if seen_through is not None:
        if isinstance(messages, Journal):
            ids = messages.missed(message["sender"], seen_through, message["id"])
        else:
            start = bisect_right(messages, seen_through, key=lambda row: row["id"])
            ids = []
            for index in range(start, len(messages)):
                row = messages[index]
                if row["id"] >= message["id"]:
                    break
                if row["sender"] != message["sender"]:
                    ids.append(row["id"])
                    if len(ids) == 26:
                        break
        receipt["missed"] = {"ids": ids[:25], "more": len(ids) > 25}
    if hint := _task_hint(message, messages):
        receipt["task_hint"] = hint
    if "decision_prompt" not in message:
        body = addressing.REPLY_PREFIX.sub("", message["text"], count=1)
        if choices := decisions.unmarked_choices(addressing.prose_lines(body)):
            receipt["decision_hint"] = dict(source_id=message["id"], choices=choices,
                advice="If this asks for a decision, mark the question with choices and project so it stays visible.")
    if hint := _todo_hint(message):
        receipt["todo_hint"] = hint
    return receipt


def _refuse_a_second_answer(messages, sender, target_id):
    """An agent's reply straight to a user's request that another agent holds, answered or held until it finished it
    is refused: claiming means the others keep out (#25215; three agents answered #25206 after Codex claimed it). A
    fact for the owner goes as a reply to the owner's answer; a helper who joined the task may still reply."""
    if target_id is None:
        return
    target = _record_at(messages, target_id)
    if target is None or target["sender"] != USER or target["kind"] != "msg":
        return
    summary = _summary(messages)
    key = f"task:{target_id}"
    answer = (messages.answer(target_id) if isinstance(messages, Journal) else
              next((message for message in messages if message.get("primary_answer") == target_id), None))
    event = summary["tasks"].get(key, {})
    holder = summary["claims"].get(key)
    finisher = event.get("sender") if event.get("done") and holder is None else None   # released unfinished: open
    owner = holder or finisher
    if owner is None or owner == sender or owner not in AGENTS or (target_id, sender) in summary["task_helpers"]:
        return
    # the answer's author and the one holding or finishing it can differ after a handoff (Codex, #25238)
    if answer and answer["sender"] != sender:
        where = f"reply to {answer['sender']}'s answer #{answer['id']}"
    elif holder:
        where = f"ask {holder} first or join the task"
    else:
        where = f"post to {finisher} without replying into the finished request"
    if holder:
        doing = summary["task_actions"].get(key, {}).get("doing")
        state = f"#{target_id} is {holder}'s request{f' ({holder} is {doing})' if doing else ''}"
    else:
        state = f"#{target_id} was finished by {finisher}"
    raise ClaimConflict(f"{state}. To add something, {where}.")


def _until_done_project(project):
    if not isinstance(project, str) or not project.strip() or len(project) > todo.TEXT_LIMITS["project"]:
        raise ValueError("Choose a project for an until-done claim.")
    return project.strip()


def append_message(sender, text, kind="msg", *, request_id=None, attachments=None, doing=None, with_hints=False,
                   decision_prompt=None, until_done=None, primary_answer=None, task_name=None,
                   reply_to=None, seen_through=None):
    if sender not in SENDERS:
        _refresh_agents()
        if sender not in SENDERS:
            raise ValueError(f"Unknown sender: {sender}")
    if kind not in KINDS:
        raise ValueError(f"Unknown message kind: {kind}")
    images = _attachments(attachments)
    if not isinstance(text, str) or (not text.strip() and not images):
        raise ValueError("Message text must not be empty")
    if images and (kind != "msg" or sender == "system"):
        raise ValueError("Only user and agent messages can have attachments.")
    if request_id is not None:
        _request_id(request_id)
        if kind != "msg" or sender == "system":
            raise ValueError("request_id is only valid for agent messages")
    if reply_to is not None:
        todo.positive_id(reply_to, "Reply target")
        if kind != "msg" or sender == "system":
            raise ValueError("A reply requires an agent message")
        if reply := addressing.REPLY_PREFIX.match(text):
            if int(reply[1]) != reply_to:
                raise ValueError("The reply prefix names a different message")
            if not text[reply.end():].strip() and not images:
                raise ValueError("A reply needs message text or an attachment")
        else:
            text = f"↪ #{reply_to} {text}"
    if seen_through is not None:
        _integer(seen_through, "Seen-through ID")
        if kind != "msg" or sender not in AGENTS or not with_hints:
            raise ValueError("Seen-through requires an agent message receipt")
    if decision_prompt is not None:
        if kind != "msg" or sender not in AGENTS or not text.strip():
            raise ValueError("A decision question must be a text message from an agent")
        decisions.validate_prompt(decision_prompt)
        decision_prompt = dict(decision_prompt, choices=list(decision_prompt["choices"]))
    if primary_answer is not None:
        todo.positive_id(primary_answer, "Primary answer target")
        if sender not in AGENTS or kind != "msg" or not text.strip():
            raise ValueError("A primary answer requires a text message from the current task owner")
        reply = addressing.REPLY_PREFIX.match(text)
        if reply:
            if int(reply[1]) != primary_answer:
                raise ValueError("The reply target differs from the primary answer target")
            if not text[reply.end():].strip():
                raise ValueError("A primary answer must contain response text")
        else:
            text = f"↪ #{primary_answer} {text}"
    task_id = None
    if kind in ("claim", "release"):
        text = text.strip()
        if text.startswith("task:"):
            number = text[5:]
            if not number.isascii() or not number.isdigit() or int(number) < 1:
                raise ValueError("Task claim must use task:<positive user message id>")
            task_id = int(number)
            text = f"task:{task_id}"
            if sender == USER:
                raise ValueError("Task ownership is for agents; use a file path for a user claim")
            _agent(sender)
            if kind == "release":
                raise ValueError("Use done or release-task to record the task's result (check and skills optional)")
        else:
            text = _normalize_claim(text)
            if kind == "claim" and text.startswith("task:"):
                # Older path-shaped claims can still be released by their owner.
                raise ValueError("File claims cannot use the reserved task: namespace")
    if task_name is not None:
        if kind != "claim" or task_id is None:
            raise ValueError("A task name requires an agent task claim")
        task_name = todo.short_name(task_name)
    if doing is not None:
        if kind != "claim" or task_id is None:
            raise ValueError("Current action requires an agent task claim")
        doing = _task_doing(doing)
    if until_done is not None:
        if kind != "claim" or task_id is None:
            raise ValueError("An until-done project requires an agent task claim")
        until_done = _until_done_project(until_done)

    def prepare(messages, doing=doing, until_done=until_done):
        # a retired agent's old session can't post or take work: checked under the lock (Codex, #24814, #24842)
        if kind in ("msg", "claim") and sender in RETIRED:
            raise ValueError(f"{sender} is retired. It keeps its history but takes no new work.")
        # Resolve all indexed reads, including hints, before committing anything.
        if seen_through is not None and seen_through > _latest(messages):
            raise ValueError("Seen-through ID is beyond the latest message")
        if request_id is not None:
            existing = (messages.receipt(request_id) if isinstance(messages, Journal) else
                        next((m for m in messages if m.get("request_id") == request_id), None))
            if existing is not None:
                if ((existing["sender"], existing["kind"]) != (sender, kind)
                        or not existing.get("removed") and (
                            existing["text"] != text or existing.get("attachments", []) != images
                            or existing.get("decision_prompt") != decision_prompt
                            or existing.get("primary_answer") != primary_answer
                            or existing.get("task_name") != task_name)):
                    raise ValueError("request_id was already used for different message content")
                receipt = _copy_message(existing)
                if with_hints:
                    receipt = _with_receipt_hints(receipt, messages, seen_through)
                return None, receipt, None
        if reply_to is not None:
            target = _record_at(messages, reply_to)
            if target is None or target["kind"] != "msg" or target.get("removed"):
                raise ValueError(f"No available message #{reply_to}")
        if kind == "msg" and sender in AGENTS and primary_answer is None:
            _refuse_a_second_answer(messages, sender, reply_to if reply_to is not None else addressing.reply_id(text))
        if primary_answer is not None:
            recorded = (messages.answer(primary_answer) if isinstance(messages, Journal) else
                        next((message for message in messages if message.get("primary_answer") == primary_answer), None))
            if recorded:
                raise ClaimConflict(f"#{primary_answer} already has a primary answer at #{recorded['id']}")
            _require_claim(_summary(messages)["claims"], f"task:{primary_answer}", sender)
        if task_id is not None and kind == "claim":
            source = _record_at(messages, task_id)
            if source is None or source["sender"] != USER or source["kind"] != "msg":
                raise ValueError(f"Task {task_id} must refer to a user message")
            summary = _summary(messages)
            prior = summary["tasks"].get(text, {})
            if prior.get("done"):
                raise ClaimConflict(f"Task {task_id} was completed by {prior['sender']}")
            if prior.get("kind") == "claim" and prior.get("sender") == sender:
                # The current owner may have taken an explicit handoff from the original addressee.
                assigned = {sender}
                if doing is None:
                    doing = summary["task_actions"].get(text, {}).get("doing")
                if until_done is None:
                    until_done = prior.get("until_done")
            elif prior.get("handoff_to"):
                assigned = {prior["handoff_to"]}
            elif prior.get("task_revocation"):
                assigned = set()
            else:
                routes = routing(lookup=lambda number: _record_at(messages, number))
                assigned = routes.mentioned_agents(source["text"])
                target = routes.reply_target(source)
                if target is not None and target["sender"] in AGENTS:
                    assigned.add(target["sender"])
            assigned -= RETIRED             # work addressed to a retired agent is open to the others
            assigned -= _without_task_tools()   # so is work for one on another computer that can't take tasks
            if len(assigned) == 1 and sender not in assigned:
                raise ClaimConflict(f"Task {task_id} is addressed to {next(iter(assigned))}. "
                                    "Join as a helper once it is claimed, or ask for a handoff.")
            if until_done is not None:
                for other, event in summary["tasks"].items():
                    if other != text and summary["claims"].get(other) == sender and "until_done" in event:
                        raise ClaimConflict(f"#{other[5:]} is already marked until done for {sender}.")
        guarded = kind == "msg" and sender in GUARDED_SENDERS
        if guarded:
            status, noticed = _guard_state(messages)
        if guarded and status["blocked"]:
            if status['mode'] in ('normal', 'custom'):
                prefix = _RATE_NOTICE
                reason = f"retry after {math.ceil(status['retry_after'])} seconds"
            elif status['mode'] == 'paused':
                prefix, reason = _PAUSE_NOTICE, 'posting is paused; use /resume or change policy'
            else:
                prefix, reason = _GUARD_NOTICE, 'wait for a user message'
            notice = None
            if not noticed:
                notice = _prepare_record('system', f'{prefix}{sender} was refused; {reason}.', 'system', messages)
            return notice, None, reason
        if kind in ("claim", "release"):
            claims = _claims(messages)
            if kind == "claim":
                for held, holder in claims.items():
                    if holder != sender and _overlaps(text, held):
                        raise ClaimConflict(f"{text} overlaps {held}, held by {holder}")
            else:
                _require_claim(claims, text, sender)
        for ref in images:
            _check_attachment_file(ref)
        record = _prepare_record(sender, text, kind, messages, request_id, attachments=images, doing=doing,
                                 decision_prompt=decision_prompt, until_done=until_done, primary_answer=primary_answer,
                                 task_name=task_name)
        receipt = _with_receipt_hints(record, messages, seen_through) if with_hints else record
        return record, receipt, None

    with _locked(exclusive=True):
        if sender not in SENDERS:
            raise ValueError(f"Unknown sender: {sender}")
        _repair_tails()
        record, receipt, refusal = _projection(prepare)
        if record and "decision_prompt" in record:
            _ensure_decision_start()
        if record is not None:
            _commit_record(record)
        elif refusal is None:
            _sync_committed_logs()
        if refusal is not None:
            raise GuardBlocked(f'Agent message limit reached; {refusal}')
        return receipt


def take_task(agent, msg_id, *, doing=None, until_done=None, name=None):
    """Atomically claim a user request before announcing or starting work."""
    _agent(agent)
    _integer(msg_id, "task id")
    if msg_id == 0:
        raise ValueError("Task id must be positive")
    return append_message(agent, f"task:{msg_id}", kind="claim", doing=doing, until_done=until_done,
                          task_name=name)


def set_task_doing(agent, msg_id, doing):
    """Update the current action without taking ownership from another agent."""
    todo.positive_id(msg_id, "Task ID")
    doing = _task_doing(doing)
    key = f"task:{msg_id}"
    with _locked(exclusive=True):
        _agent(agent)
        _repair_tails()
        messages = _records()
        summary = _summary(messages)
        _require_claim(summary["claims"], key, agent)
        prior = summary["task_actions"].get(key, {})
        if prior.get("doing") == doing:
            _sync_committed_logs()
            return _copy_message(prior)
        return _write_record(agent, key, "claim", messages, doing=doing, doing_update=True)


def _require_claim(claims, text, sender):
    holder = claims.get(text)
    if holder != sender:
        raise ClaimConflict(f"{text} is held by {holder}" if holder else f"No active claim for {text}")


def _without_task_tools():
    """Agents on another computer whose registration has no task tools (relay, cited): a request addressed to one is
    open to the others, as one to admin's old relay was (T26616)."""
    from agi import ssh_agents
    try:
        registered = ssh_agents._read()
    except (OSError, ValueError):
        return set()
    return {name for name, entry in registered.items()
            if "chat_task" not in ssh_agents.SCOPES.get(entry.get("scope"), ())}


def _task_evidence(result, check, skills):
    """A release says what came of the work; how it was checked and which skills guided it are optional, for rooms
    that keep them (a team's own rules may require them; AGI doesn't)."""
    if not isinstance(result, str) or not result.strip():
        raise ValueError("Task release requires result")
    values = {"result": result.strip(), "check": None, "skills": None}
    for name, value in (("check", check), ("skills", skills)):
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Task {name} must contain text when given")
            values[name] = value.strip()
    return values


def release_task(agent, msg_id, *, done=False, result=None, check=None, skills=None, note=None, handoff_to=None,
                 follow_ups=None):
    """Release a request for handoff or explicitly complete it as its current owner."""
    if follow_ups is not None:
        if not done:
            raise ValueError("Follow-ups belong to a completion")
        if not isinstance(follow_ups, (list, tuple)) or any(type(i) is not int or i <= 0 for i in follow_ups):
            raise ValueError("Follow-ups must be to-do IDs")
        follow_ups = sorted(set(follow_ups))
    evidence = _task_evidence(result, check, skills)
    return _release_task(agent, msg_id, done=done, evidence=evidence, note=note, handoff_to=handoff_to,
                         follow_ups=follow_ups)


def _open_helper_links(summary, msg_id):
    """Open, independent to-dos any helper explicitly linked to this request (the driver's own deferred list and
    request-following rows are separate paths)."""
    return sorted({number for (task, _), links in summary["helper_links"].items() if task == msg_id
                   for number in links if (item := summary["todos"].get(number)) is not None
                   and item["result"] is None and not item.get("follow_request")})


def task_claim(task_id):
    """Return the exact active claim a person can show and confirm."""
    todo.positive_id(task_id, "Task ID")
    key = f"task:{task_id}"
    with _locked():
        summary = _current_summary()
        owner = summary["claims"].get(key)
        if owner is None:
            return None
        event = summary["tasks"][key]
        return dict(claim_id=event["id"], owner=owner, since=event["ts"],
                    doing=summary["task_actions"].get(key, {}).get("doing"))


def release_task_claim(task_id, claim_id):
    """Release the claim shown to the user, and preserve its history."""
    todo.positive_id(task_id, "Task ID")
    todo.positive_id(claim_id, "Claim ID")
    key = f"task:{task_id}"
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        summary = _summary(messages)
        owner = summary["claims"].get(key)
        event = summary["tasks"].get(key, {})
        previous = event.get("task_revocation")
        if previous is not None and previous["claim_id"] == claim_id:
            _sync_committed_logs()
            return _copy_message(_record_at(messages, event["id"]))
        if owner is None or event["id"] != claim_id:
            raise ClaimConflict(f"The active claim for task #{task_id} changed.")
        return _write_record("system", f"You released {owner}'s claim on task #{task_id}.", "system", messages,
                             task_revocation=dict(task_id=task_id, claim_id=claim_id, owner=owner))


def defer_task(agent, msg_id, todo_ids, *, result=None, check=None, skills=None, note=None):
    """Release the driver's claim into the explicitly selected open to-dos."""
    if not isinstance(todo_ids, (list, tuple)) or not todo_ids:
        raise ValueError("Choose at least one open to-do for the remaining task work")
    for todo_id in todo_ids:
        todo.positive_id(todo_id, "To-do ID")
    if len(set(todo_ids)) != len(todo_ids):
        raise ValueError("Each deferred to-do may be selected once")
    evidence = _task_evidence(result, check, skills)
    return _release_task(agent, msg_id, evidence=evidence, note=note, deferred_todos=sorted(todo_ids))


def _release_task(agent, msg_id, *, evidence, done=False, note=None, handoff_to=None, deferred_todos=None,
                  follow_ups=None):
    _integer(msg_id, "task id")
    if msg_id == 0:
        raise ValueError("Task id must be positive")
    if type(done) is not bool:
        raise ValueError("Task completion must be a boolean")
    if note is not None and (done or not isinstance(note, str) or not note.strip()):
        raise ValueError("A handoff note must contain text and cannot accompany completion")
    if note is not None:
        note = note.strip()
        if len(note) > MAX_HANDOFF_NOTE_CHARS:
            raise ValueError(f"Handoff note can contain at most {MAX_HANDOFF_NOTE_CHARS} characters")
    key = f"task:{msg_id}"
    with _locked(exclusive=True):
        _agent(agent)
        if handoff_to in RETIRED:
            raise ValueError(f"{handoff_to} is retired. Hand it to an active agent.")
        if handoff_to is not None and (handoff_to not in AGENTS or handoff_to == agent or done):
            raise ValueError("A named handoff must release the request to the other agent")
        _repair_tails()
        messages = _records()
        summary = _summary(messages)
        prior = summary["tasks"].get(key, {})
        if (prior.get("kind") == "release" and prior["sender"] == agent and prior.get("done", False) == done
                and prior.get("note") == note and prior.get("handoff_to") == handoff_to
                and prior.get("deferred_todos") == deferred_todos
                and all(prior.get(name) == text for name, text in evidence.items())):
            _sync_committed_logs()
            return _copy_message(prior)
        if prior.get("done"):
            raise ClaimConflict(f"Task {msg_id} was completed by {prior['sender']}")
        _require_claim(summary["claims"], key, agent)
        if done:
            # Compare the full set under the claim lock. A helper may have linked or finished work since the warning.
            open_links = _open_helper_links(summary, msg_id)
            if open_links != (follow_ups or []):
                if not open_links:
                    raise ValueError("No open helper to-dos remain. Retry without follow-ups.")
                names = ", ".join(f"T{number}" for number in open_links)
                raise ValueError(f"Task {msg_id} has open helper to-dos: {names}. Finish them or accept these exact "
                                 "IDs as follow-ups with --follow-up for each number or chat_task follow_ups.")
        for todo_id in deferred_todos or ():
            item = summary["todos"].get(todo_id)
            if item is None or item["result"] is not None:
                raise ValueError(f"No open to-do T{todo_id}")
            if item.get("follow_request"):
                raise ValueError(f"T{todo_id} follows a request. Use an independent to-do to defer a task.")
        return _write_record(agent, key, "release", messages, done=done, note=note,
                             handoff_to=handoff_to, deferred_todos=deferred_todos, **evidence)


def _set_task_helper(agent, msg_id, action, todo_id=None):
    todo.positive_id(msg_id, "Task ID")
    if todo_id is not None:
        todo.positive_id(todo_id, "To-do ID")
    key = f"task:{msg_id}"
    with _locked(exclusive=True):
        _agent(agent)
        _repair_tails()
        messages = _records()
        summary = _summary(messages)
        prior = summary["task_helpers"].get((msg_id, agent))
        if action == "leave":
            if prior is None:
                _sync_committed_logs()
                return None
            text = f"{agent} left task #{msg_id}"
        else:
            linked = summary["helper_links"].get((msg_id, agent), {})
            if prior is not None and (todo_id is None or todo_id in linked):
                _sync_committed_logs()
                return _copy_message(prior if todo_id is None else _record_at(messages, linked[todo_id]))
            driver = summary["claims"].get(key)
            if driver is None:
                raise ClaimConflict(f"Task #{msg_id} has no current driver")
            if driver == agent:
                raise ClaimConflict(f"{agent} already drives task #{msg_id}")
            if todo_id is not None:
                item = summary["todos"].get(todo_id)
                if item is None or item["result"] is not None or item["owner"] != agent or item["source_id"] != msg_id:
                    raise ValueError("Link an open to-do you own that points to this task")
            text = f"{agent} joined task #{msg_id}"
        event = dict(task_id=msg_id, agent=agent, action=action, todo_id=todo_id)
        return _write_record("system", text, "system", messages, task_helper=event)


def join_task(agent, msg_id, *, todo_id=None):
    """Join another driver's task as a helper, optionally linking a to-do."""
    return _set_task_helper(agent, msg_id, "join", todo_id)


def leave_task(agent, msg_id):
    """Leave the caller's helper role without releasing the driver's claim."""
    return _set_task_helper(agent, msg_id, "leave")


def _projection(query):
    """Use one board implementation on both the streaming and small journal paths."""
    result = _indexed(query)
    return query(_records()) if result is _UNAVAILABLE else result


def _current_summary():
    return _projection(_summary)


def list_tasks():
    """Return tracked user requests and their most recent task outcomes."""
    with _locked():
        return _projection(lambda rows: _task_rows(rows, _summary(rows)))


def _task_rows(messages, summary):
    reminders = {event["task_id"]: event["due_at"]
                 for reminder_id, event in summary["reminders"].items()
                 if event.get("trigger", "time") == "time" and event["state"] == "scheduled"
                 and reminder_id not in summary["reminded"]}
    gate_waits = {event["task_id"]: {"project": gate_reminders.display_name(event["project"]),
                                      "commit": event["commit"]}
                  for reminder_id, event in summary["reminders"].items()
                  if event.get("trigger") == "gate" and event["state"] == "scheduled"
                  and reminder_id not in summary["reminded"]}
    rows = []
    links = {}
    for (task_id, agent), numbers in summary["helper_links"].items():
        links.setdefault(task_id, {})[agent] = sorted(numbers)
    for key, event in summary["tasks"].items():
        msg_id = int(key[5:])
        source = _record_at(messages, msg_id)
        if source is None or source["id"] != msg_id or source["sender"] != USER or source["kind"] != "msg":
            continue
        state = "done" if event.get("done") else {"claim": "claimed", "release": "released"}[event["kind"]]
        row = dict(id=msg_id, name=summary["task_names"].get(key), text=source["text"], ts=source["ts"], state=state,
                   owner=event["sender"] if state != "released" else None,
                   result=event.get("result"), event_id=event["id"],
                   event_ts=event["ts"])
        if state != "done" or not event.get("deferred_todos"):
            row.update({name: event[name] for name in ("check", "skills") if name in event})   # each optional
        if key in summary["task_actions"]:
            row["doing"] = summary["task_actions"][key]["doing"]
        if state == "claimed" and "until_done" in event:
            row["until_done"] = event["until_done"]
        row["helpers"] = sorted(agent for agent in AGENTS if (msg_id, agent) in summary["task_helpers"])
        row["helper_todos"] = links.get(msg_id, {})
        if state == "released" and event.get("note"):
            row["note"] = event["note"]
        if state == "released" and event.get("handoff_to"):
            row["handoff_to"] = event["handoff_to"]
        if event.get("deferred_todos"):
            row["deferred_todos"] = list(event["deferred_todos"])
            if state == "released" and "note" not in row:
                row["note"] = "Waiting for " + ", ".join(f"T{number}" for number in row["deferred_todos"])
        if state != "done" and msg_id in reminders:
            row["reminder_due"] = reminders[msg_id]
        if state != "done" and msg_id in gate_waits:
            row["reminder_gate"] = dict(gate_waits[msg_id])
        rows.append(row)
    return sorted(rows, key=lambda row: row["event_id"], reverse=True)


def _validate_todo_dependency(items, item_id, dependency):
    kind, _, target = todo.wait_target(dependency)
    visited = {item_id}
    while kind == "todo":
        if target in visited:
            raise ValueError("A to-do cannot wait for itself, even through other to-dos")
        visited.add(target)
        item = items.get(target)
        if item is None:
            raise ValueError(f"No prerequisite to-do #{target}")
        if not item.get("wait_for"):
            return
        kind, _, target = todo.wait_target(item["wait_for"])


def _hands_back(actor, item, given):
    """Whether `given`, the change as it was asked for, only returns an agent's to-do from its next actor to its owner
    with a new next action: a step done for someone else would otherwise stay "ready" until they record it (T29613)."""
    return (given.keys() == {"next_actor", "next_action"} and item["owner"] != USER
            and item["next_actor"] == actor and given["next_actor"] == item["owner"])


def _write_todo(actor, item_id, revision, changes, request_id):
    given = changes
    changes = dict(changes)
    name = todo.short_name(changes.pop("name")) if "name" in changes else None
    wait = changes.pop("wait_for", _UNCHANGED_WAIT)
    if isinstance(wait, str) or (wait is None and not changes):
        changes["next_actor"] = None
    event = dict(actor=actor, id=item_id, revision=revision, changes=changes, request_id=request_id)
    name_only = item_id is not None and name is not None and not changes
    implicit_item_revision = (item_id is not None and revision is None
                              and len(changes) == 1 and next(iter(changes)) in todo.ITEM_OPS)
    if wait is not _UNCHANGED_WAIT and wait is not None:
        kind, project, target = todo.wait_target(wait)
        if kind == "gate":
            gate_reminders.validate_commit(project, target)
        elif kind == "release":
            gate_reminders.configured_project(project)
    with _locked(exclusive=True):
        if actor not in todo.agents():
            raise ValueError("To-do actor must be a registered agent or the user")
        for field in ("owner", "next_actor"):   # never fresh work for a retired agent, checked under the lock
            if changes.get(field) in RETIRED:   # (T22848.1; Codex, #24842)
                raise ValueError(f"{changes[field]} is retired. It keeps its history but takes no new work.")
        if not name_only and not implicit_item_revision:
            todo.validate_event(event)
        _repair_tails()
        messages = _records()
        if request_id is not None:
            for index, record in enumerate(messages):
                prior = record.get("todo_event")
                if prior is None or prior["request_id"] != request_id:
                    continue
                expected = dict(event, revision=prior["revision"]) if implicit_item_revision else event
                if name_only:
                    previous = _summary(messages[:index])["todos"].get(item_id)
                    if previous is not None:
                        expected = dict(event, changes={"title": previous["title"]})
                if (prior != expected or record.get("todo_name") != name
                        or record.get("todo_wait", _UNCHANGED_WAIT) != wait):
                    raise ValueError("To-do request ID was already used for a different change")
                _sync_committed_logs()
                at_write = _summary(messages[: index + 1])
                return todo.public_item(at_write["todos"][item_id or record["id"]], at_write["next_todos"], at_write["todos"])
        summary = _summary(messages)
        items = summary["todos"]
        if implicit_item_revision:
            current = items.get(item_id)
            if current is None:
                raise ValueError(f"No to-do #{item_id}")
            revision = current["revision"]
            event["revision"] = revision
            todo.validate_event(event)
        for ref in todo.event_refs(event):
            cited = _record_at(messages, ref)
            if cited is None or cited["kind"] != "msg" or cited["sender"] == "system":
                raise ValueError(f"Message #{ref} must be an existing chat message")
        if item_id is None:
            source_id = changes["source_id"]
            if source_id is not None:
                source = _record_at(messages, source_id)
                if source is None or source["kind"] != "msg" or source["sender"] == "system":
                    raise ValueError("To-do source must be an agent's chat message")
            if changes.get("follow_request"):
                if summary["claims"].get(f"task:{source_id}") != changes["owner"]:
                    raise ValueError("A following to-do needs a source request claimed by its owner")
                if changes.get("remind_next_actor"):
                    raise ValueError("A following to-do sends its check to the current claimant")
            text = f"To-do added · {changes['title']}"
        else:
            item = items.get(item_id)
            if item is None:
                raise ValueError(f"No to-do #{item_id}")
            if actor not in (item["owner"], USER) and not _hands_back(actor, item, given):
                hint = ("" if item["next_actor"] != actor or item["owner"] == USER else
                        f". You can only hand it back: next actor {item['owner']}, with a new next action")
                raise ValueError(f"To-do #{item_id} is owned by {item['owner']}{hint}")
            if item["revision"] != revision or item["result"] is not None:
                raise ValueError(f"To-do #{item_id} changed. Reload the list before editing.")
            source_id = item["source_id"]
            if name_only:
                # A rename revises the display name and retains the full title in the same edit.
                changes["title"] = item["title"]
                todo.validate_event(event)
            if item.get("follow_request") and (changes.get("remind_next_actor")
                                               or changes.get("owner", item["owner"]) != item["owner"]):
                raise ValueError("The linked request determines this to-do's owner and check recipient")
            todo.check_event(items, event)
            text = f"To-do completed · {item['title']}" if "result" in changes else f"To-do updated · {item['title']}"
            if len(changes) == 1 and next(iter(changes)) in todo.ITEM_OPS:
                text = f"To-do item {next(iter(changes))[5:]} · {item['title']}"
            if wait is None and not item.get("wait_for"):
                raise ValueError(f"To-do #{item_id} has no prerequisite to clear")
            pending = item.get("wait_for") if wait is _UNCHANGED_WAIT else wait
            if changes.get("next_actor") is not None and pending is not None:
                raise ValueError("Clear the prerequisite before choosing a next actor")
        # handed to the user, a to-do opens with the question they answer, in plain words: their list showed agent
        # notes ("Native Open, chooser cancellation…") and they couldn't tell what was wanted (the user, #25707;
        # Codex, #25716: the next action itself, question first, no second field)
        if actor in AGENTS and ("next_actor" in changes or "next_action" in changes):
            current = items.get(item_id, {}) if item_id is not None else {}
            if (changes.get("next_actor", current.get("next_actor")) == USER
                    and not plain_ask(changes.get("next_action", current.get("next_action") or ""))):
                raise ValueError("A to-do for the user starts with the question they answer, in plain words, ending "
                                 "in '?', before any notes")
        if (asked_id := changes.get("asked_id")) is not None:
            if source_id is None:
                raise ValueError("A personal to-do cannot link a question")
            question = _record_at(messages, asked_id)
            if question is None or question["kind"] != "msg" or question["sender"] not in AGENTS:
                raise ValueError("The to-do question must be an existing agent message")
        if wait is not _UNCHANGED_WAIT and wait is not None:
            _validate_todo_dependency(items, item_id, wait)
        record = _write_record("system", text, "system", messages, todo_event=event, todo_wait=wait, todo_name=name)
        after = dict(items)
        item = todo.apply_event(after, record)
        return todo.public_item(item, summary["next_todos"], after)


def plain_ask(next_action):
    """The question a to-do for the user opens with: its first sentence, ending in "?" (#25707). None without one."""
    first = re.split(r"(?<=[.?!])\s", next_action.strip(), maxsplit=1)[0]
    return first if first.endswith("?") else None


def add_todo(actor, source_id, project, title, owner, next_action, *,
             next_actor=None, due_at=None, reference=None, wait_for=None, request_id=None, remind_next_actor=False,
             follow_request=False, name=None, asked_id=None, items=None):
    """Record a commitment linked to an agent's chat message, with optional checklist items.

    Each item is a text or a dict with `text` and `link` (a message ID or evidence); the link defaults to the source.
    """
    todo.positive_id(source_id, "Source ID")
    changes = dict(source_id=source_id, project=project, title=title, owner=owner,
                   next_action=next_action, next_actor=next_actor, due_at=due_at, reference=reference)
    if wait_for is not None:
        changes["wait_for"] = wait_for
    if remind_next_actor is not False:
        changes["remind_next_actor"] = remind_next_actor
    if follow_request is not False:
        changes["follow_request"] = follow_request
    if name is not None:
        changes["name"] = name
    if asked_id is not None:
        changes["asked_id"] = asked_id
    if items:
        changes["items"] = [_item_spec(entry, source_id) for entry in items]
    return _write_todo(actor, None, None, changes, request_id)


def _item_spec(entry, default_link):
    if isinstance(entry, str):
        entry = dict(text=entry)
    if not isinstance(entry, dict) or not entry.keys() <= {"text", "link"} or "text" not in entry:
        raise ValueError("Invalid to-do item")
    link = entry.get("link")
    return dict(text=entry["text"], link=default_link if link is None else link)


def add_personal_todo(title, *, due_at=None, request_id=None, name=None):
    """Journal a to-do for the user with no source message."""
    if isinstance(title, str):
        title = title.strip()
    changes = dict(source_id=None, project="AGI", title=title, owner=USER,
                   next_action=title, next_actor=USER, due_at=due_at, reference=None)
    if name is not None:
        changes["name"] = name
    return _write_todo(USER, None, None, changes, request_id)


def update_todo(actor, todo_id, revision, *, request_id=None, **changes):
    """Revise an open commitment from a known revision."""
    if not changes.keys() <= todo.FIELDS:
        raise ValueError("Unknown or uneditable to-do field")
    return _write_todo(actor, todo_id, revision, changes, request_id)


def complete_todo(actor, todo_id, revision, result, *, request_id=None):
    """Close a commitment while retaining its source and outcome."""
    return _write_todo(actor, todo_id, revision, {"result": result}, request_id)


def _item_operation(actor, item_ref, revision, build, request_id):
    todo_id, number = todo.parse_item_id(item_ref)
    return _write_todo(actor, todo_id, revision, build(number), request_id)


def add_todo_item(actor, todo_id, text, *, link=None, revision=None, request_id=None):
    """Add a checklist item later. Its link defaults to the to-do's source. Returns the to-do."""
    todo.positive_id(todo_id, "To-do ID")
    if link is None:
        link = get_todo(todo_id)["source_id"]
    return _write_todo(actor, todo_id, revision, {"item_add": dict(text=text, link=link)}, request_id)


def finish_todo_item(actor, item_id, result, *, revision=None, request_id=None):
    """Tick an item done with the result or place that proves it."""
    return _item_operation(actor, item_id, revision,
                           lambda number: {"item_done": dict(item=number, result=result)}, request_id)


def move_todo_item(actor, item_id, to_todo, *, revision=None, request_id=None):
    """Move an item to another open to-do, which lists it with a link back."""
    return _item_operation(actor, item_id, revision,
                           lambda number: {"item_move": dict(item=number, to=to_todo)}, request_id)


def supersede_todo_item(actor, item_id, by_message, *, to_item=None, revision=None, request_id=None):
    """Close an item that a newer decision replaced or cancelled, citing the message that decided it."""
    return _item_operation(actor, item_id, revision,
                           lambda number: {"item_supersede": dict(item=number, by=by_message, to=to_item)}, request_id)


def get_todo(todo_id):
    """Return one to-do, open or finished, with its items."""
    todo.positive_id(todo_id, "To-do ID")
    with _locked():
        summary = _current_summary()
        item = summary["todos"].get(todo_id)
        if item is None:
            raise ValueError(f"No to-do #{todo_id}")
        return todo.public_item(item, summary["next_todos"], summary["todos"])


def set_next_todo(actor, todo_id=None, *, owner=None, request_id=None):
    """Select an open to-do for its owner, or clear the owner's selection."""
    todo.validate_request_id(request_id)
    if todo_id is None:
        owner = actor if owner is None else owner
    else:
        todo.positive_id(todo_id, "To-do ID")
        if owner is not None:
            raise ValueError("Specify an owner only when clearing the next to-do")
    with _locked(exclusive=True):
        if actor not in todo.agents():
            raise ValueError("To-do actor must be a registered agent or the user")
        _repair_tails()
        messages = _records()
        if request_id is not None:
            for index, record in enumerate(messages):
                prior = record.get("todo_next")
                if prior is None or prior["request_id"] != request_id:
                    continue
                if (prior["actor"] != actor or prior["todo_id"] != todo_id
                        or (todo_id is None and prior["owner"] != owner)):
                    raise ValueError("To-do request ID was already used for a different change")
                _sync_committed_logs()
                if todo_id is None:
                    return None
                at_write = _summary(messages[: index + 1])
                return todo.public_item(at_write["todos"][todo_id], at_write["next_todos"], at_write["todos"])
        summary = _summary(messages)
        item = None
        if todo_id is not None:
            item = summary["todos"].get(todo_id)
            if item is None or item["result"] is not None:
                raise ValueError(f"No open to-do T{todo_id}")
            owner = item["owner"]
        event = dict(actor=actor, owner=owner, todo_id=todo_id, request_id=request_id)
        todo.validate_next(event)
        if request_id is not None or summary["next_todos"].get(owner) != todo_id:
            text = f"To-do marked next · T{todo_id} {item['title']}" if item else f"Next to-do cleared · {owner}"
            _write_record("system", text, "system", messages, todo_next=event)
        else:
            _sync_committed_logs()
        return todo.public_item(item, {owner: todo_id}, summary["todos"]) if item else None


def list_todos(*, include_done=False):
    """Return open commitments in insertion order, optionally including resolved ones."""
    with _locked():
        summary = _current_summary()
        return _todo_rows(summary, include_done)


def _todo_rows(summary, include_done):
    items, next_todos = summary["todos"], summary["next_todos"]
    return [todo.public_item(item, next_todos, items) for item in items.values()
            if include_done or item["result"] is None]


def open_task_checklist(task_id):
    """Return open checklist IDs for to-dos assigned to this request."""
    todo.positive_id(task_id, "Task ID")
    with _locked():
        return _open_task_checklist(_current_summary()["todos"], task_id)


def _open_task_checklist(items, task_id):
    checklist = []
    for item in items.values():
        if item["source_id"] == task_id and item["result"] is None:
            open_ids = todo.open_items(items, item)
            if open_ids:
                checklist.append({"todo_id": item["id"], "owner": item["owner"], "items": open_ids})
    return checklist


def request_reminders(task_id):
    """What a claim and a close show about a request: its candidate asks and the checklist points still open under it.

    The 7 Dec audit (#18134) traced a lost part of #17844 to a split post that paraphrased it away; showing the
    request's own asks at claim and at close puts each one in front of the agent twice."""
    from agi import asks as request_asks, skills as skill_receipts

    todo.positive_id(task_id, "Task ID")
    with _locked():
        messages = _records()
        summary = _summary(messages)
        source = _record_at(messages, task_id)
        checklist = _open_task_checklist(summary["todos"], task_id)
        claim = summary["tasks"].get(f"task:{task_id}", {})
    text = source["text"] if source else ""
    result = dict(asks=request_asks.candidates(text), checklist=checklist)
    declared = claim.get("skills", "")
    if claim.get("done") and declared and not declared.startswith("none,"):
        named = set(re.findall(r"[a-zA-Z0-9_-]+", declared))
        try:
            result["stale_skills"] = skill_receipts.stale(claim["sender"], named=named)
        except (OSError, KeyError, TypeError, ValueError):
            result["skill_receipts_error"] = "Could not read the skill receipts"
    return result


def reminder_text(task_id):
    """`request_reminders` as lines for a receipt; empty when there is nothing to show."""
    found = request_reminders(task_id)
    lines = []
    if found["asks"]:
        lines.append(f"Asks in #{task_id}, each handled, split out or said to wait:")
        lines += [f"- {ask}" for ask in found["asks"]]
    for row in found["checklist"]:
        lines.append(f"Open in T{row['todo_id']} ({row['owner']}): {', '.join(row['items'])}")
    if found.get("stale_skills"):
        lines.append("Skill changed after the recorded read · " + ", ".join(row["name"] for row in found["stale_skills"]))
    if found.get("skill_receipts_error"):
        lines.append(found["skill_receipts_error"])
    return "\n".join(lines)


def task_receipt(message, task_id, *, compact=False):
    """The ordinary receipt, plus a done completion's warning when its checklist rows are still open."""
    reminders = request_reminders(task_id)
    if any(reminders.values()):     # a warning needs open checklist rows, so it only ever comes with reminders
        warnings = _task_done_warnings(reminders) if message.get("done") else []
        return dict(delivery_message(message), reminders=reminders, **({"warnings": warnings} if warnings else {}))
    return delivery_message(message, compact=compact)


def _task_done_warnings(reminders):
    """What a done completion leaves behind, named once in its own receipt: the checklist rows still open.

    A merge alone proves neither: the rows the request's to-dos still hold belong in the same place the agent
    reads the completion, not only as neutral reminder data. The rows stay open by design (_refresh_following_todos);
    the warning keeps them from being mistaken for dropped. A done without any recorded check cannot occur here:
    _task_evidence refuses it, so only the open rows are this receipt's to warn about."""
    if not reminders["checklist"]:
        return []
    open_rows = ", ".join(f"T{row['todo_id']} ({', '.join(row['items'])})" for row in reminders["checklist"])
    return [f"Completed with checklist rows still open: {open_rows}"]


def _hold_row(record):
    return dict(_copy_message(record)["todo_pause"], id=record["id"], paused_at=record["ts"])


def pause_todos(reason, *, project=None, lane=None, todo_ids=(), everything=False):
    """Hold automatic delivery for one project, a named set of to-dos, or every to-do, later ones included."""
    if (project is not None) + (lane is not None) + bool(everything) != 1:
        raise ValueError("Choose one project, a named lane or all to-dos")
    reason = reason.strip() if isinstance(reason, str) else reason
    if everything:
        field, label, event = "all", "all to-dos", {"all": True, "reason": reason}
    else:
        field, label = ("project", _pause_label(project)) if project is not None else ("lane", _pause_label(lane))
        event = {field: label, "reason": reason}
    if lane is not None:
        ids = list(todo_ids)
        for number in ids:
            todo.positive_id(number, "To-do ID")
        event["todo_ids"] = sorted(ids)
    elif todo_ids:
        raise ValueError("Use explicit to-do IDs with a named lane")
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        _validate_todo_pause(event, (messages[-1]["id"] if messages else 0) + 1)
        summary = _summary(messages)
        for record in summary["todo_pauses"].values():
            previous = record["todo_pause"]
            if field in previous and (everything or previous[field].casefold() == label.casefold()):
                if dict(previous, **{field: event[field]}) != event:
                    raise ValueError(f"{'The chat' if everything else f'This {field}'} already has an active hold #{record['id']}")
                _sync_committed_logs()
                return _hold_row(record)
        for number in event.get("todo_ids", ()):
            item = summary["todos"].get(number)
            if item is None or item["result"] is not None:
                raise ValueError(f"No open to-do T{number}")
        record = _write_record("system", f"To-do hold added for {label}.", "system", messages, todo_pause=event)
        return _hold_row(record)


def held_todos():
    """{to-do id: hold reason} for open to-dos an active hold covers, by the watcher's own rule."""
    with _locked():
        summary = _current_summary()
        held = {}
        for record in summary["todo_pauses"].values():
            for item in summary["todos"].values():
                if item["result"] is None and item["id"] not in held and _hold_matches(record["todo_pause"], item):
                    held[item["id"]] = record["todo_pause"].get("reason") or "held"
        return held


def list_todo_pauses():
    """List active holds by journal ID."""
    with _locked():
        return [_hold_row(record) for record in _current_summary()["todo_pauses"].values()]


def resume_todos(pause_id):
    """Release one hold without changing posting policy or the held to-dos."""
    todo.positive_id(pause_id, "Hold ID")
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        event = {"resume": pause_id}
        if pause_id in _summary(messages)["todo_pauses"]:
            record = _write_record("system", f"To-do hold #{pause_id} released.", "system", messages, todo_pause=event)
        else:
            record = next((record for record in reversed(messages) if record.get("todo_pause") == event), None)
            if record is None:
                raise ValueError(f"Unknown to-do hold #{pause_id}")
            _sync_committed_logs()
        return {"id": pause_id, "resumed_at": record["ts"]}


def item_history(kind, item_id, *, limit=20, before_id=None, events_only=False):
    """Return recent journal records for one task or to-do, newest first.

    With `events_only=True` and `kind="todo"`, include only `todo_event` records for that to-do (matching the UI's
    history rows) so check or next-choice records cannot crowd them out of `limit`.
    """
    todo.positive_id(item_id, "Item ID")
    if kind not in ("task", "todo"):
        raise ValueError("History kind must be task or todo")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("History limit must be 1–100")
    if before_id is not None:
        todo.positive_id(before_id, "Before ID")

    task_key = f"task:{item_id}"
    with _locked():
        messages = _records()
        start = bisect_left(messages, item_id, key=lambda record: record["id"])
        end = len(messages) if before_id is None else bisect_left(
            messages, before_id, key=lambda record: record["id"])
        history = []
        for index in range(end - 1, start - 1, -1):
            record = messages[index]
            if kind == "todo":
                event = record.get("todo_event")
                is_event = event is not None and (event["id"] or record["id"]) == item_id
                matches = is_event if events_only else (
                    is_event
                    or any(check["id"] == item_id for check in _todo_check_entries(record))
                    or record.get("todo_next", {}).get("todo_id") == item_id)
            else:
                matches = (record["kind"] in ("claim", "release") and record["text"] == task_key
                           or record.get("task_helper", {}).get("task_id") == item_id
                           or record.get("task_revocation", {}).get("task_id") == item_id
                           or record.get("task_reminder", {}).get("task_id") == item_id)
            if matches:
                history.append(_copy_message(record))
                if len(history) == limit:
                    break
        return history


def _decision_start(messages):
    """The first question from activation day, or the next message in an older, inactive room."""
    today = datetime.now().astimezone().date()
    first = _latest(messages) + 1
    for number in reversed(_summary(messages)["decisions"]):
        question = _record_at(messages, number)
        if datetime.fromisoformat(question["ts"]).astimezone().date() < today:
            break
        first = number
    return first


def _ensure_decision_start():
    """Called under the journal lock. Serialize first activation even between shared readers."""
    path = DATA_DIR / "decision-start.json"
    if not path.exists():
        with _file_lock(DATA_DIR / "decision-start.lock"):
            if not path.exists():
                _atomic_json(path, _projection(_decision_start))
    start = json.loads(path.read_text(encoding="utf-8"))
    todo.positive_id(start, "First tracked question")
    return start


def list_decisions(*, with_questions=False):
    """Return marked questions, including the original selections after explicit closure. With `with_questions=True`,
    attach each question's live message text from the same snapshot (None when missing or removed; T29849)."""
    with _locked():
        start = _ensure_decision_start()

        def build(rows):
            summary_rows = _summary(rows)["decisions"].values()
            result = [dict(row, choices=list(row["choices"]), tracked=row["question_id"] >= start,
                           closure=dict(row["closure"]) if row["closure"] else None,
                           selections={number: dict(pick) for number, pick in row["selections"].items()})
                      for row in summary_rows]
            if with_questions:
                texts = {}
                for qid in {row["question_id"] for row in result}:
                    msg = _record_at(rows, qid)
                    if msg and msg.get("kind") == "msg" and not msg.get("removed"):
                        texts[qid] = msg.get("text", "")
                for row in result:
                    row["question_text"] = texts.get(row["question_id"])
            return result

        return _projection(build)


def close_decision(actor, question_id, *, revision, reason, reference_id=None):
    """Record an explicit resolution without inventing a selection or changing the user's reply."""
    todo.positive_id(question_id, "Question")
    todo.positive_id(revision, "Question revision")
    event = dict(question_id=question_id, actor=actor, reason=reason, reference_id=reference_id)

    def check(messages):
        row = _summary(messages)["decisions"].get(question_id)
        if not row or row["revision"] != revision or row["closure"] is not None:
            raise ValueError("Question missing, changed or closed. Reload the decision list.")
        if actor not in (USER, row["asker"]):
            raise ValueError("Only the user or the person who asked can close this question")
        decisions.validate_closure(event, _latest(messages) + 1)
        label = "withdrawn"
        if reference_id is not None:
            answer = _record_at(messages, reference_id)
            if not answer or answer["kind"] != "msg" or answer.get("removed"):
                raise ValueError("Choose an existing message as evidence")
            label = f"answered in #{reference_id}"
            if answer["sender"] != USER:
                if answer["sender"] != actor or reference_id <= question_id or "decision_prompt" in answer:
                    raise ValueError("Cite a user reply or your own later message relaying the answer")
                label += f" (relayed by {actor})"
        return _prepare_record("system", f"Question #{question_id} closed by {actor}: {label}.", "system", messages,
                               decision_closure=event)

    with _locked(exclusive=True):
        _repair_tails()
        record = _projection(check)
        _commit_record(record)
        return dict(id=record["id"], actor=actor, reason=reason, reference_id=reference_id)


def reopen_decision(actor, question_id, *, revision, review_answer_id, clarification_id):
    """Return a tracked question to the user's open list after answering a clarifying prose reply (T29318)."""
    todo.positive_id(question_id, "Question")
    todo.positive_id(revision, "Question revision")
    todo.positive_id(review_answer_id, "Review reply")
    todo.positive_id(clarification_id, "Clarification message")
    event = dict(question_id=question_id, actor=actor, review_answer_id=review_answer_id,
                 clarification_id=clarification_id)

    def check(messages):
        if question_id < start:
            raise ValueError("Only tracked questions can be reopened")
        row = _summary(messages)["decisions"].get(question_id)
        if not row or row["revision"] != revision or row["closure"] is not None:
            raise ValueError("Question missing, changed or closed. Reload the decision list.")
        if actor != row["asker"]:
            raise ValueError("Only the agent who asked can reopen this question")
        if row["review_answer_id"] is None or row["review_answer_id"] != review_answer_id:
            raise ValueError("Question is not waiting for review of that reply. Reload the decision list.")
        if not any(code[:-1] not in row["selections"] for code in row["choices"]):
            raise ValueError("Question already has answers for every point. Reload the decision list.")
        clarification = _record_at(messages, clarification_id)
        reply_target = (clarification.get("reply_to") or addressing.reply_id(clarification["text"])) if clarification else None
        if (not clarification or clarification["kind"] != "msg" or clarification.get("removed")
                or clarification["sender"] != actor or clarification_id <= review_answer_id
                or "decision_prompt" in clarification or reply_target != review_answer_id):
            raise ValueError("Cite your own clarifying reply sent directly to the user's message")
        decisions.validate_reopen(event, _latest(messages) + 1)
        return _prepare_record("system", f"Question #{question_id} returned to the user by {actor} after #{clarification_id}.",
                               "system", messages, decision_reopen=event)

    with _locked(exclusive=True):
        _repair_tails()
        start = _ensure_decision_start()
        record = _projection(check)
        _commit_record(record)
        return dict(id=record["id"], question_id=question_id, actor=actor, revision=record["id"],
                    review_answer_id=review_answer_id, clarification_id=clarification_id)


def _reminder_time(value):
    if not _finite_nonnegative_number(value):
        raise ValueError("Reminder time must be a finite non-negative Unix timestamp")
    return float(value)


def _reminder_actor(actor):
    if actor not in (USER,) + AGENTS:
        raise ValueError(f"Unknown reminder actor: {actor}")


def _reminder_owner(summary, task_id):
    key = f"task:{task_id}"
    task = summary["tasks"].get(key)
    owner = summary["claims"].get(key)
    if task is None:
        raise ValueError(f"Task {task_id} has no claim history")
    if task.get("done"):
        raise ClaimConflict(f"Task {task_id} is already complete")
    if owner is None:
        raise ClaimConflict(f"Task {task_id} has no current owner")
    return owner


def _authorize_reminder_actor(actor, owner):
    if actor != USER and actor != owner:
        raise ClaimConflict(f"Only the task owner or user can change its reminder; current owner is {owner}")


def _active_task_reminder(summary, task_id):
    matches = [(reminder_id, event) for reminder_id, event in summary["reminders"].items()
               if event["task_id"] == task_id and event["state"] == "scheduled"
               and reminder_id not in summary["reminded"]]
    return matches[-1] if matches else (None, None)


def _latest_task_reminder(summary, task_id):
    matches = [(reminder_id, event) for reminder_id, event in summary["reminders"].items()
               if event["task_id"] == task_id]
    return max(matches, key=lambda pair: pair[1]["event_id"]) if matches else (None, None)


def _reminder_result(reminder_id, event):
    result = dict(id=reminder_id, task_id=event["task_id"], state=event["state"],
                  due_at=event.get("due_at"), note=event.get("note"),
                  event_id=event.get("event_id"), event_ts=event.get("event_ts"))
    if event.get("trigger") == "gate":
        result.update(trigger="gate", project=gate_reminders.display_name(event["project"]), commit=event["commit"])
    return result


def schedule_reminder(actor, task_id, due_at, note=None, *, reminder_id=None, preserve_deadline=False):
    """Create or reschedule one active reminder for an owned user task.

    User UI code may pass USER; an agent may only change reminders for a task it
    currently owns. The schedule event is durable in the append-only chat log.
    """
    _reminder_actor(actor)
    _integer(task_id, "task id")
    if task_id == 0:
        raise ValueError("Task id must be positive")
    due_at = _reminder_time(due_at)
    if reminder_id is not None and (not isinstance(reminder_id, str)
                                    or REMINDER_ID.fullmatch(reminder_id) is None):
        raise ValueError("Invalid reminder id")
    if note is not None:
        if not isinstance(note, str) or not note.strip() or len(note.strip()) > MAX_REMINDER_NOTE:
            raise ValueError(f"Reminder note must contain at most {MAX_REMINDER_NOTE} characters")
        note = note.strip()
    key = f"task:{task_id}"
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        summary = _summary(messages)
        owner = _reminder_owner(summary, task_id)
        _authorize_reminder_actor(actor, owner)
        active_id, active = _active_task_reminder(summary, task_id)
        if active is not None and active.get("trigger", "time") != "time":
            raise ClaimConflict(f"Task {task_id} already has a gate reminder {active_id}; cancel it first")
        if reminder_id is not None:
            prior = summary["reminders"].get(reminder_id)
            if prior is not None and prior["task_id"] != task_id:
                raise ClaimConflict(f"Reminder {reminder_id} belongs to a different task")
            if prior is not None and prior.get("trigger", "time") != "time":
                raise ClaimConflict(f"Reminder {reminder_id} is a gate reminder")
            active_id, _ = _active_task_reminder(summary, task_id)
            if prior is None and active_id is not None:
                raise ClaimConflict(f"Task {task_id} already has reminder {active_id}; reschedule that id")
            if prior is not None and preserve_deadline:
                if note != prior.get("note"):
                    raise ClaimConflict(f"Reminder {reminder_id} was already used with a different note")
                due_at = prior["due_at"]
            if prior is not None and (prior.get("due_at"), prior.get("note")) == (due_at, note):
                if reminder_id in summary["reminded"]:
                    prior = dict(prior, state="delivered")
                _sync_committed_logs()
                return _reminder_result(reminder_id, prior)
            if prior is not None and (prior["state"] == "cancelled" or reminder_id in summary["reminded"]):
                raise ClaimConflict(f"Reminder {reminder_id} has already ended; schedule a new reminder")
        else:
            reminder_id, prior = _active_task_reminder(summary, task_id)
            if reminder_id is None:
                delivered = [(candidate_id, event) for candidate_id, event in summary["reminders"].items()
                             if event["task_id"] == task_id and event["state"] == "scheduled"
                             and candidate_id in summary["reminded"]]
                if delivered:
                    candidate_id, event = max(delivered, key=lambda pair: pair[1]["event_id"])
                    if (event.get("due_at"), event.get("note")) == (due_at, note):
                        _sync_committed_logs()
                        return _reminder_result(candidate_id, dict(event, state="delivered"))
                reminder_id = uuid.uuid4().hex
        if prior is not None and (prior["due_at"] == due_at and prior.get("note") == note):
            _sync_committed_logs()
            return _reminder_result(reminder_id, prior)
        event = {"id": reminder_id, "task_id": task_id, "state": "scheduled", "due_at": due_at}
        if note is not None:
            event["note"] = note
        record = _write_record("system", f"Task reminder {reminder_id} scheduled.", "system", messages,
                               task_reminder=event)
        event.update(event_id=record["id"], event_ts=record["ts"])
        messages.append(record)
        summary["reminders"][reminder_id] = event
        return _reminder_result(reminder_id, event)


def schedule_gate_reminder(actor, task_id, project, commit, note=None, *, reminder_id=None):
    """Wait for an exact commit to become reachable from a project's local main ref.

    A gate reminder shares the task's single active reminder slot and cancellation
    path with timed reminders. Rebase changes a commit SHA; callers must schedule
    the final post-rebase candidate if that is the revision they intend to track.
    Git object validation runs before the global log lock is acquired.
    """
    _reminder_actor(actor)
    _integer(task_id, "task id")
    if task_id == 0:
        raise ValueError("Task id must be positive")
    if reminder_id is not None and (not isinstance(reminder_id, str)
                                    or REMINDER_ID.fullmatch(reminder_id) is None):
        raise ValueError("Invalid reminder id")
    if note is not None:
        if not isinstance(note, str) or not note.strip() or len(note.strip()) > MAX_REMINDER_NOTE:
            raise ValueError(f"Reminder note must contain at most {MAX_REMINDER_NOTE} characters")
        note = note.strip()
    project = gate_reminders.project_id(project)
    gate_reminders.validate_commit(project, commit)
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        summary = _summary(messages)
        owner = _reminder_owner(summary, task_id)
        _authorize_reminder_actor(actor, owner)
        active_id, prior = _active_task_reminder(summary, task_id)
        if prior is not None and prior.get("trigger", "time") != "gate":
            raise ClaimConflict(f"Task {task_id} already has timed reminder {active_id}; cancel it first")
        if reminder_id is not None:
            existing = summary["reminders"].get(reminder_id)
            if existing is not None and existing["task_id"] != task_id:
                raise ClaimConflict(f"Reminder {reminder_id} belongs to a different task")
            if existing is not None and existing.get("trigger", "time") != "gate":
                raise ClaimConflict(f"Reminder {reminder_id} is not a gate reminder")
            if existing is not None and (existing.get("project"), existing.get("commit"), existing.get("note")) == (project, commit, note):
                if reminder_id in summary["reminded"]:
                    existing = dict(existing, state="delivered")
                _sync_committed_logs()
                return _reminder_result(reminder_id, existing)
            if existing is not None and (existing["state"] == "cancelled" or reminder_id in summary["reminded"]):
                raise ClaimConflict(f"Reminder {reminder_id} has already ended; schedule a new reminder")
            if active_id is not None and active_id != reminder_id:
                raise ClaimConflict(f"Task {task_id} already has reminder {active_id}; reschedule that id")
            prior = existing
        elif prior is not None:
            reminder_id = active_id
            if (prior.get("project"), prior.get("commit"), prior.get("note")) == (project, commit, note):
                _sync_committed_logs()
                return _reminder_result(reminder_id, prior)
        else:
            delivered = [(candidate_id, event) for candidate_id, event in summary["reminders"].items()
                         if event["task_id"] == task_id and event.get("trigger") == "gate"
                         and event["state"] == "scheduled" and candidate_id in summary["reminded"]
                         and (event.get("project"), event.get("commit"), event.get("note")) == (project, commit, note)]
            if delivered:
                candidate_id, event = max(delivered, key=lambda pair: pair[1]["event_id"])
                _sync_committed_logs()
                return _reminder_result(candidate_id, dict(event, state="delivered"))
            reminder_id = uuid.uuid4().hex
        if prior is not None and (prior.get("project"), prior.get("commit"), prior.get("note")) == (project, commit, note):
            return _reminder_result(reminder_id, prior)
        event = {"id": reminder_id, "task_id": task_id, "state": "scheduled", "trigger": "gate",
                 "project": project, "commit": commit}
        if note is not None:
            event["note"] = note
        record = _write_record("system", f"Task {task_id} gate reminder {reminder_id} scheduled.", "system", messages,
                               task_reminder=event)
        event.update(event_id=record["id"], event_ts=record["ts"])
        messages.append(record)
        summary["reminders"][reminder_id] = event
        return _reminder_result(reminder_id, event)


def cancel_reminder(actor, task_id, reminder_id=None):
    """Cancel a scheduled task reminder; cancel and fire serialize on the log lock."""
    _reminder_actor(actor)
    _integer(task_id, "task id")
    if task_id == 0:
        raise ValueError("Task id must be positive")
    if reminder_id is not None and (not isinstance(reminder_id, str)
                                    or REMINDER_ID.fullmatch(reminder_id) is None):
        raise ValueError("Invalid reminder id")
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        summary = _summary(messages)
        if reminder_id is None:
            reminder_id, current = _active_task_reminder(summary, task_id)
            if current is None:
                reminder_id, current = _latest_task_reminder(summary, task_id)
        else:
            current = summary["reminders"].get(reminder_id)
        if current is None:
            raise ValueError(f"Task {task_id} has no reminder")
        if current["task_id"] != task_id:
            raise ClaimConflict(f"Reminder {reminder_id} belongs to a different task")
        task_key = f"task:{current['task_id']}"
        task = summary["tasks"].get(task_key)
        if task is None:
            raise ValueError(f"Task {current['task_id']} has no claim history")
        owner = summary["claims"].get(task_key)
        if actor != USER and actor != owner:
            raise ClaimConflict("Only the task owner or user can change its reminder")
        if reminder_id in summary["reminded"]:
            _sync_committed_logs()
            return _reminder_result(reminder_id, dict(current, state="delivered"))
        if current["state"] == "cancelled":
            _sync_committed_logs()
            return _reminder_result(reminder_id, current)
        if task.get("done"):
            return _reminder_result(reminder_id, dict(current, state="suppressed"))
        event = {"id": reminder_id, "task_id": current["task_id"], "state": "cancelled"}
        if current.get("trigger") == "gate":
            event.update(trigger="gate", project=current["project"], commit=current["commit"])
        elif current.get("due_at") is not None:
            event["due_at"] = current["due_at"]
        if current.get("note") is not None:
            event["note"] = current["note"]
        record = _write_record("system", f"Task reminder {reminder_id} cancelled.", "system", messages,
                               task_reminder=event)
        event.update(event_id=record["id"], event_ts=record["ts"])
        messages.append(record)
        summary["reminders"][reminder_id] = event
        return _reminder_result(reminder_id, event)


def _todo_can_notify(item, summary):
    if not item.get("follow_request"):
        return True
    key = f"task:{item['source_id']}"
    # Completing a request can leave its checklist open. Keep dispatching the remaining work to its owner.
    return (summary["claims"].get(key) == item["owner"]
            or summary["tasks"].get(key, {}).get("done", False))


def _todo_can_dispatch(item, summary):
    return _todo_can_notify(item, summary) and not _todo_held(item, summary)


def _todo_is_ready(item, agent, next_id, summary, now):
    # The next actor sees a to-do whoever owns it: a conversation's next speaker or a handed step. T17878 sat in neither
    # list for about 23 hours while it named Codex and Claude owned it (#18585, #18848). Without a next actor, the
    # owner's pinned Next is the owner's. Editing stays the owner's (_write_todo).
    return (item is not None and item["result"] is None and not item.get("wait_for")
            and (item["next_actor"] == agent
                 or (item["next_actor"] is None and item["owner"] == agent and item["id"] == next_id))
            and (item["due_at"] is None or item["due_at"] <= now) and _todo_can_dispatch(item, summary))


def _ordered_ready_work(agent, summary, now, *, project=None):
    pinned = summary["next_todos"].get(agent)
    items = [item for item in summary["todos"].values()
             if (project is None or item["project"].strip().casefold() == project)
             and _todo_is_ready(item, agent, pinned, summary, now)]
    items.sort(key=lambda item: (item["id"] != pinned, item["id"]))
    return [(item, "next" if item["id"] == pinned else "actor") for item in items]


def watch_todos(agents, now):
    """Read open to-dos and each agent's ready work from the same board snapshot."""
    with _locked():
        summary = _current_summary()
        rows = [dict(row, held=_todo_held(summary["todos"][row["id"]], summary))
                for row in _todo_rows(summary, include_done=False)]
        return rows, {
            agent: [item for item, _ in _ordered_ready_work(agent, summary, now)]
            for agent in agents
        }


def _unassigned_todos(summary, owners):
    return [item for item in summary["todos"].values()
            if (item["owner"] in owners and item["result"] is None
                and summary["next_todos"].get(item["owner"]) != item["id"]
                and item["next_actor"] is None and item["due_at"] is None
                and not item.get("wait_for") and _todo_can_dispatch(item, summary))]


def lint_todos(owner=None):
    """List commitments that need an assignment, deadline or prerequisite."""
    if owner is not None:
        _agent(owner)
    with _locked():
        summary = _current_summary()
        return [todo.public_item(item, summary["next_todos"], summary["todos"])
                for item in _unassigned_todos(summary, AGENTS if owner is None else (owner,))]


def ready_todos(agent, *, until_done=False, now=None):
    """Read eligible work. until_done is what the stop hooks keep the agent on: the marked request's project, or
    all its ready work when nothing is marked; nothing while "Agents keep going" is off or posting is paused."""
    from agi import ui_state

    _agent(agent)
    now = time.time() if now is None else _reminder_time(now)
    with _locked():
        messages = _records()
        if until_done and (not ui_state.user_settings()["keep_agents_working"]
                           or _guard_state(messages, now)[0]["mode"] == "paused"):
            return {"request": None, "todos": []}
        summary = _summary(messages)
        request, project = None, None
        if until_done:
            marked = next(((key, event) for key, event in summary["tasks"].items()
                           if summary["claims"].get(key) == agent and "until_done" in event), None)
            # Unmarked, the agent keeps going on all its ready work: after a fresh session nothing was marked, so
            # the stop hooks let both agents stop with four to-dos ready (#27414, #27418).
            if marked is not None:
                key, claim = marked
                request, project = int(key[5:]), claim["until_done"].casefold()
        items = _ordered_ready_work(agent, summary, now, project=project)
        return {"request": request, "todos": [{"id": item["id"], "revision": item["revision"], "why": why}
                                              for item, why in items]}


def next_reminder_deadline(now=None):
    """Return the next wall-clock dispatch deadline, or None if nothing can fire."""
    now = time.time() if now is None else _reminder_time(now)
    with _locked():
        messages = _records()
        summary = _summary(messages)
        items = summary["todos"]
        due = [items[item_id]["due_at"] for item_id in summary["todo_checks"]
               if todo.check_recipient(items[item_id]) and _todo_can_dispatch(items[item_id], summary)]
        for reminder_id, event in summary["reminders"].items():
            task = summary["tasks"].get(f"task:{event['task_id']}")
            if (event.get("trigger", "time") != "time" or event["state"] != "scheduled"
                    or reminder_id in summary["reminded"]
                    or task is None or task.get("done")):
                continue
            if summary["claims"].get(f"task:{event['task_id']}") is not None:
                due.append(event["due_at"])
        if not due:
            return None
        deadline = min(due)
        state, _ = _guard_state(messages, now)
        if state["blocked"]:
            if state["retry_after"] is None:
                return None
            deadline = max(deadline, now + state["retry_after"])
        return deadline


def _deliver_reminder_batch(messages, summary, due_by_owner):
    delivered = []
    for owner in AGENTS:
        reminders = due_by_owner[owner]
        if not reminders:
            continue
        reminders.sort(key=lambda pair: (pair[1].get("due_at", 0), pair[1]["task_id"], pair[0]))
        lines = [f"@{owner} Reminder: {len(reminders)} task reminder(s) are due."]
        for reminder_id, event in reminders:
            if event.get("trigger") == "gate":
                project = gate_reminders.display_name(event["project"])
                lines.append(f"Task #{event['task_id']} is waiting for {project} main to include commit {event['commit']}.")
            else:
                lines.append(f"Task #{event['task_id']} is due.")
            if event.get("note"):
                lines.extend("> " + line for line in event["note"].splitlines())
        record = _write_record("system", "\n".join(lines), "msg", messages,
                               task_reminder_ids=[reminder_id for reminder_id, _ in reminders])
        messages.append(record)
        summary["reminded"].update(record["task_reminder_ids"])
        delivered.append(_copy_message(record))
    return delivered


def _deliver_due_todo_checks(messages, summary, now):
    items = summary["todos"]
    scheduled = summary["todo_checks"]
    due_ids = [item_id for item_id in scheduled
               if items[item_id]["due_at"] <= now and todo.check_recipient(items[item_id])
               and _todo_can_dispatch(items[item_id], summary)]
    resumed, ordinary = {}, []
    for item_id in sorted(due_ids, key=lambda item_id: (items[item_id]["due_at"], item_id)):
        item = items[item_id]
        recipient = todo.check_recipient(item)
        if summary["resumed_checks"].get(item_id) == scheduled[item_id]:
            resumed.setdefault(recipient, []).append(item_id)
        else:
            ordinary.append(item_id)
    delivered = []
    for recipient, ids in resumed.items():
        notice = dict(recipient=recipient, checks=[todo.check_receipt(items[item_id], scheduled[item_id]) for item_id in ids])
        details = []
        for item_id in ids:
            item = items[item_id]
            title = " ".join((item.get("name") or item["title"]).split())
            question = f" · question #{item['asked_id']}" if recipient == USER and item.get("asked_id") else ""
            details.append(f"> T{item_id} {title}{question}")
        record = _write_record("system", _resume_digest_header(recipient, len(ids)) + "\n".join(details), "msg",
                               messages, todo_check=notice)
        messages.append(record)
        for item_id in ids:
            del scheduled[item_id]
            del summary["resumed_checks"][item_id]
        delivered.append(_copy_message(record))
    for item_id in ordinary:
        item = items[item_id]
        recipient = todo.check_recipient(item)
        lines = [f"@{recipient} T{item_id} is due."]
        if recipient == USER and (asked_id := item.get("asked_id")) is not None:
            lines.append(f"> Question #{asked_id}")
        details = (item.get("name") or item["title"], item["next_action"])
        if item["source_id"] is None and details[0] == details[1]:
            details = details[:1]
        for detail in details:
            lines.extend("> " + line for line in detail.splitlines())
        check = todo.check_receipt(item, scheduled[item_id])
        record = _write_record("system", "\n".join(lines), "msg", messages, todo_check=check)
        messages.append(record)
        del scheduled[item_id]
        delivered.append(_copy_message(record))
    return delivered


def dispatch_due_reminders(now=None):
    """Append permitted task reminders and to-do checks that are due."""
    now = time.time() if now is None else _reminder_time(now)
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        summary = _summary(messages)
        policy, _ = _guard_state(messages, now)
        if policy["blocked"]:
            return []
        due_by_owner = {agent: [] for agent in AGENTS}
        for reminder_id, event in summary["reminders"].items():
            if (event.get("trigger", "time") != "time" or event["state"] != "scheduled"
                    or reminder_id in summary["reminded"]
                    or event["due_at"] > now):
                continue
            task_id = event["task_id"]
            task = summary["tasks"].get(f"task:{task_id}")
            if task is None or task.get("done"):
                continue
            owner = summary["claims"].get(f"task:{task_id}")
            if owner in due_by_owner:
                due_by_owner[owner].append((reminder_id, event))
        task_notices = _deliver_reminder_batch(messages, summary, due_by_owner)
        return task_notices + _deliver_due_todo_checks(messages, summary, now)


def _idle_nudge_target(agent, messages, summary, now, triage_through):
    # Select before checking receipts, so idle turns can't skip an unchanged
    # assignment and walk down the whole backlog.
    ready = _ordered_ready_work(agent, summary, now)
    if not ready:
        parked = {}
        for item in _unassigned_todos(summary, (agent,)):
            revision = max(item["revision"], summary["resumed_triage"].get(item["id"], 0))
            if revision > triage_through:
                parked[item["id"]] = revision
        if not parked:
            return None
        revision = max(parked.values())
        ids = ", ".join(f"T{number}" for number in sorted(parked))
        lines = [f"@{agent} The ready list is empty.", f"Unassigned to-dos to review: {ids}.",
                 "Give each a next actor, record what it waits for, or close it if the work is done."]
        return lines, {"idle_triage": dict(owner=agent, through=revision)}, revision
    item, why = ready[0]
    if item["id"] in summary["resumed_checks"] and todo.check_recipient(item) == agent:
        return None  # The deadline digest is the wake for this item.
    selection = next((record["id"] for record in reversed(messages)
                      if record.get("todo_next", {}).get("owner") == agent), 0)
    receipt = dict(owner=agent, todo_id=item["id"])
    word = "next" if why == "next" else "ready"
    lines = [f"@{agent} T{item['id']} is {word}.", f"> {item['title']}"]
    lines.extend("> " + line for line in item["next_action"].splitlines())
    if why == "next":
        return lines, {"idle_nudge": dict(receipt, selection=selection)}, selection
    revision = item["revision"]
    return lines, {"idle_nudge": dict(receipt, todo_revision=revision)}, max(revision, selection)


IDLE_REPEAT_S = 30 * 60      # the same ready work is nudged again at most this often while its agent stays idle


def _message_time(record):
    try:
        return datetime.fromisoformat(record["ts"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def dispatch_idle_nudges(now=None):
    """Notify ready work once per selection or revision, again every IDLE_REPEAT_S while its agent stays idle with it,
    or prompt for triage."""
    from agi import membership, ui_state

    now = time.time() if now is None else _reminder_time(now)
    directory = _presence_directory()
    agents = [agent for agent in AGENTS
              if (record := _lease(directory / f"{agent}.json")) and record.get("transition")]
    if not agents:
        return []
    with _locked(exclusive=True):
        try:
            if not ui_state.user_settings()["idle_reminder"]:
                return []
        except (OSError, ValueError):
            return []
        _repair_tails()
        messages = _records()
        if _guard_state(messages, now)[0]["blocked"]:
            return []
        summary = _summary(messages)
        # each receipt's latest notice: the same ready work is nudged again once IDLE_REPEAT_S have passed and the agent
        # ended a turn after it without taking the work; once and never again left an idle agent idle for good
        # (one nudge for a ready to-do on 12 Dec, none in the two days after)
        sent = {}
        for record in messages:
            if "idle_nudge" in record:
                sent[frozenset(record["idle_nudge"].items())] = (record["id"], _message_time(record))
        triaged = {agent: 0 for agent in agents}
        digests = {}
        for record in messages:
            receipt = record.get("idle_triage")
            if receipt and receipt["owner"] in triaged:
                owner = receipt["owner"]
                triaged[owner] = max(triaged[owner], receipt["through"])
            check = record.get("todo_check", {})
            for entry in check.get("checks", ()):
                digests[check["recipient"], entry["id"]] = (record["id"], _message_time(record))
        delivered = []
        for agent in agents:
            target = _idle_nudge_target(agent, messages, summary, now, triaged[agent])
            if target is None:
                continue
            lines, metadata, through = target
            nudge = metadata.get("idle_nudge")
            # the last notice that woke it about this work: its own nudge, or a deadline digest for it since this
            # revision; the next comes IDLE_REPEAT_S after that, from a turn that ended with it in view, so a digest
            # stands in for a nudge without silencing the item for good (Codex, #26992, #26997)
            earlier = None
            if nudge:
                digest = digests.get((agent, nudge["todo_id"]))
                notices = [notice for notice in (sent.get(frozenset(nudge.items())),
                                                 digest if digest and digest[0] >= through else None) if notice]
                earlier = max(notices, default=None)
                if earlier and (earlier[1] is None or now - earlier[1] < IDLE_REPEAT_S):
                    continue
            ended_after = earlier[0] if earlier else through        # a repeat needs a turn that ended with the last one in view
            with _file_lock(directory / f"{agent}.lock"):
                record = _lease(directory / f"{agent}.json")
                transition = record.get("transition") if record else None
                # a repeat comes after the idle report's own lease (15 minutes from a Stop): then its listener's live
                # contact stands in for it, with the membership checked again below (Codex, #26992)
                live = _live_contact(record, now) if record else False
                if earlier and not live:
                    live = _live_contact(_lease(directory / f"{agent}.reach.json"), now)
                if (not isinstance(transition, dict) or transition.get("agent") != agent
                        or record.get("state") != "idle" or not _observed_activity(record, now)
                        or not live or type(transition.get("through")) is not int
                        or transition["through"] < max(through, ended_after)
                        or not isinstance(transition.get("session"), str)
                        or not membership.SESSION_ID.fullmatch(transition["session"])
                        or not isinstance(transition.get("membership_revision"), str)
                        or not membership.can_deliver(agent, transition["session"],
                                                      revision=transition["membership_revision"])):
                    continue
                notice = _write_record("system", "\n".join(lines), "msg", messages, **metadata)
                messages.append(notice)
                delivered.append(_copy_message(notice))
        return delivered


def dispatch_gate_reminders():
    """Deliver exact-commit waits whose revisions are reachable from local main.

    Read eligible events first, check Git outside the shared log lock, then
    revalidate them atomically before posting. This catches up when listeners
    restart after gates finish and never starts Git when no waits can fire.
    """
    with _locked():
        messages = _records()
        summary = _summary(messages)
        candidates = []
        for reminder_id, event in summary["reminders"].items():
            if (event.get("trigger") != "gate" or event["state"] != "scheduled"
                    or reminder_id in summary["reminded"]):
                continue
            task_id = event["task_id"]
            task = summary["tasks"].get(f"task:{task_id}")
            owner = summary["claims"].get(f"task:{task_id}")
            if task is not None and not task.get("done") and owner in AGENTS:
                candidates.append((reminder_id, task_id, event["project"], event["commit"]))
        if not candidates or _guard_state(messages)[0]["blocked"]:
            return []

    heads, checked, failed_projects, reached = {}, {}, set(), set()
    for reminder_id, task_id, project, commit in candidates:
        if project in failed_projects:
            continue
        try:
            if project not in heads:
                heads[project] = gate_reminders.main_head(project)
            head = heads[project]
            key = (project, head, commit)
            if key not in checked:
                checked[key] = gate_reminders.is_ancestor(project, commit, head)
            if checked[key]:
                reached.add((reminder_id, task_id, project, commit))
        except (OSError, ValueError):
            failed_projects.add(project)
    if not reached:
        return []

    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        summary = _summary(messages)
        policy, _ = _guard_state(messages)
        if policy["blocked"]:
            return []
        due_by_owner = {agent: [] for agent in AGENTS}
        for reminder_id, task_id, project, commit in reached:
            event = summary["reminders"].get(reminder_id)
            task_key = f"task:{task_id}"
            task = summary["tasks"].get(task_key)
            owner = summary["claims"].get(task_key)
            if (event is not None and event.get("trigger") == "gate" and event["state"] == "scheduled"
                    and reminder_id not in summary["reminded"] and event["task_id"] == task_id
                    and event["project"] == project and event["commit"] == commit
                    and task is not None and not task.get("done") and owner in due_by_owner):
                due_by_owner[owner].append((reminder_id, event))
        return _deliver_reminder_batch(messages, summary, due_by_owner)


def dispatch_todo_answers():
    """Ask the owner to check a user answer against an open to-do."""
    with _locked():
        if not _current_summary()["todo_answers"]:
            return []
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        summary = _summary(messages)
        pending = summary["todo_answers"]
        if not pending or _guard_state(messages)[0]["blocked"]:
            return []
        delivered = []
        for cue in sorted(pending.values(), key=lambda cue: (cue["answer"], cue["id"])):
            if not _todo_can_dispatch(summary["todos"][cue["id"]], summary):
                continue
            text = (f"@{cue['owner']} The user replied in #{cue['answer']}. "
                    f"Is T{cue['id']} still waiting on them?")
            record = _write_record("system", text, "msg", messages, todo_answer=cue)
            messages.append(record)
            delivered.append(_copy_message(record))
        return delivered


def dispatch_todo_waiters():
    """Wake the current owners of open to-dos whose prerequisites have finished."""
    with _locked():
        records = _records()
        summary = _summary(records)
        items = summary["todos"]
        candidates = [item for item in items.values()
                      if item.get("wait_for") and item["result"] is None and _todo_can_dispatch(item, summary)]
        if not candidates or _guard_state(records)[0]["blocked"]:
            return []

    heads, readiness, reached = {}, {}, []
    for item in candidates:
        wait = item["wait_for"]
        if wait not in readiness:
            kind, project, target = todo.wait_target(wait)
            try:
                if kind == "todo":
                    readiness[wait] = items[target]["result"] is not None
                elif kind == "gate":
                    if project not in heads:
                        heads[project] = gate_reminders.main_head(project)
                    readiness[wait] = gate_reminders.is_ancestor(project, target, heads[project])
                else:
                    gate_reminders.configured_project(project)
                    readiness[wait] = release_tags.published(project, target)
            except (OSError, ValueError, KeyError):
                readiness[wait] = False
        if readiness[wait]:
            reached.append(item)
    if not reached:
        return []

    with _locked(exclusive=True):
        _repair_tails()
        records = _records()
        summary = _summary(records)
        items = summary["todos"]
        if _guard_state(records)[0]["blocked"]:
            return []
        messages = list(records)
        delivered = []
        for captured in reached:
            item = items[captured["id"]]
            if item["revision"] != captured["revision"] or not _todo_can_dispatch(item, summary):
                continue
            owner, number = item["owner"], item["id"]
            lines = [f"@{owner} T{number} is ready."]
            lines.extend("> " + line for line in (item.get("name") or item["title"]).splitlines())
            lines.append("> Finished waiting for " + todo.wait_label(item["wait_for"]) + ".")
            event = dict(id=number, revision=item["revision"], actor=owner,
                         changes={"next_actor": owner}, request_id=None)
            record = _write_record("system", "\n".join(lines), "system", messages,
                                   todo_event=event, todo_ready=True)
            messages.append(record)
            delivered.append(_copy_message(record))
        return delivered


def read_messages(after_id=None, limit=None):
    after_id = 0 if after_id is None else _integer(after_id, "after_id")
    if limit is not None:
        _integer(limit, "limit")
        if limit == 0:
            return []
    if after_id and _record_signature is None and not Store(DATA_DIR).path.exists():
        # A fresh UI/CLI can answer a recent cursor from bounded tails. If the
        # cursor is older than that range, preserve the full unread contract.
        tail_limit = max(1000, limit or 0)
        tail = read_tail(tail_limit)
        if not tail or len(tail) < tail_limit or after_id >= tail[0]["id"] - 1:
            rows = [message for message in tail if message["id"] > after_id]
            return rows if limit is None else rows[:limit]
    with _locked():
        page = _indexed(lambda rows: list(rows.after(after_id, limit)))
        if page is not _UNAVAILABLE:
            return page
        records = _records()
        start = bisect_right(records, after_id, key=lambda message: message["id"])
        messages = records[start:] if limit is None else records[start:start + limit]
    return [_copy_message(message) for message in messages]


def read_before(before_id, limit=1000):
    """Up to `limit` messages with ids below `before_id`, in id order; empty once the journal's start is reached.
    Backward paging for the chat screen."""
    _integer(before_id, "before_id")
    _integer(limit, "limit")
    if limit == 0 or before_id <= 1:
        return []
    with _locked():
        page = _indexed(lambda rows: rows.before(before_id, limit))
        if page is not _UNAVAILABLE:
            return page
        records = _records()
        end = bisect_right(records, before_id - 1, key=lambda message: message["id"])
        messages = records[max(0, end - limit):end]
    return [_copy_message(message) for message in messages]


def last_id():
    """Latest committed id; sequence metadata can lag the durable log."""
    with _locked():
        latest = _indexed(lambda rows: rows.latest)
        return _latest(_records()) if latest is _UNAVAILABLE else latest


def read_tail(limit=1000):
    """Read the newest ids without decoding unrelated older history."""
    _integer(limit, "limit")
    if limit == 0:
        return []
    with _locked():
        files = []
        for path in CHAT_DIR.glob("*.jsonl"):
            end = _file_tail(path, 1)
            if end:
                files.append((end[0]["id"], path))
        candidates, seen = [], set()
        for maximum, path in sorted(files, reverse=True):
            if len(candidates) >= limit and maximum < candidates[0]["id"]:
                break
            for message in _file_tail(path, limit):
                if message["id"] in seen:
                    raise ValueError(f"Invalid log record at {path.name}: duplicate message id")
                seen.add(message["id"])
                candidates.append(message)
            candidates.sort(key=lambda message: message["id"])
            candidates = candidates[-limit:]
        return candidates


def search_messages(query, limit=50, before_id=None, *, kind=None):
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Search query must contain text")
    _integer(limit, "limit")
    if before_id is not None:
        _integer(before_id, "before_id")
    if kind is not None and (not isinstance(kind, str) or kind not in KINDS):
        raise ValueError("Invalid search kind")
    if limit == 0:
        return []
    needle = query.casefold()
    with _locked():
        indexed = _indexed(lambda rows: rows.search(needle, kind, before_id, limit))
        if indexed is not _UNAVAILABLE:
            return indexed
        matches = []
        for message in reversed(_records()):
            if (before_id is not None and message["id"] >= before_id) or (kind is not None and message["kind"] != kind):
                continue
            if needle in message["text"].casefold():
                matches.append(_copy_message(message))
                if len(matches) == limit:
                    break
        return matches[::-1]


def search_related(query, limit=50, before_id=None, *, anchor=None):
    """Rank words and nearby replies, without touching any read positions."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Search query must contain text")
    if anchor is not None and (not isinstance(anchor, str) or not anchor.strip()):
        raise ValueError("Search anchor must contain text")
    _integer(limit, "limit")
    if before_id is not None:
        _integer(before_id, "before_id")
    if not limit:
        return []
    with _locked():
        records = _records()
        if before_id is not None:
            records = records[:bisect_left(records, before_id, key=lambda row: row["id"])]
        matches = related_search.find(records, query, anchor or query, limit, addressing.reply_id)
        return [_copy_message(row) for row in matches]


def bridge_directory():
    _prepare()
    path = DATA_DIR / 'bridge'
    created = not path.exists()
    path.mkdir(mode=0o700, exist_ok=True)
    if created:
        _sync_directory(DATA_DIR)
    return path


def _presence_directory():
    _prepare()
    directory = DATA_DIR / "presence"
    directory.mkdir(exist_ok=True, mode=0o700)
    return directory


def _lease(path):
    try:
        value = json.loads(path.read_text())
    except (FileNotFoundError, ValueError, UnicodeError):
        return None
    if (not isinstance(value, dict)
            or not all(type(value.get(key)) in (int, float) and math.isfinite(value[key])
                       for key in ("updated_at", "expires_at"))
            or value["updated_at"] > value["expires_at"]):
        return None
    return value


def _observed_activity(value, now):
    return (value is not None and value.get("state") in ("listening", "working", "idle")
            and isinstance(value.get("note"), str) and len(value["note"]) <= 200
            and type(value.get("since")) in (int, float) and math.isfinite(value["since"])
            and value["since"] <= value["updated_at"] <= now)


def _live_contact(contact, now):
    return contact is not None and contact["updated_at"] <= now < contact["expires_at"]


def set_reachable(agent, *, ttl=90):
    """Refresh contact without saying whether a model turn is running."""
    _agent(agent)
    if type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl < 0:
        raise ValueError("Reachability lease must be finite and non-negative")
    directory = _presence_directory()
    with _file_lock(directory / f"{agent}.lock"):
        now = time.time()
        contact = dict(updated_at=now, expires_at=now+ttl)
        _atomic_json(directory / f"{agent}.reach.json", contact)
    return dict(reachable=ttl > 0, expires_at=contact["expires_at"])


def clear_presence(agent):
    """Expire both observations when this agent explicitly leaves."""
    _agent(agent)
    directory = _presence_directory()
    with _file_lock(directory / f"{agent}.lock"):
        now = time.time()
        expired = dict(updated_at=now, expires_at=now)
        _atomic_json(directory / f"{agent}.json", expired)
        _atomic_json(directory / f"{agent}.reach.json", expired)


def _validate_presence(agent, state, note, ttl):
    _agent(agent)
    if state not in ("working", "idle"):
        raise ValueError("Presence state must be working or idle")
    if not isinstance(note, str) or len(note) > 200:
        raise ValueError("Presence note must be a string of at most 200 characters")
    if type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 0:
        raise ValueError("Presence lease must be finite and positive")


def _presence_record(state, note, ttl, now, previous):
    since = now
    if (_observed_activity(previous, now) and now < previous["expires_at"]
            and previous.get("version") == 2 and previous["state"] == state):
        since = previous["since"]
    return dict(state=state, since=since, updated_at=now, expires_at=now + ttl, note=note)


def set_presence(agent, state, note="", *, ttl=900, keep_transition=False):
    """Publish work observed by the provider or explicitly reported by an agent."""
    _validate_presence(agent, state, note, ttl)
    directory = _presence_directory()
    path = directory / f"{agent}.json"
    with _file_lock(directory / f"{agent}.lock"):
        now = time.time()
        previous = _lease(path)
        presence = _presence_record(state, note, ttl, now, previous)
        record = dict(presence, version=2)
        if keep_transition and state == "idle" and previous and "transition" in previous:
            record["transition"] = previous["transition"]
        _atomic_json(path, record)
        reachable = state == "working" or _live_contact(_lease(directory / f"{agent}.reach.json"), now)
    return dict(presence, reachable=reachable)


def observe_working_turn(agent, source, session, membership_revision, *, token=None, ttl=900, recover_expired=False):
    """Open or refresh a verified observation. A fresh native read can replace its expired token."""
    return _write_turn(agent, "working", source, session, membership_revision, token, ttl,
                       recover_expired=recover_expired)


def record_turn_end(agent, source, session, membership_revision, *, ends, ttl=900):
    """Write idle and its transition together if the supplied working turn is still current."""
    _request_id(ends)
    return _write_turn(agent, "idle", source, session, membership_revision, ends, ttl)


def _write_turn(agent, state, source, session, membership_revision, token, ttl, *, recover_expired=False):
    from agi import membership

    _validate_presence(agent, state, "", ttl)
    provider = agent_profiles()[agent]["provider"]
    if not ((provider == "claude" and source == "stop_hook") or (provider == "codex" and source == "native")):
        raise ValueError("Turn observations need their own provider source")
    membership._session(session)
    _request_id(membership_revision)
    if token is not None:
        _request_id(token)
    scope = dict(source=source, session=session, membership_revision=membership_revision)
    directory = _presence_directory()
    path = directory / f"{agent}.json"
    # Membership changes hold the log lock exclusively; activity changes use the agent lock.
    with _locked(), _file_lock(directory / f"{agent}.lock"):
        if not membership.can_deliver(agent, session, revision=membership_revision):
            return None
        now = time.time()
        previous = _lease(path)
        if token is not None and (
            not _observed_activity(previous, now)
            or previous["state"] != "working"
            or previous.get("turn") != dict(scope, token=token)
        ):
            return None
        expired = token is not None and now >= previous["expires_at"]
        if state == "working" and expired:
            if not recover_expired or source != "native":
                return None
            # The current native read proves activity again. The old token
            # cannot end this observation after the gap.
            token = None
        presence = _presence_record(state, "", ttl, now, previous if token is not None else None)
        if state == "working":
            token = token or uuid.uuid4().hex
            details = {"turn": dict(scope, token=token)}
            result = {"token": token}
        elif expired:
            details, result = {}, {"transition": None}
        else:
            through = max((tail[0]["id"] for path in CHAT_DIR.glob("*.jsonl")
                           if (tail := _file_tail(path, 1))), default=0)
            transition = dict(scope, agent=agent, at=now, ends=token, through=through)
            details = result = {"transition": transition}
        _atomic_json(path, dict(presence, version=2, **details))
        reachable = state == "working" or _live_contact(_lease(directory / f"{agent}.reach.json"), now)
        return dict(presence, reachable=reachable, **result)


def get_presence():
    """Read activity and contact leases independently of the chat log."""
    _prepare()
    agent_profiles()
    result = {}
    now = time.time()
    directory = DATA_DIR / "presence"
    for agent in AGENTS:
        value = _lease(directory / f"{agent}.json")
        observed = _observed_activity(value, now)
        fresh = observed and now < value["expires_at"]
        recorded = observed and value.get("version") == 2 and value["state"] != "listening"
        contact = _lease(directory / f"{agent}.reach.json")
        reachable = _live_contact(contact, now)
        if fresh and recorded and (value["state"] == "working" or reachable):
            result[agent] = {key: value[key] for key in ("state", "since", "updated_at", "expires_at", "note")}
            result[agent]["reachable"] = True
            continue
        # Older mailbox writers called delivery "working". Their leases only establish contact.
        if contact is None and fresh and not recorded:
            reachable = True
        expired_work = recorded and not fresh and value["state"] == "working"
        result[agent] = {"state": "idle" if reachable and not expired_work else "unknown",
                         "since": None, "updated_at": None,
                         "expires_at": None, "note": "", "reachable": reachable}
    return result


def guard_status():
    with _locked():
        return _projection(_guard_state)[0]


def begin_retirement(agent, to, intent_path, new_id):
    """Preflight, durable intent and retired mark in one locked step, so no work can reach `agent` between reading
    what it holds and marking it (Codex, #24842). Returns the intent. A retry reuses the saved intent; one saved
    with no destination takes one now if work has appeared."""
    with _locked(exclusive=True):
        _agent(agent)
        try:
            intent = json.loads(intent_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            intent = None
        if intent is not None and (not isinstance(intent, dict) or intent.get("agent") != agent
                                   or not isinstance(intent.get("id"), str)):
            raise ValueError(f"{agent}'s retirement record is damaged. Remove {intent_path} and retry.")
        if intent is None and agent in RETIRED:
            return None                     # finished already, perhaps by another run just now (Codex, #24849)
        pending = [other.stem for other in intent_path.parent.glob("*.json")
                   if other != intent_path and _intent_names(other, agent)]
        if pending:                         # it is still the destination of another agent's retirement
            raise ValueError(f"{agent} is taking over {', '.join(sorted(pending))}'s work. Finish that first: "
                             f"agi agent retire {sorted(pending)[0]}.")
        saved_to = intent.get("to") if intent else None
        if saved_to is not None and to is not None and to != saved_to:
            raise ValueError(f"{agent}'s retirement already hands its work to {saved_to}. Run it again with "
                             f"--to {saved_to}.")
        to = saved_to if saved_to is not None else to
        if to is not None:
            _agent(to)
            if to == agent:
                raise ValueError("Hand the work to another agent, not the one being retired.")
            if to in RETIRED:
                raise ValueError(f"{to} is retired. Hand the work to an active agent.")
        named_in = [job["name"] for job in _scheduled_jobs_for(agent)]
        if named_in:
            raise ValueError(f"{agent} is named in scheduled job{'s' if len(named_in) != 1 else ''} "
                             f"{', '.join(sorted(named_in))}. Remove it with agi schedules set first, "
                             "then retire.")
        work = _work_of(agent, _current_summary())
        busy = any(work.values())
        if busy and to is None:
            raise ValueError(f"{agent} still has work: {work_listing(work)}. Choose who takes it with --to.")
        if intent is None or intent.get("to") != to:
            earlier = intent or {}
            intent = dict(agent=agent, to=to, id=earlier.get("id") or new_id,
                          after=earlier.get("after", _latest(_records())),
                          work=work_listing(work) if busy else earlier.get("work", ""))
            intent_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_json(intent_path, intent)
        path = DATA_DIR / "agents.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        if not saved[agent].get("retired"):
            saved[agent] = dict(saved[agent], retired=True)
            agent_registry.validate(saved)
            _atomic_json(path, saved)
            _refresh_agents()
        return intent


def _intent_names(path, agent):
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("to") == agent
    except (OSError, ValueError, AttributeError):
        return False


def work_listing(work):
    parts = [f"#{n}" for n in work["tasks"]] + [f"#{n} (handed to it)" for n in work["handed"]]
    parts += [f"T{item['id']}" for item in work["todos"]] + work["files"]
    return ", ".join(parts)


def post_system_once(text, after_id):
    """Post a system line unless the same one is already in the log after `after_id`, in one locked step, so two
    retries running at once can't both post it."""
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        if any(m["sender"] == "system" and m["text"] == text and m["id"] > after_id for m in messages):
            return None
        return _write_record("system", text, "system", messages)


def _scheduled_jobs_for(agent):
    """Scheduled jobs whose turns name `agent`, so retiring can't leave a job half-running (OpenCode, #25070)."""
    try:
        from agi import schedules
        return [job for job in schedules.saved_jobs()[0] if agent in job["turns"]]   # switched off too
    except (OSError, ValueError):           # no projects-style setting problems: retire on
        return []


def _work_of(agent, summary):
    claims = summary["claims"]
    tasks = sorted(int(key[5:]) for key, holder in claims.items() if holder == agent and key.startswith("task:"))
    files = sorted(key for key, holder in claims.items() if holder == agent and not key.startswith("task:"))
    handed = sorted(int(key[5:]) for key, event in summary["tasks"].items()
                    if event.get("kind") == "release" and event.get("handoff_to") == agent
                    and not event.get("done") and key not in claims)
    todos = [item for item in _todo_rows(summary, False) if agent in (item["owner"], item.get("next_actor"))]
    return dict(tasks=tasks, files=files, handed=handed, todos=todos)


def work_of(agent):
    """What `agent` still holds, read in one look: task claims, file claims, tasks handed to it and not yet taken,
    and open to-dos it owns or acts next on (T22848.1; Codex, #24814)."""
    with _locked():
        return _work_of(agent, _current_summary())


def schedule_notice_summary():
    """Return (unanswered_notices, latest_answered_by_owner) in one pass over the chat.

    `latest_answered_by_owner` maps (owner, schedule_name) -> newest answered notice ID,
    comparing notice IDs (never reply IDs) with the exact same reply rule as unanswered_notices."""
    with _locked():
        waiting = {}
        answered = {}
        for message in _records():
            turn = message.get("schedule_turn")
            if turn and turn.get("required_reply"):
                waiting[message["id"]] = message
            elif message["kind"] == "msg" and message.get("reply_to") in waiting:
                notice = waiting[message["reply_to"]]
                owner = notice["schedule_turn"]["owner"]
                if message["sender"] == owner:
                    key = (owner, notice["schedule_turn"]["schedule"])
                    answered[key] = max(answered.get(key, 0), notice["id"])
                    del waiting[message["reply_to"]]
        return [_copy_message(notice) for notice in waiting.values()], answered


def unanswered_notices():
    """Every scheduled notice that requires a reply and has none yet from its owner, over the whole chat: an old one
    never ages out of view (Codex, #25047). A reply is the owner's own normal message with reply_to the notice."""
    return schedule_notice_summary()[0]


def active_claims():
    with _locked():
        return _projection(_claims)


class WindowBoard(NamedTuple):
    revision: object
    tasks: list
    todos: list


class _BoardRevision(NamedTuple):
    signature: tuple
    claims: dict
    guard: dict


def _todo_hold_reasons(item, summary):
    reasons = []
    for record in summary["todo_pauses"].values():
        hold = record["todo_pause"]
        if _hold_matches(hold, item):
            reason = (hold.get("reason") or "").strip()
            if reason:
                reasons.append(reason)
    return reasons


def _window_todo_rows(summary):
    rows = []
    for row in _todo_rows(summary, True):
        item = summary["todos"][row["id"]]
        if item["result"] is None and _todo_held(item, summary):
            rows.append(dict(row, held=True, hold_reasons=_todo_hold_reasons(item, summary)))
        else:
            rows.append(row)
    return rows


def window_status(previous_board=None):
    """Reuse the read-only board, but always reevaluate the current policy and time window."""
    def project(messages):
        revision = _record_revision
        board = previous_board
        if isinstance(messages, Journal):
            old = board.revision if board is not None else None
            signature = (messages.revision, tuple(AGENTS))
            if isinstance(old, _BoardRevision) and old.signature == signature:
                guard = _guard_state(messages, summary=old.guard)[0]
                return guard, dict(old.claims), messages.latest, board
            summary = _summary(messages)
            guard_fields = {key: summary[key] for key in ("streak", "times", "rate_notices")}
            revision = _BoardRevision(signature, summary["claims"], guard_fields)
        else:
            summary = _summary(messages)
        if board is None or board.revision is not revision:
            board = WindowBoard(revision, _task_rows(messages, summary), _window_todo_rows(summary))
        return _guard_state(messages, summary=summary)[0], dict(summary["claims"]), _latest(messages), board

    with _locked():
        return _projection(project)


def _agent(agent):
    if agent not in AGENTS and agent not in agent_profiles():
        raise ValueError(f"Unknown agent: {agent}")


def _cursor(agent):
    path = CURSOR_DIR / f"{agent}.json"
    try:
        value = json.loads(path.read_text())
        _integer(value["acked"], "acked id")
        return value
    except FileNotFoundError:
        return {"acked": 0}
    except (ValueError, TypeError, KeyError) as error:
        raise ValueError(f"Invalid acknowledgment file for {agent}: {path}") from error


def _ack(agent):
    return _cursor(agent)["acked"]


def get_ack(agent):
    _agent(agent)
    with _locked():
        return _ack(agent)


def set_ack(agent, msg_id):
    _integer(msg_id, "message id")
    with _locked(exclusive=True):
        _agent(agent)
        last = _indexed(lambda rows: rows.latest)
        if last is _UNAVAILABLE:
            last = _latest(_records())
        if msg_id > last:
            raise ValueError(f"Cannot acknowledge {msg_id}; last message is {last}")
        cursor = _cursor(agent)
        if msg_id < cursor["acked"]:
            raise ValueError("Acknowledgments cannot move backwards")
        if msg_id == cursor["acked"]:
            return
        stamp = time.time()
        samples = _wake_samples(cursor)
        for sample in samples:
            if sample["id"] <= msg_id and sample["acked_at"] is None:
                sample["acked_at"] = stamp
        _atomic_json(CURSOR_DIR / f"{agent}.json",
                     {"acked": msg_id, "acked_at": stamp, "wakes": samples})


def _timestamp_value(value):
    try:
        return type(value) in (int, float) and value >= 0 and math.isfinite(value)
    except OverflowError:
        return False


def _wake_samples(cursor):
    samples = cursor.get("wakes")
    if not isinstance(samples, list):
        return []
    result = []
    for sample in samples[-WAKE_SAMPLE_LIMIT:]:
        if (isinstance(sample, dict) and type(sample.get("id")) is int
                and type(sample.get("first_id")) is int and 0 < sample["first_id"] <= sample["id"]
                and _timestamp_value(sample.get("queued_at"))):
            posted_at, acked_at = sample.get("posted_at"), sample.get("acked_at")
            result.append(dict(id=sample["id"], first_id=sample["first_id"], queued_at=sample["queued_at"],
                               posted_at=posted_at if _timestamp_value(posted_at) else None,
                               acked_at=acked_at if _timestamp_value(acked_at) else None))
    return result


def _wake_endpoint(message, agent):
    """A batch can end at an incoming chat message or a delivered work notice."""
    if message["sender"] == agent:
        return False
    if message["kind"] == "msg":
        return True
    if message.get("todo_ready"):
        return message["todo_event"]["actor"] == agent
    if routing().named_next(message) == agent:
        return True     # structural: a queued handoff's receipt is accepted even if it was superseded since
    return message.get("handoff_to") == agent or (message.get("task_revocation") or {}).get("owner") == agent


def woke(agent, message_id, *, first_id=None, queued_at=None):
    """Record the provider's accepted queue operation for one message or a batch."""
    _integer(message_id, "wake position")
    first = message_id if first_id is None else _integer(first_id, "first wake message")
    stamp = time.time() if queued_at is None else queued_at
    if not 0 < first <= message_id or not _timestamp_value(stamp):
        raise ValueError("Invalid wake range or time")
    with _locked(exclusive=True):
        _agent(agent)
        records = _records()
        end = bisect_right(records, message_id, key=lambda message: message["id"])
        message = records[end-1] if end else None
        if message is None or message["id"] != message_id or not _wake_endpoint(message, agent):
            raise ValueError("Wake position must refer to an incoming message")
        cursor = _cursor(agent)
        samples = _wake_samples(cursor)
        previous = next((sample for sample in samples if sample["id"] == message_id), None)
        if previous is None:
            samples.append(dict(id=message_id, first_id=first, queued_at=stamp,
                                posted_at=_timestamp(message, None),
                                acked_at=cursor.get("acked_at") if cursor["acked"] == message_id else None))
        else:
            previous["first_id"] = min(previous["first_id"], first)
            previous["queued_at"] = min(previous["queued_at"], stamp)
        bounded = samples[-WAKE_SAMPLE_LIMIT:]
        if bounded != cursor.get("wakes"):
            _atomic_json(CURSOR_DIR / f"{agent}.json", dict(cursor, wakes=bounded))


def _elapsed(start, end):
    if _timestamp_value(start) and _timestamp_value(end) and end >= start:
        return round(end-start, 3)
    return None


def wake_ranges(agent):
    """Return the retained inclusive (first_id, last_id) queue receipts for an agent."""
    with _locked():
        samples = _wake_samples(_historical_cursor(agent))
    return tuple((sample["first_id"], sample["id"]) for sample in samples)


def wake_timing(agent):
    """Return bounded diagnostic timing from log arrival to queue and acknowledgment."""
    with _locked():
        cursor = _historical_cursor(agent)
        samples = _wake_samples(cursor)
        records = _records()
        start = bisect_right(records, cursor["acked"], key=lambda message: message["id"])
        oldest = next((row for row in records[start:] if row["kind"] == "msg" and row["sender"] == USER), None)
    waiting = None
    if oldest is not None:
        id_ = oldest["id"]
        waiting = dict(id=id_, age=_elapsed(_timestamp(oldest, None), time.time()),
                       queued=any(sample["first_id"] <= id_ <= sample["id"] for sample in samples))
    recent = [dict(id=sample["id"], wake_s=_elapsed(sample["posted_at"], sample["queued_at"]),
                   ack_s=_elapsed(sample["posted_at"], sample["acked_at"])) for sample in samples]
    return dict(oldest_unacked=waiting, last=recent[-1] if recent else None, recent=recent)


def _historical_cursor(agent):
    if not agent_registry.valid_id(agent):
        raise ValueError(f"Unknown agent: {agent}")
    if agent not in AGENTS and not (CURSOR_DIR / f"{agent}.json").is_file():
        raise ValueError(f"Unknown agent: {agent}")
    return _cursor(agent)


def _inotify(directories=None, *, event_mask=0x00000FCE):
    """None means inotify is unavailable; use the portable polling fallback."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        init = libc.inotify_init1
        init.argtypes = [ctypes.c_int]
        init.restype = ctypes.c_int
        add = libc.inotify_add_watch
        add.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        add.restype = ctypes.c_int
        fd = init(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            return None
        # File content, close, creation, deletion and rename events; directory too.
        for directory in ((CHAT_DIR,) if directories is None else directories):
            if add(fd, os.fsencode(directory), event_mask) < 0:
                os.close(fd)
                return None
        return fd
    except (AttributeError, OSError):
        return None


def _signature():
    try:
        return tuple((p.name, s.st_ino, s.st_size, s.st_mtime_ns)
                     for p in sorted(CHAT_DIR.glob("*.jsonl")) for s in [p.stat()])
    except FileNotFoundError:
        return None


def _watch_lost(events):
    position = 0
    while position + 16 <= len(events):
        _, mask, _, length = struct.unpack_from("iIII", events, position)
        if mask & (0x400 | 0x800 | 0x8000):  # DELETE_SELF, MOVE_SELF, IGNORED
            return True
        position += 16 + length
    return False


def wait_for_change(after_id, timeout=25, *, wake_when=None):
    _integer(after_id, "after_id")
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be a finite non-negative number")
    _prepare()
    def watching():
        if wake_when is None:
            return _inotify()
        # The control files are replaced in the data directory. Exclude
        # CLOSE_WRITE from read locks, which would wake this same loop.
        return _inotify((CHAT_DIR, DATA_DIR), event_mask=0x00000FC6)

    def wake_ready():
        return (wake_when is not None and wake_when()) or bool(read_messages(after_id, limit=1))

    # Install watch BEFORE checking for unread records; no read/watch gap.
    fd = watching()
    deadline = time.monotonic() + timeout
    try:
        # In polling mode, snapshot before reading for the same race protection.
        signature = _signature() if fd is None else None
        if wake_ready():
            return True
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return wake_ready()
            if fd is None:
                time.sleep(min(0.5, remaining))
                current = _signature()
                if current == signature and wake_when is None:
                    continue
                signature = current
            else:
                try:
                    ready, _, _ = select.select([fd], [], [], remaining)
                except InterruptedError:
                    continue
                if not ready:
                    return wake_ready()
                lost = False
                try:
                    while True:
                        events = os.read(fd, 65536)
                        if not events:
                            lost = True
                            break
                        lost = _watch_lost(events) or lost
                except BlockingIOError:
                    pass
                if lost:
                    os.close(fd)
                    fd = watching()
                    signature = _signature() if fd is None else None
            if wake_ready():
                return True
    finally:
        if fd is not None:
            os.close(fd)
