"""One selected, explicitly joined session per agent in a conversation."""

import hashlib
import json
import math
from pathlib import Path
import re
import shlex
import time
import uuid

from agi import store


SESSION_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}")
EMPTY = {"session": None, "joined": False, "pending": None, "revision": None}


def _session(value, *, agent=None, profiles=None):
    if isinstance(value, str) and SESSION_ID.fullmatch(value):
        return value
    if agent is not None:
        profiles = store.agent_profiles() if profiles is None else profiles
        if profiles.get(agent, {}).get("provider") == "on-demand":
            from agi.agent_command import conversation_id
            return conversation_id(value)
    raise ValueError("Invalid AGI session ID.")


def _path():
    return store.DATA_DIR / "membership.json"


def _read():
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return _validate(data, store.agent_profiles())


def _validate(data, profiles):
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
            or not isinstance(data.get("agents"), dict)):
        raise ValueError("Invalid AGI session membership.")
    missing = set(data["agents"]) - profiles.keys()
    if missing:
        from agi import agent_registry
        if not all(agent_registry.valid_id(key) for key in missing):
            raise ValueError("Invalid AGI session membership.")
        names = ", ".join(sorted(missing))
        raise ValueError(f"Missing explicit agent profiles for {names}. In the original installation, "
                         "register the missing names with agi agent register before switching versions. "
                         "For a restore, create a fresh backup there after registration.")
    bindings = {}
    for agent, entry in data["agents"].items():
        if (not isinstance(entry, dict) or entry.keys() != EMPTY.keys()
                or type(entry["joined"]) is not bool or (entry["joined"] and entry["session"] is None)
                or (entry["pending"] is not None and entry["pending"] == entry["session"])):
            raise ValueError("Invalid AGI session membership entry.")
        for key in ("session", "pending"):
            if entry[key] is not None:
                _session(entry[key], agent=agent, profiles=profiles)
                provider = profiles[agent]["provider"]
                if provider != "on-demand":
                    owner = bindings.setdefault((provider, entry[key]), agent)
                    if owner != agent:
                        raise ValueError("A provider session is already bound to another agent.")
        store._request_id(entry["revision"])
    return data["agents"]


def bound_agent(provider, session):
    """The agent this exact provider session is bound to (selected or pending), or None.

    Unlike resolve_agent, never falls back to the provider's default name: a hook running in every session of a
    provider uses this to act only for sessions that belong to the room (T23790).
    """
    session = _session(session)
    entries = _read()
    matches = [agent for agent, profile in store.agent_profiles().items() if profile["provider"] == provider
               and session in (entries.get(agent, EMPTY)["session"], entries.get(agent, EMPTY)["pending"])]
    if len(matches) > 1:
        raise ValueError(f"This {provider} session is bound to more than one agent.")
    return matches[0] if matches else None


def resolve_agent(provider, session):
    """Resolve one native provider session to its saved agent identity.

    With a single default identity, a second session can ask to join, but
    delivery still needs confirmation. With multiple names for a provider,
    each process must match a selected or pending saved binding.
    """
    candidates = [agent for agent, profile in store.agent_profiles().items() if profile["provider"] == provider]
    if not candidates:
        raise ValueError(f"No agent is registered for the {provider} provider.")
    bound = bound_agent(provider, session)
    if bound is not None:
        return bound
    if provider in ("claude", "codex") and candidates == [provider]:
        return provider
    raise ValueError(f"There is no saved {provider} session binding for this session.")


def detached_snapshot(data, profiles):
    """Keep the saved session selection and clear provider delivery for a restored copy."""
    agents = _validate(data, profiles)
    return dict(version=1, agents={agent: dict(entry, joined=False, pending=None) for agent, entry in agents.items()})


def _lease_path(agent, session):
    # Opaque provider IDs may contain separators. Keep the exact ID in membership
    # and reserve a disjoint filename namespace for leases that need encoding.
    key = session if SESSION_ID.fullmatch(session) else "~" + hashlib.sha256(session.encode()).hexdigest()
    return store.DATA_DIR / "presence" / f"{agent}.session.{key}.json"


def _reachable(agent, session):
    return session is not None and store._live_contact(store._lease(_lease_path(agent, session)), time.time())


def _status(agent, entry):
    contact = store._lease(_lease_path(agent, entry["session"])) if entry["session"] is not None else None
    return dict(entry, reachable=store._live_contact(contact, time.time()),
                last_contact=contact["updated_at"] if contact is not None else None,
                pending_reachable=_reachable(agent, entry["pending"]),
                **delivery_settings(agent))


def status(agent):
    store._agent(agent)
    return _status(agent, _read().get(agent, EMPTY))


def _delivery_path():
    return store.DATA_DIR / "delivery-settings.json"


def _saved_delivery_settings():
    try:
        value = json.loads(_delivery_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict) or set(value) - store.agent_profiles().keys():
        raise ValueError("Invalid AGI delivery settings")
    for settings in value.values():
        if (not isinstance(settings, dict) or set(settings) - {"delivery_paused", "all_user_messages"}
                or any(type(choice) is not bool for choice in settings.values())):
            raise ValueError("Invalid delivery settings for an agent")
    return value


