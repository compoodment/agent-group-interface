"""Local operator command. A grant names a consumer, never a secret value or an agent-supplied shell."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from agi import access, membership, on_demand, store

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
POLICY = Path.home() / ".config" / "agi" / "secret-grants"


def _grants():
    try:
        fd = os.open(POLICY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 65536):
            raise ValueError("Use a private secret-grants file owned by your login (mode 600).")
        result = []
        for line in stream:
            if not line.strip():
                continue
            fields = line.split()
            if (len(fields) != 3 or not NAME.fullmatch(fields[1])
                    or not re.fullmatch("[0-9a-f]{64}", fields[2]) or fields in result):
                raise ValueError("Check secret-grants for invalid or duplicate lines.")
            result.append(fields)
        return result


def configured_names(agent):
    """For the participant panel. A configured name can still have an expired binding."""
    return sorted({name for who, name, _ in _grants() if who == agent})


def _program(path):
    program = Path(path)
    if not program.is_absolute() or str(program.resolve(strict=True)) != path:
        raise ValueError("Give the absolute path of a trusted installed program, without links.")
    for item in (program, *program.parents):
        info = item.lstat()
        if info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
            raise ValueError("The program and its folders must be system-owned and protected from changes.")
    if not program.is_file() or not os.access(program, os.X_OK):
        raise ValueError("Choose an executable file.")
    digest = hashlib.sha256()
    with program.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _binding(agent, name, argv, *, audit=False):
    runner = on_demand.Participant(agent)
    content = _program(argv[0])
    directory = Path.cwd()
    if POLICY.resolve().is_relative_to(directory) or Path(argv[0]).is_relative_to(directory):
        raise ValueError("Keep the program and secret-grants outside the participant workspace.")
    with store._locked(exclusive=True), store._file_lock(runner._path("-state.lock")):
        current = membership.status(agent)
        state = runner._state()
        session = current["session"]
        if (not current["joined"] or not current["reachable"] or current["pending"]
                or current["delivery_paused"] or not state.get("enabled")
                or state.get("status") not in ("listening", "working")
                or session != state.get("conversation") or not current["revision"]
                or str(directory) != state.get("workspace") or membership.workspace(agent, session) != str(directory)
                or runner._chosen_access(state) not in ("worktree", "full")
                or not access.enforced(state["adapter"], state["executable"], state.get("access_by_adapter", False))):
            raise ValueError("Use the joined agent’s own workspace with active worktree or full access.")
        identity = [str(store.DATA_DIR.resolve()), os.getuid(), agent, current["revision"],
                    [state[k] for k in runner.ACCESS_BASIS], name, argv, content]
        digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
        grant = [agent, name, digest]
        if audit:
            if grant not in _grants() or store._projection(store._guard_state)[0]["blocked"]:
                raise ValueError("The grant changed or posting is blocked.")
            store._write_record("system", f"Secret use requested for {agent}: {name}", "system", store._records())
        return grant


def _approved(name, argv, *, audit):
    matches = []
    for agent, key, digest in _grants():
        if key == name:
            try:
                if [agent, key, digest] == _binding(agent, key, argv):
                    matches.append(agent)
            except ValueError:
                continue
    if len(matches) != 1:
        raise ValueError("Need one matching secret grant. Check the agent, session, workspace and exact command.")
    return _binding(matches[0], name, argv, audit=audit)


def command(action, agent, name, tail):
    if not NAME.fullmatch(name) or len(tail) < 2 or tail[0] != "--":
        raise ValueError("Give a valid secret name followed by -- and the absolute program path.")
    argv = tail[1:]
    if action == "plan":
        return " ".join(_binding(agent, name, argv))
    grant = _approved(name, argv, audit=True)
    from agi.ui import secrets
    try:
        value = secrets.for_consumer(name)
        if not value or grant != _approved(name, argv, audit=False):
            raise ValueError
        result = subprocess.run(argv, input=value.encode(), env={}, cwd="/", timeout=30,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        if result.returncode:
            raise ValueError
    except Exception:
        raise ValueError("Secret use failed. Check the keyring, grant and trusted program before trying again.") from None
    return "The approved program finished."
