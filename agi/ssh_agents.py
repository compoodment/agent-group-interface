"""Agents on other machines, through SSH (T23531; settled in #23970-#23974).

A remote agent's MCP client runs `ssh -T user@host`. The key's line in authorized_keys forces one command:

    restrict,command="/abs/bin/agi-mcp-ssh --as NAME --registration RID --scope SCOPE" ssh-ed25519 AAAA… agi-NAME

so the key is the identity: whatever the remote side asks to run is ignored, and `restrict` turns off a terminal,
forwarding and agent forwarding. AGI never edits authorized_keys; `register` prints the line for a person to add.

What each registration is lives in DATA_DIR/ssh-agents.json, beside (not inside) the agent profiles:

    {"version": 2, "agents": {NAME: {"registration": RID, "scope": "relay" | "all",
                                            "fingerprint": "SHA256:…", "key": "ssh-ed25519 AAAA…",
                                            "state": "pending" | "active"}}}

A random registration ID is checked on every call, so removing NAME and registering it again never lets the old key
back in. A registration is pending until its first identity readback from the remote side succeeds. The newest
connection for a NAME wins: an older one is told it was replaced on its next call, so a laptop that dropped and
reconnected isn't locked out.
"""

import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
import uuid

from agi import agent_registry, connect as clients, store

VERSION = 2
SCOPES = {
    # read this agent's own messages, post, ack, wait: an inbox and a voice, nothing that acts on the room
    "relay": ("chat_read", "chat_post", "chat_ack", "chat_help", "chat_release_notes", "chat_wait",
              "chat_lookup"),           # lookup: show one message for it (an oversized one), never search
    # the same, and a lookup may also show the one earlier message that a message for it explicitly cites (a reply
    # or #N in its prose): the room owner's choice to let what this agent is told about cross to it (Codex, #26635)
    "cited": ("chat_read", "chat_post", "chat_ack", "chat_help", "chat_release_notes", "chat_wait", "chat_lookup"),
    # every chat tool a local agent has, plus the wait; never local files or commands
    "all": ("chat_read", "chat_post", "chat_ack", "chat_release_notes", "chat_help", "chat_task", "chat_task_evidence",
            "chat_lookup", "chat_todo", "chat_decision", "chat_status", "chat_wait"),
}
SCOPE_WORDS = {"relay": "its own messages only", "cited": "its own messages and the messages they cite",
               "all": "all chat tools"}
NARROW_TO_WIDE = ("relay", "cited", "all")
KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
             "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com", "ssh-rsa")
SAFE_PATH = re.compile(r"/[A-Za-z0-9/._-]+")     # nothing a forced command's quoting could misread
REGISTRATION = re.compile(r"[0-9a-f]{32}")


def _path():
    return store.DATA_DIR / "ssh-agents.json"


def _lock():
    store._prepare()
    agent_registry.check_format(store.DATA_DIR)
    return store._file_lock(store.DATA_DIR / "ssh-agents.lock")


def _read():
    agent_registry.check_format(store.DATA_DIR)
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("agents"), dict):
        raise ValueError("Unsupported SSH agent file; it was not changed.")
    for agent, entry in data["agents"].items():
        if (not isinstance(entry, dict)
                or set(entry) != {"registration", "scope", "fingerprint", "key", "state"}
                or not isinstance(entry["registration"], str) or not REGISTRATION.fullmatch(entry["registration"])
                or entry["scope"] not in SCOPES or entry["state"] not in ("pending", "active")):
            raise ValueError(f"Invalid SSH registration for {agent}; it was not changed.")
    return data["agents"]


def _write(agents):
    store._atomic_json(_path(), {"version": VERSION, "agents": agents})


