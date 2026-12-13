"""Export and recover a verified copy of the conversation and saved UI state."""

import ctypes
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import tempfile
import zipfile
import zlib

from agi import __version__, addressing, membership, on_demand, agent_registry, store, todo, room_format


DIRECTORIES = ("admin-mentions", "attachments", "chat", "cursors", "recovery", "skills", "ui", "updates")
FILES = ("autonomy.json", "decision-start.json", "delivery-settings.json", "membership.json", "agents.json",
         "policy.json", "seq", "session-workspaces.json", "format.json", "schedule-config.json")
TRANSIENT = {Path("ui/sounds.log")}


_ARCHIVE_NAME = re.compile(r"agi-[0-9]{8}T[0-9]{6}\.[0-9]{6}Z\.zip")
_CHAT_MEMBER = re.compile(r"conversation/chat/([0-9]{4}-[0-9]{2}-[0-9]{2})\.jsonl")
_INVENTORY_LIMIT = 8 << 20


class _InventoryReader(io.BufferedReader):
    """Bound ZipFile's central-directory read as well as bounding individual JSON lines."""

    def read(self, size=-1):
        if size < 0:
            size = max(0, os.fstat(self.fileno()).st_size - self.tell())
        if size > _INVENTORY_LIMIT:
            raise ValueError("ZIP metadata exceeds inventory limit")
        return super().read(size)


def _managed_directory(source):
    return source.with_name(source.name + "-backups")


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _collect(source):
    files = {}

    def visit(path):
        relative = path.relative_to(source)
        if path.name.startswith(".") or path.suffix == ".lock" or relative in TRANSIENT:
            return
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            for child in path.iterdir():
                visit(child)
        elif stat.S_ISREG(info.st_mode):
            files[relative] = _identity(info)
        else:
            raise ValueError(f"Cannot back up a link or special file: {relative}")

    for name in DIRECTORIES + FILES:
        entry = source / name
        if entry.exists() or entry.is_symlink():
            visit(entry)
    return files


def _validate_binding(binding):
    if not isinstance(binding, dict) or set(binding) != {"adapter", "conversation", "model", "floor"}:
        raise ValueError("Invalid saved AGI agent binding.")
    adapter, model = binding["adapter"], binding["model"]
    if not isinstance(adapter, str) or adapter not in on_demand.ADAPTERS:
        raise ValueError("Invalid saved AGI agent adapter.")
    if model is not None and not isinstance(model, str):
        raise ValueError("Invalid saved AGI agent model.")
    on_demand.ADAPTERS[adapter].conversation_id(binding["conversation"])
    store._integer(binding["floor"], "agent history floor")


def _agent_bindings(source):
    bindings = {}
    bridge = source / "bridge"
    if bridge.is_symlink():
        raise ValueError("Cannot back up a linked AGI bridge directory.")
    for agent, profile in store.agent_profiles().items():
        if profile["provider"] != "on-demand":
            continue
        path = bridge / f"agent-{agent}.json"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Cannot back up a special agent binding file: {agent}")
            data = stream.read(_INVENTORY_LIMIT + 1)
            if len(data) > _INVENTORY_LIMIT:
                raise ValueError(f"Saved agent binding is too large: {agent}")
            state = json.loads(data)
        if not isinstance(state, dict):
            raise ValueError(f"Invalid saved agent state: {agent}")
        if state.get("conversation") is None:
            continue
        binding = {key: state.get(key) for key in ("adapter", "conversation", "model", "floor")}
        _validate_binding(binding)
        bindings[agent] = binding
    return bindings