def delivery_settings(agent):
    store._agent(agent)
    return dict({"delivery_paused": False, "all_user_messages": store.agent_profiles()[agent]["provider"] != "on-demand"},
                **_saved_delivery_settings().get(agent, {}))


def delivery_paused(agent):
    return delivery_settings(agent)["delivery_paused"]


def set_delivery_paused(agent, paused):
    """Hold unread messages without changing the selected conversation or its acknowledgment."""
    if type(paused) is not bool:
        raise ValueError("Delivery pause must be true or false")
    return _set_delivery(agent, delivery_paused=paused)


def set_all_user_messages(agent, enabled):
    if type(enabled) is not bool:
        raise ValueError("Ordinary user-message wakes must be true or false")
    return _set_delivery(agent, all_user_messages=enabled)


def _set_delivery(agent, **changes):
    store._agent(agent)
    with store._locked(exclusive=True):
        saved = _saved_delivery_settings()
        previous = saved.get(agent, {})
        desired = dict(previous, **changes)
        if desired != previous:
            saved[agent] = desired
            store._atomic_json(_delivery_path(), saved)
    return status(agent)


def _workspaces_path():
    return store.DATA_DIR / "session-workspaces.json"


def _workspace_path(value):
    return value if isinstance(value, str) and "\0" not in value and Path(value).is_absolute() else None