def parse_key(text):
    """(type, base64 blob, fingerprint) from a public key line; a ValueError says what's wrong with it."""
    words = (text or "").split()
    if len(words) < 2 or words[0] not in KEY_TYPES:
        raise ValueError("Give the remote side's public key, the line that starts ssh-ed25519 (from its .pub file).")
    kind, blob = words[0], words[1]
    try:
        raw = base64.b64decode(blob, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("That public key isn't valid base64.") from None
    length = int.from_bytes(raw[:4], "big") if len(raw) >= 4 else 0
    if raw[4:4 + length].decode("ascii", "replace") != kind:
        raise ValueError("That public key's contents don't match its type.")
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
    return kind, blob, fingerprint


def launcher():
    """The forced command's program: this checkout's bin/agi-mcp-ssh, refused when its path couldn't be quoted safely."""
    path = os.environ.get("AGI_SSH_LAUNCHER") or str(clients.stable_root() / "bin" / "agi-mcp-ssh")
    if not SAFE_PATH.fullmatch(path):
        raise ValueError(f"AGI's path ({path}) has characters a forced command can't carry safely; "
                         "install AGI under a plain path first.")
    if not os.access(path, os.X_OK):
        raise ValueError(f"{path} isn't there or can't run; reinstall AGI.")
    return path


def key_line(agent, entry):
    kind, blob = entry["key"].split()
    data = str(store.DATA_DIR.resolve())
    if not SAFE_PATH.fullmatch(data):
        raise ValueError(f"This chat's folder ({data}) has characters a forced command can't carry safely.")
    return (f'restrict,command="{launcher()} --data {data} --as {agent} --registration {entry["registration"]} '
            f'--scope {entry["scope"]}" {kind} {blob} agi-{agent}')


def preview(agent, key, scope="relay"):
    """What register would do, for the setup screen to show before anything is saved."""
    if not agent_registry.valid_id(agent):
        raise ValueError("Choose an agent name: lowercase letters, digits, - and _.")
    if scope not in SCOPES:
        raise ValueError("Choose relay (its own messages only) or all (all chat tools).")
    kind, blob, fingerprint = parse_key(key)
    taken = {name for name, entry in _read().items() if entry["key"].split()[1] == blob and name != agent}
    if taken:
        raise ValueError(f"That key is already {', '.join(sorted(taken))}'s. Each remote agent needs its own.")
    launcher()
    return dict(agent=agent, fingerprint=fingerprint, scope=scope, scope_words=SCOPE_WORDS[scope],
                room=str(store.DATA_DIR))


def register(agent, key, *, scope="relay", label=None, colour="cyan", new_only=False, adopt_history=False):
    """Register NAME for this key: its profile (provider ssh), a fresh registration ID, state pending. Returns the
    authorized_keys line to add on this machine, with the fingerprint to check it against."""
    shown = preview(agent, key, scope)
    kind, blob, fingerprint = parse_key(key)
    profiles = store.agent_profiles()
    if agent in profiles and profiles[agent]["provider"] != "ssh":
        raise ValueError(f"{agent} is already a {profiles[agent]['provider']} agent. Choose another name.")
    entry = dict(registration=secrets.token_hex(16), scope=scope, fingerprint=fingerprint, key=f"{kind} {blob}",
                 state="pending")
    with _lock():                           # the key's uniqueness decided and published under one lock (#24007)
        agents = _read()
        if new_only and agent in agents:  # /add never replaces a registration (Codex, #24119)
            raise ValueError(f"{agent} is already an agent on another computer. Choose a new name, or "
                             f"remove it first with agi agent ssh-remove {agent}.")
        taken = {name for name, saved in agents.items() if saved["key"].split()[1] == blob and name != agent}
        if taken:
            raise ValueError(f"That key is already {', '.join(sorted(taken))}'s. Each remote agent needs its own.")
        agents[agent] = entry
        _write(agents)
    if agent not in profiles:               # the store's own lock, never inside ours; a refused profile takes the
        try:                                # registration back, so no orphan is left either way
            store.configure_agent(agent, label or agent.capitalize(), colour, provider="ssh",
                                  adopt_history=adopt_history)
        except Exception:
            with _lock():
                agents = _read()
                if agents.get(agent, {}).get("registration") == entry["registration"]:
                    del agents[agent]
                    _write(agents)
            raise
    return dict(shown, line=key_line(agent, entry), registration=entry["registration"])


def remove(agent, *, expected=None):
    """Forget NAME's registration: its key line stops working at once (the ID no longer matches)."""
    with _lock():
        agents = _read()
        if expected is not None and agents.get(agent, {}).get("registration") != expected:
            raise ValueError("The SSH registration changed. Check the uninstall plan again.")
        if agents.pop(agent, None) is None:
            raise ValueError(f"{agent} has no SSH registration.")
        _write(agents)


def check(agent, registration):
    """The registration this connection carries, if it is still NAME's; otherwise a ValueError for the remote side."""
    entry = _read().get(agent)
    if entry is None or not secrets.compare_digest(entry["registration"], registration or ""):
        raise ValueError("This key's AGI registration was removed or replaced. Ask for a new key line.")
    return entry


def activate(agent, registration):
    """The first identity readback from the remote side: pending becomes active."""
    with _lock():
        agents = _read()
        entry = agents.get(agent)
        if entry is None or entry["registration"] != registration:
            raise ValueError("This key's AGI registration was removed or replaced. Ask for a new key line.")
        if entry["state"] != "active":
            agents[agent] = dict(entry, state="active")
            _write(agents)


def _connection_path(agent):
    return store.DATA_DIR / "presence" / f"{agent}.ssh-connection.json"


def connect(agent):
    """Mark a new connection as NAME's current one and return its ID: the newest wins."""
    path = _connection_path(agent)
    path.parent.mkdir(exist_ok=True)
    connection = uuid.uuid4().hex
    store._atomic_json(path, {"connection": connection})
    return connection


def current(agent, connection):
    try:
        saved = json.loads(_connection_path(agent).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        saved = {}
    if saved.get("connection") != connection:
        raise ValueError("Replaced by a newer connection for this agent. This one has stopped.")


TEST_SECONDS = 600                  # a remote agent wakes on its own chat_wait loop, so give it time


def _test_path(agent):
    return store.DATA_DIR / f"ssh-delivery-test-{agent}.json"


def request_test(agent):
    """A delivery test for an agent on another computer (T23531.8): a marker addressed to it, confirmed when
    it acknowledges the marker, which only its own connection can do. Nothing reaches its machine but the message."""
    entry = _read().get(agent)
    if entry is None:
        raise ValueError(f"{agent} has no SSH registration.")
    if entry["state"] != "active":
        raise ValueError(f"{agent} hasn't connected yet. Test it after its first connection.")
    if test_status(agent)["state"] == "sent":       # reads the ack: outside the store lock taken below
        raise ValueError("A delivery test is already pending.")
    with store._locked(exclusive=True), _lock():
        if _read().get(agent, {}).get("registration") != entry["registration"]:
            raise ValueError(f"{agent}'s registration changed. Open /who again.")
        marker = store._write_record("system", f"@{agent} Delivery test. Acknowledge when handled. No reply needed.",
                                     "msg", store._records())
        test = dict(state="sent", through=marker["id"], registration=entry["registration"],
                    expires_at=time.time() + TEST_SECONDS)
        store._atomic_json(_test_path(agent), test)
    return test_status(agent)


def test_status(agent):
    """sent, confirmed (it acknowledged the marker in time), expired, cancelled (its key was replaced) or idle.
    The first outcome is final and written once: a late ack never turns an expired test green, and confirmed_at
    stays the moment it was first seen (Codex, #24133)."""
    try:
        test = json.loads(_test_path(agent).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {"state": "idle"}
    entry = _read().get(agent)
    if entry is None or entry["registration"] != test.get("registration"):
        return dict(test, state="cancelled")
    if test.get("state") in ("confirmed", "expired"):
        return test
    now = time.time()                       # an ack through its connection settles it at once (note_ack); this
    if now < test["expires_at"] and store.get_ack(agent) >= test["through"]:   # covers an ack by any other path
        settled = dict(test, state="confirmed", confirmed_at=now)
    elif now >= test["expires_at"]:
        settled = dict(test, state="expired")
    else:
        return dict(test, state="sent")
    with _lock():                           # settle once; another reader may have done it already
        try:
            saved = json.loads(_test_path(agent).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            saved = {}
        if saved.get("state") in ("confirmed", "expired") and saved.get("through") == test["through"]:
            return saved
        if saved.get("through") == test["through"]:
            store._atomic_json(_test_path(agent), settled)
    return settled


def note_ack(agent, acked):
    """Called by the agent's own connection after a successful chat_ack: a pending test whose marker it now
    covers is confirmed at this moment, in time or not, so a later read can't lose an answer given in time or
    take a late one for it (Codex, #24148)."""
    try:
        test = json.loads(_test_path(agent).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return
    if test.get("state") != "sent" or acked < test.get("through", 0):
        return
    now = time.time()
    with _lock():
        try:
            saved = json.loads(_test_path(agent).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return
        if saved.get("state") != "sent" or saved.get("through") != test["through"]:
            return
        settled = (dict(saved, state="confirmed", confirmed_at=now) if now < saved["expires_at"]
                   else dict(saved, state="expired"))
        store._atomic_json(_test_path(agent), settled)
