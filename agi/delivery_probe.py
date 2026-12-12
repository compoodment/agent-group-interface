"""Explicit one-shot delivery tests for the selected participant session."""

import json
import time
import uuid

from agi import membership, store


TIMEOUT = 60


def _path(agent="claude"):
    store._agent(agent)
    if store.agent_profiles()[agent]["provider"] != "claude":
        raise ValueError("A Claude delivery test needs a Claude participant.")
    suffix = "" if agent == "claude" else f"-{agent}"
    return store.DATA_DIR / f".claude-delivery-test{suffix}.json"


def _read(agent="claude"):
    try:
        record = json.loads(_path(agent).read_text())
    except FileNotFoundError:
        return None
    names = {"id", "session", "revision", "expires_at", "sent_at", "confirmed_at"}
    if (not isinstance(record, dict) or record.keys() != names
            or not store._finite_nonnegative_number(record["expires_at"])
            or any(record[name] is not None and not store._finite_nonnegative_number(record[name])
                   for name in ("sent_at", "confirmed_at"))):
        raise ValueError("Invalid Claude delivery test.")
    store._request_id(record["id"])
    store._request_id(record["revision"])
    membership._session(record["session"])
    return record


def _state(record, now, agent="claude"):
    if record is None:
        return {"state": "idle"}
    if not membership.can_deliver(agent, record["session"], revision=record["revision"]):
        label = "cancelled"
    elif record["confirmed_at"] is not None:
        label = "confirmed"
    elif now >= record["expires_at"]:
        label = "expired"
    else:
        label = "sent" if record["sent_at"] is not None else "queued"
    return dict(record, state=label)


def _provider(agent):
    store._agent(agent)
    return store.agent_profiles()[agent]["provider"]


def status(agent="claude"):
    provider = _provider(agent)
    if provider == "ssh":                   # another computer: confirmed by its own ack (T23531.8)
        from agi import ssh_participants
        return ssh_participants.test_status(agent)
    if provider == "on-demand":
        from agi.on_demand import Participant
        return Participant(agent).delivery_status()
    if provider == "codex":
        from agi.bridge import Watcher
        return Watcher(agent).status()
    return _state(_read(agent), time.time(), agent)


def pending_for(session, agent="claude"):
    current = status(agent)
    return current["state"] == "queued" and current["session"] == session


def request(agent="claude", *, expected=None):
    """Queue a ping only when a person asks to test the selected live session."""
    provider = _provider(agent)
    if provider == "ssh":
        from agi import ssh_participants
        return ssh_participants.request_test(agent)
    if provider == "on-demand":
        from agi.on_demand import Participant
        return Participant(agent).request_test(expected)
    if provider == "codex":
        from agi.bridge import Watcher
        return Watcher(agent).probe(expected=expected)
    with store._locked(exclusive=True):
        if store.agent_profiles()[agent]["provider"] != "claude":
            raise ValueError("A Claude delivery test needs a Claude participant.")
        current = membership.status(agent)
        if expected is not None and current["revision"] != expected:
            raise ValueError("The selected session changed. Check /who again.")
        if not current["joined"] or not current["reachable"]:
            raise ValueError(f"Join the {store.agent_profiles()[agent]['label']} session before testing its delivery.")
        if status(agent)["state"] in ("queued", "sent"):
            raise ValueError(f"A {store.agent_profiles()[agent]['label']} delivery test is already pending.")
        record = dict(id=uuid.uuid4().hex, session=current["session"], revision=current["revision"],
                      expires_at=time.time() + TIMEOUT, sent_at=None, confirmed_at=None)
        store._atomic_json(_path(agent), record)
        return _state(record, time.time(), agent)


def take_pending(session, revision, agent="claude"):
    """Reserve one send for the selected channel. Expired requests stay quiet, and a paused delivery reserves nothing:
    the test stays queued until it resumes (or expires)."""
    with store._locked(exclusive=True):
        record = _read(agent)
        now = time.time()
        if (_state(record, now, agent)["state"] != "queued"
                or (record["session"], record["revision"]) != (session, revision)):
            return None
        if membership.delivery_paused(agent):      # pausing takes this same lock: a paused test stays queued
            return None
        record["sent_at"] = now
        store._atomic_json(_path(agent), record)
        return record["id"]


def unreserve(session, revision, probe_id, agent="claude"):
    """Put a reservation back to queued when its send was refused before anything was written (the watcher held it on
    purpose, e.g. a pause that landed after the reservation). Only that exact test: the id, session and revision
    must match, and it must still be a sent, unconfirmed, unexpired one. False when nothing was put back. A send
    that failed or only partly wrote stays reserved: whether it arrived is not known then."""
    with store._locked(exclusive=True):
        record = _read(agent)
        if (record is None or _state(record, time.time(), agent)["state"] != "sent"
                or (record["id"], record["session"], record["revision"]) != (probe_id, session, revision)):
            return False
        record["sent_at"] = None
        store._atomic_json(_path(agent), record)
        return True


def confirm(session, probe_id, agent="claude"):
    """Accept a reply to the current probe without changing the conversation ack."""
    store._request_id(probe_id)
    with store._locked(exclusive=True):
        record = _read(agent)
        now = time.time()
        current = _state(record, now, agent)
        if current["state"] not in ("sent", "confirmed") or (record["session"], record["id"]) != (session, probe_id):
            raise ValueError("There is no matching delivery test for this Claude participant session.")
        if record["confirmed_at"] is None:
            record["confirmed_at"] = now
            store._atomic_json(_path(agent), record)
        return _state(record, now, agent)
