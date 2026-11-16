""

import ctypes
import fcntl
import json
import math
import os
import re
import select
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

DATA_DIR = Path(os.environ.get(
    "AGENTCHAT_DATA", "/srv/workspace/Projects/AgentChat/data"
)).expanduser()
CHAT_DIR = DATA_DIR / "chat"
CURSOR_DIR = DATA_DIR / "cursors"
CHECKOUT_ROOT = Path(__file__).resolve().parents[1]

USER = "user"
AGENTS = ("claude", "codex")
SENDERS = (USER, "system") + AGENTS
KINDS = ("msg", "claim", "release", "system")
GUARD_LIMIT = 2
_GUARD_NOTICE = "Agent loop guard: "


class GuardBlocked(Exception):
    ""


class ClaimConflict(Exception):
    ""


def _prepare():



    storage = Path("/srv/workspace")
    if DATA_DIR.absolute().is_relative_to(storage):
        expected = Path("/dev/disk/by-uuid/00000000-0000-0000-0000-000000000000")
        try:
            mounted = os.path.ismount(storage) and storage.stat().st_dev == expected.stat().st_rdev
        except OSError:
            mounted = False
        if not mounted:
            raise OSError("Data drive is unavailable; refusing to use the system partition")
    for path in (DATA_DIR, CHAT_DIR, CURSOR_DIR):
        path.mkdir(parents=True, exist_ok=True, mode=0o700)


@contextmanager
def _locked(exclusive=False):
    _prepare()
    fd = os.open(DATA_DIR / "lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def _integer(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _records():
    ""
    messages = []
    seen = set()
    for path in sorted(CHAT_DIR.glob("*.jsonl")):
        with path.open("rb") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.endswith(b"\n"):
                    continue
                try:
                    message = json.loads(line)
                    if (not isinstance(message, dict)
                            or type(message.get("id")) is not int
                            or message["id"] < 1
                            or message.get("sender") not in SENDERS
                            or message.get("kind") not in KINDS
                            or not isinstance(message.get("ts"), str)
                            or not isinstance(message.get("text"), str)):
                        raise ValueError("invalid message fields")
                    if message["id"] in seen:
                        raise ValueError("duplicate message id")
                except (ValueError, UnicodeError) as error:
                    raise ValueError(f"Invalid log record at {path.name}:{line_number}: {error}") from error
                seen.add(message["id"])
                messages.append(message)
    messages.sort(key=lambda message: message["id"])
    return messages


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path, data):
    fd, name = tempfile.mkstemp(prefix=".agentchat-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync_directory(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _repair_tails():

    for path in CHAT_DIR.glob("*.jsonl"):
        with path.open("r+b") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            if not size:
                continue
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) == b"\n":
                continue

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
            name = recovery / f"{path.name}.{time.time_ns()}.partial"
            _atomic_write(name, suffix)
            stream.truncate(boundary)
            stream.flush()
            os.fsync(stream.fileno())


def _guard(messages):
    streak = 0
    noticed = False
    for message in messages:
        if message["kind"] == "msg" and message["sender"] == USER:
            streak, noticed = 0, False
        elif message["kind"] == "msg" and message["sender"] in AGENTS:
            streak += 1
        elif (message["kind"] == "system" and message["sender"] == "system"
              and message["text"].startswith(_GUARD_NOTICE)):
            noticed = True
    return streak, noticed


def _claims(messages):
    claims = {}
    for message in messages:
        if message["kind"] == "claim":
            claims[message["text"]] = message["sender"]
        elif message["kind"] == "release":
            if claims.get(message["text"]) == message["sender"]:
                del claims[message["text"]]
    return claims


def _main_root():
    ""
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


def _write_record(sender, text, kind, messages):
    seq_path = DATA_DIR / "seq"
    seq = _integer(int(seq_path.read_text().strip()), "sequence") if seq_path.exists() else 0
    last = messages[-1]["id"] if messages else 0
    now = datetime.now().astimezone()
    message = {"id": max(seq, last) + 1, "ts": now.isoformat(),
               "sender": sender, "kind": kind, "text": text}
    path = CHAT_DIR / (now.date().isoformat() + ".jsonl")
    data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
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
    _atomic_write(seq_path, f"{message['id']}\n".encode())
    return message