def _workspaces():
    try:
        data = json.loads(_workspaces_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or set(data) - store.agent_profiles().keys():
        raise ValueError("Invalid AGI session workspaces.")
    for agent, sessions in data.items():
        if not isinstance(sessions, dict) or len(sessions) > 2:
            raise ValueError("Invalid AGI session workspaces.")
        for session, path in sessions.items():
            _session(session, agent=agent)
            if _workspace_path(path) is None:
                raise ValueError("Invalid AGI session workspace.")
    return data


def workspace(agent, session):
    store._agent(agent)
    return _workspaces().get(agent, {}).get(_session(session, agent=agent))


def _remember_workspace(agent, session, directory, keep):
    directory = _workspace_path(directory)
    if directory is None:
        return
    data = _workspaces()
    before = data.get(agent, {})
    current = {session: directory}
    if keep != session and keep in before:
        current[keep] = before[keep]
    if current != before:
        data[agent] = current
        store._atomic_json(_workspaces_path(), data)


def remember_workspace(agent, session, directory):
    """Backfill the directory of the exact client already joined to this chat."""
    store._agent(agent)
    _session(session, agent=agent)
    with store._locked(exclusive=True):
        entry = _read().get(agent, EMPTY)
        if not entry["joined"] or entry["session"] != session or _workspace_path(directory) is None:
            raise ValueError(f"The joined {agent} session or its directory changed.")
        _remember_workspace(agent, session, directory, entry["pending"])


def resume_command(agent):
    """Print the provider's command for the exact saved conversation, when known."""
    arguments = resume_arguments(agent, session=status(agent)["session"])
    return shlex.join(arguments) if arguments else None


def resume_arguments(agent, *, session, command=None):
    """Build provider arguments without shell quoting for an exact saved conversation."""
    from agi import connect

    try:
        if session is None or str(uuid.UUID(session)) != session:
            return None
    except ValueError:
        return None
    provider = store.agent_profiles()[agent]["provider"]
    if provider == "on-demand":
        return None
    command = command or connect.find(provider)
    if command is None:
        return None
    if provider == "claude":
        return [command, "--resume", session, "--dangerously-load-development-channels", "server:agi"]
    args = [command, "resume", session]
    if agent != "codex" or sum(p["provider"] == "codex" for p in store.agent_profiles().values()) > 1:
        # A separate invocation override leaves the shared client registration untouched.
        options = json.dumps(["--as", agent, "--session", session])
        args.extend(["-c", "mcp_servers.agi.args=" + options])
    return args


def observe(agent, session, *, ttl=90):
    store._agent(agent)
    _session(session, agent=agent)
    if type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 0:
        raise ValueError("Session presence needs a finite positive lifetime.")
    store._presence_directory()
    now = time.time()
    store._atomic_json(_lease_path(agent, session), dict(updated_at=now, expires_at=now + ttl))


def _change(agents, agent, old, **fields):
    entry = dict(old, **fields)
    if (old["session"], old["joined"]) != (entry["session"], entry["joined"]):
        entry["revision"] = uuid.uuid4().hex
    if entry != old:
        candidate = dict(agents, **{agent: entry})
        _validate(dict(version=1, agents=candidate), store.agent_profiles())
        agents[agent] = entry
        store._atomic_json(_path(), dict(version=1, agents=agents))
    return _status(agent, entry)


def request_join(agent, session, *, workspace=None):
    return _request_join(agent, session, workspace=workspace)[1]


def _request_join(agent, session, *, workspace=None):
    store._agent(agent)
    _session(session, agent=agent)
    with store._locked(exclusive=True):
        agents = _read()
        profiles = store.agent_profiles()
        store.active_agent(agent)            # checked inside the lock, after the registry refresh (Codex, #24814)
        provider = profiles[agent]["provider"]
        if provider in ("codex", "claude"):
            # A binding may have changed since the process checked its endpoint.
            resolved = resolve_agent(provider, session)
            if resolved != agent:
                raise ValueError(f"This {provider} session is already bound to {resolved}, not {agent}.")
        entry = agents.get(agent, EMPTY)
        previous = _status(agent, entry)
        if not _reachable(agent, session):
            raise ValueError(f"This {agent} session has no live connection to AGI.")
        if entry["session"] in (None, session):
            _remember_workspace(agent, session, workspace, entry["pending"])
            return previous, _change(agents, agent, entry, session=session, joined=True)
        pending = entry["pending"]
        if pending not in (None, session) and _reachable(agent, pending):
            raise ValueError(f"Another {agent} session is already waiting to join.")
        _remember_workspace(agent, session, workspace, entry["session"])
        return previous, _change(agents, agent, entry, pending=session)


def check_setup(agent, session, workspace):
    """Adding a client must never replace a selected session or confirm a pending move."""
    entry = _read().get(agent, EMPTY)
    if entry["pending"]:
        raise ValueError(f"{agent} has a pending session. Resolve it in /who first.")
    if entry["session"] and (entry["session"] != session
                             or _workspaces().get(agent, {}).get(session) not in (None, workspace)):
        raise ValueError(f"{agent} already has a session. Choose another name or use /who.")


def bind(agent, session, *, workspace=None, replace=True):
    """Save an explicit native session-to-agent binding without joining it."""
    store._agent(agent)
    session = _session(session, agent=agent)
    with store._locked(exclusive=True):
        profiles = store.agent_profiles()
        store.active_agent(agent)
        provider = profiles[agent]["provider"]
        if provider == "codex":
            from agi.codex_client import session_id
            session_id(session)
        elif provider != "claude":
            raise ValueError("Only native sessions can be bound by this command.")
        if not replace:
            check_setup(agent, session, workspace)
        agents = _read()
        for other, entry in agents.items():
            if (other != agent and profiles[other]["provider"] == provider
                    and session in (entry["session"], entry["pending"])):
                raise ValueError(f"This {provider} session is already bound to {other}.")
        entry = agents.get(agent, EMPTY)
        if workspace is not None:
            directory = _workspace_path(workspace)
            if directory is None:
                raise ValueError("Invalid AGI session workspace.")
            _remember_workspace(agent, session, directory, entry["session"])
        joined = entry["joined"] if entry["session"] == session else False
        return _change(agents, agent, entry, session=session, joined=joined, pending=None)


def resume(agent, session=None):
    return _resume(agent, session)[1]


def _resume(agent, session=None, *, expected_session=None):
    store._agent(agent)
    with store._locked(exclusive=True):
        store.active_agent(agent)
        agents = _read()
        entry = agents.get(agent, EMPTY)
        previous = _status(agent, entry)
        if session is None:
            selected = entry["session"]
            pending = entry["pending"]
        else:
            selected = _session(session, agent=agent)
            if entry["pending"] != selected:
                raise ValueError(f"The {agent} join request has changed.")
            pending = None
        if expected_session is not None and selected != expected_session:
            raise ValueError(f"The selected {agent} session has changed.")
        if not _reachable(agent, selected):
            raise ValueError(f"No selected {agent} session is connected. Join from that session.")
        return previous, _change(agents, agent, entry, session=selected, joined=True, pending=pending)


def decline(agent, session):
    store._agent(agent)
    _session(session, agent=agent)
    with store._locked(exclusive=True):
        agents = _read()
        entry = agents.get(agent, EMPTY)
        if entry["pending"] != session:
            raise ValueError(f"The {agent} join request has changed.")
        return _change(agents, agent, entry, pending=None)


def leave(agent, session=None):
    store._agent(agent)
    with store._locked(exclusive=True):
        agents = _read()
        entry = agents.get(agent, EMPTY)
        if session is not None and _session(session, agent=agent) != entry["session"]:
            raise ValueError(f"This {agent} session is not the joined one.")
        return _change(agents, agent, entry, joined=False, pending=None)


def can_deliver(agent, session, *, revision=None):
    store._agent(agent)
    _session(session, agent=agent)
    entry = _read().get(agent, EMPTY)
    store._refresh_agents()
    return (agent not in store.RETIRED and entry["joined"] and entry["session"] == session
            and (revision is None or entry["revision"] == revision))


def _undo_failed_join(agent, attempted, previous):
    """Restore the old selection if nothing else changed it during startup."""
    before = {key: previous[key] for key in EMPTY}
    failed = {key: attempted[key] for key in EMPTY}
    if before == failed:
        return
    with store._locked(exclusive=True):
        agents = _read()
        if agents.get(agent, EMPTY) != failed:
            return
        if before == EMPTY:
            del agents[agent]
            store._atomic_json(_path(), dict(version=1, agents=agents))
        else:
            _change(agents, agent, failed, session=before["session"], joined=before["joined"],
                    pending=before["pending"])