def _snapshot(source, archive):
    # The chat lock fixes the message log, attachments and agent read positions.
    # UI drafts and markers are atomic files with separate writers. Compare
    # their identities around the copy so a moving snapshot is never published.
    try:
        with store._locked(exclusive=True):
            store._recover_message_removal_locked()
            files = _collect(source)
            bindings = _agent_bindings(source)
            for relative, identity in sorted(files.items()):
                fd = os.open(source / relative, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as data:
                    if _identity(os.fstat(data.fileno())) != identity:
                        raise ValueError("Conversation changed during backup. Try again when it is quiet.")
                    with archive.open(f"conversation/{relative.as_posix()}", "w", force_zip64=True) as target:
                        shutil.copyfileobj(data, target)
                    if _identity(os.fstat(data.fileno())) != identity:
                        raise ValueError("Conversation changed during backup. Try again when it is quiet.")
            if _collect(source) != files or _agent_bindings(source) != bindings:
                raise ValueError("Conversation changed during backup. Try again when it is quiet.")
    except FileNotFoundError as error:
        raise ValueError("Conversation changed during backup. Try again when it is quiet.") from error
    return {path.as_posix(): files[path][3] for path in sorted(files)}, bindings


def _contains_original(path, target):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Not a regular backup")
    found = None
    with _InventoryReader(path.open("rb", buffering=0)) as stream, zipfile.ZipFile(stream) as archive:
        for info in archive.infolist():
            match = _CHAT_MEMBER.fullmatch(info.orig_filename)
            if not match:
                continue
            datetime.strptime(match[1], "%Y-%m-%d")
            if (stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG) or info.external_attr & 0x10
                    or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                raise ValueError("Not a regular managed day file")
            with archive.open(info) as member:
                while line := member.readline(_INVENTORY_LIMIT + 1):
                    if len(line) > _INVENTORY_LIMIT:
                        raise ValueError("Log record exceeds inventory limit")
                    if not line.endswith(b"\n"):
                        break
                    row = store._parse_record(line, "backup")
                    if row["id"] != target["id"]:
                        continue
                    if found is not None:
                        raise ValueError("Duplicate target ID")
                    keys = ("sender", "kind", "ts", "request_id", "primary_answer")
                    found = (not row.get("removed") and all(row.get(k) == target.get(k) for k in keys)
                             and ("reply_to" not in target
                                  or target["reply_to"] == addressing.reply_id(row["text"])))
    return found is True


def create(destination=None):
    source = store.DATA_DIR.resolve(strict=True)
    if not source.is_dir():
        raise ValueError("The AGI conversation directory does not exist.")
    now = datetime.now(timezone.utc)
    if destination is None:
        destination = _managed_directory(source) / f"agi-{now:%Y%m%dT%H%M%S.%fZ}.zip"
    path = Path(destination).expanduser()
    parent = path.parent.resolve()
    if parent.is_relative_to(source):
        raise ValueError("Choose a backup path outside the conversation directory.")
    destination = parent / path.name
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Backup already exists: {destination}")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    fd, name = tempfile.mkstemp(prefix=".agi-backup-", dir=parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w+b") as stream:
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                files, bindings = _snapshot(source, archive)
                record = {"format": 2, "app_version": __version__, "created_at": now.isoformat(), "files": files}
                if bindings:
                    record["agent_bindings"] = bindings
                archive.writestr("backup.json", json.dumps(record, ensure_ascii=False, indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            with zipfile.ZipFile(stream) as archive:
                if archive.testzip() is not None:
                    raise ValueError("The backup could not be verified.")
        # Publish without overwriting an older or concurrently created backup.
        os.link(temporary, destination)
        store._sync_directory(parent)
        store._sync_directory(parent.parent)
        return destination
    finally:
        temporary.unlink(missing_ok=True)


def message_removal_copies(message_id):
    """Inventory compatible original day records in default managed archives, without extracting."""
    todo.positive_id(message_id, "Message ID")
    with store._locked():
        target = store._removal_target(store._records(), message_id)
    directory = _managed_directory(store.DATA_DIR.resolve())
    result = {"matches": [], "unreadable": []}
    try:
        mode = directory.lstat().st_mode
    except FileNotFoundError:
        return result
    if not stat.S_ISDIR(mode):
        raise ValueError("Managed backup location must be a directory, not a link")
    for path in sorted(directory.iterdir()):
        if not _ARCHIVE_NAME.fullmatch(path.name):
            continue
        try:
            datetime.strptime(path.name, "agi-%Y%m%dT%H%M%S.%fZ.zip")
        except ValueError:
            continue
        try:
            if _contains_original(path, target):
                result["matches"].append(path)
        except (OSError, EOFError, ValueError, TypeError, KeyError, OverflowError, RuntimeError,
                zipfile.BadZipFile, zlib.error, struct.error):
            result["unreadable"].append(path)
    return result


def _restore_file(archive, name, mtime, root):
    path = PurePosixPath(name)
    if (str(path) != name or not path.parts or ".." in path.parts
            or any(part.startswith(".") or part.endswith(".lock") for part in path.parts)
            or Path(path) in TRANSIENT or type(mtime) is not int
            or not (name in FILES or len(path.parts) > 1 and path.parts[0] in DIRECTORIES)):
        raise ValueError("The backup contains an unexpected conversation file.")
    target = root.joinpath(*path.parts)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(target, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as output, archive.open(f"conversation/{name}") as data:
        shutil.copyfileobj(data, output)
        output.flush()
        os.utime(output.fileno(), ns=(mtime, mtime))
        os.fsync(output.fileno())


def _restore_schedules_off(root):
    """Restored jobs come back switched off: they start agents' turns, so their owner sees and enables them
    (agi schedules enable; Codex, #26311)."""
    path = root / "schedule-config.json"
    if not path.exists():
        return
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError("The backup's scheduled jobs are unreadable.") from error
    if not isinstance(value, dict) or set(value) != {"enabled", "jobs"}:
        raise ValueError("The backup's scheduled jobs are unreadable.")
    if value["enabled"] is not False:
        store._atomic_json(path, dict(value, enabled=False))


def _publish_directory(staged, destination):
    # The Linux no-replace rename also refuses an existing empty directory.
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as error:
        raise ValueError("Restoring an AGI backup requires Linux support for atomic folder creation.") from error
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    at_fdcwd, rename_noreplace = -100, 1
    if rename(at_fdcwd, os.fsencode(staged), at_fdcwd, os.fsencode(destination), rename_noreplace):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def _restore_bindings(root, bindings):
    if not isinstance(bindings, dict):
        raise ValueError("Invalid saved AGI agent bindings.")
    profiles_path = root / "agents.json"
    profiles = agent_registry.validate(json.loads(profiles_path.read_text(encoding="utf-8"))) if profiles_path.is_file() else {}
    path = root / "membership.json"
    if path.is_file():
        selections = membership.detached_snapshot(json.loads(path.read_text(encoding="utf-8")), profiles)
        store._atomic_json(path, selections)
    if not bindings:
        return
    bridge = root / "bridge"
    bridge.mkdir(mode=0o700)
    for agent, binding in bindings.items():
        if profiles.get(agent, {}).get("provider") != "on-demand":
            raise ValueError("The backup has a binding for an unknown on-demand agent.")
        _validate_binding(binding)
        state = dict(binding, enabled=False, status="stopped", error="", attempted=binding["floor"])
        store._atomic_json(bridge / f"agent-{agent}.json", state)


def restore(backup, destination):
    """Validate before publishing. A competing destination may leave newly created empty parents."""
    path = Path(destination).expanduser()
    parent = path.parent.resolve()
    destination = parent / path.name
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Restore folder already exists: {destination}")
    # Stage beside the nearest existing parent. An invalid archive leaves no new
    # destination folders and a successful restore can still publish atomically.
    ancestor = next(directory for directory in (parent, *parent.parents) if directory.is_dir())
    with tempfile.TemporaryDirectory(prefix=".agi-restore-", dir=ancestor) as scratch:
        root = Path(scratch) / "conversation"
        root.mkdir(mode=0o700)
        try:
            with zipfile.ZipFile(Path(backup).expanduser()) as archive:
                if archive.getinfo("backup.json").file_size > 16 * 1024 * 1024:
                    raise ValueError("The backup manifest is too large.")
                record = json.loads(archive.read("backup.json"))
                if not isinstance(record, dict) or record.get("format") != 2:
                    raise ValueError("This backup format is unsupported.")
                files = record.get("files")
                names = archive.namelist()
                if (not isinstance(files, dict) or len(names) != len(files) + 1
                        or set(names) != {"backup.json", *(f"conversation/{name}" for name in files)}):
                    raise ValueError("The backup does not match its manifest.")
                if "format.json" in files:        # a newer chat format is refused before a byte is restored
                    room_format.read(archive.read("conversation/format.json"))
                for name, mtime in files.items():
                    _restore_file(archive, name, mtime, root)
                _restore_bindings(root, record.get("agent_bindings", {}))
                _restore_schedules_off(root)
        except (KeyError, OverflowError, RuntimeError, zipfile.BadZipFile) as error:
            raise ValueError("The AGI backup is unreadable.") from error
        for directory, _, _ in os.walk(root, topdown=False):
            store._sync_directory(directory)
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _publish_directory(root, destination)
        for directory in (parent, *parent.parents):
            store._sync_directory(directory)
            if directory == ancestor:
                break
    return destination