def append_message(sender, text, kind="msg"):
    if sender not in SENDERS:
        raise ValueError(f"Unknown sender: {sender}")
    if kind not in KINDS:
        raise ValueError(f"Unknown message kind: {kind}")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Message text must not be empty")
    task_id = None
    if kind in ("claim", "release"):
        text = text.strip()
        if text.startswith("task:"):
            number = text[5:]
            if not number.isascii() or not number.isdigit() or int(number) < 1:
                raise ValueError("Task claim must use task:<positive user message id>")
            task_id = int(number)
            text = f"task:{task_id}"
            _agent(sender)
        else:
            text = _normalize_claim(text)
    with _locked(exclusive=True):
        _repair_tails()
        messages = _records()
        if task_id is not None and kind == "claim":
            source = next((m for m in messages if m["id"] == task_id), None)
            if source is None or source["sender"] != USER or source["kind"] != "msg":
                raise ValueError(f"Task {task_id} must refer to a user message")
            assigned = set(re.findall(r"@(claude|codex)\b", source["text"], re.I))
            assigned = {name.lower() for name in assigned}
            if len(assigned) == 1 and sender not in assigned:
                raise ClaimConflict(f"Task {task_id} is addressed to {next(iter(assigned))}")
        streak, noticed = _guard(messages)
        if kind == "msg" and sender in AGENTS and streak >= GUARD_LIMIT:
            if not noticed:
                _write_record("system", _GUARD_NOTICE +
                              f"{sender} was refused; waiting for a user message.",
                              "system", messages)
            raise GuardBlocked("Agent message limit reached; wait for a user message")
        if kind in ("claim", "release"):
            claims = _claims(messages)
            if kind == "claim":
                for held, holder in claims.items():
                    if holder != sender and _overlaps(text, held):
                        raise ClaimConflict(f"{text} overlaps {held}, held by {holder}")
            elif claims.get(text) != sender:
                holder = claims.get(text)
                raise ClaimConflict(f"{text} is held by {holder}" if holder else
                                    f"No active claim for {text}")
        return _write_record(sender, text, kind, messages)


def take_task(agent, msg_id):
    ""
    _agent(agent)
    _integer(msg_id, "task id")
    if msg_id == 0:
        raise ValueError("Task id must be positive")
    return append_message(agent, f"task:{msg_id}", kind="claim")


def release_task(agent, msg_id):
    ""
    _agent(agent)
    _integer(msg_id, "task id")
    if msg_id == 0:
        raise ValueError("Task id must be positive")
    return append_message(agent, f"task:{msg_id}", kind="release")


def read_messages(after_id=None, limit=None):
    after_id = 0 if after_id is None else _integer(after_id, "after_id")
    if limit is not None:
        _integer(limit, "limit")
        if limit == 0:
            return []
    with _locked():
        messages = [message for message in _records() if message["id"] > after_id]
    return messages if limit is None else messages[:limit]


def guard_status():
    with _locked():
        streak, _ = _guard(_records())
    return {"blocked": streak >= GUARD_LIMIT, "agent_streak": streak, "limit": GUARD_LIMIT}


def active_claims():
    with _locked():
        return _claims(_records())


def _agent(agent):
    if agent not in AGENTS:
        raise ValueError(f"Unknown agent: {agent}")


def _ack(agent):
    path = CURSOR_DIR / f"{agent}.json"
    if not path.exists():
        return 0
    return _integer(json.loads(path.read_text())["acked"], "acked id")


def get_ack(agent):
    _agent(agent)
    with _locked():
        return _ack(agent)


def set_ack(agent, msg_id):
    _agent(agent)
    _integer(msg_id, "message id")
    with _locked(exclusive=True):
        messages = _records()
        last = messages[-1]["id"] if messages else 0
        if msg_id > last:
            raise ValueError(f"Cannot acknowledge {msg_id}; last message is {last}")
        if msg_id < _ack(agent):
            raise ValueError("Acknowledgments cannot move backwards")
        _atomic_write(CURSOR_DIR / f"{agent}.json",
                      (json.dumps({"acked": msg_id}) + "\n").encode())


def _inotify():
    ""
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

        if add(fd, os.fsencode(CHAT_DIR), 0x00000FCE) < 0:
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


def wait_for_change(after_id, timeout=25):
    _integer(after_id, "after_id")
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be a finite non-negative number")
    _prepare()

    fd = _inotify()
    deadline = time.monotonic() + timeout
    try:

        signature = _signature() if fd is None else None
        if read_messages(after_id, limit=1):
            return True
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return bool(read_messages(after_id, limit=1))
            if fd is None:
                time.sleep(min(0.5, remaining))
                current = _signature()
                if current == signature:
                    continue
                signature = current
            else:
                try:
                    ready, _, _ = select.select([fd], [], [], remaining)
                except InterruptedError:
                    continue
                if not ready:
                    return bool(read_messages(after_id, limit=1))
                try:
                    while os.read(fd, 65536):
                        pass
                except BlockingIOError:
                    pass
            if read_messages(after_id, limit=1):
                return True
    finally:
        if fd is not None:
            os.close(fd)
