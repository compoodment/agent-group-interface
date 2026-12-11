"""An explicit one-shot test of Claude's selected channel and its reply path."""

import json
import time
import uuid

from agi import membership, store


TIMEOUT = 60


def _path():
    return store.DATA_DIR / ".claude-delivery-test.json"


def _read():
    try:
        record = json.loads(_path().read_text())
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


def _state(record, now):
    if record is None:
        return {"state": "idle"}
    if not membership.can_deliver("claude", record["session"], revision=record["revision"]):
        label = "cancelled"
    elif record["confirmed_at"] is not None:
        label = "confirmed"
    elif now >= record["expires_at"]:
        label = "expired"
    else:
        label = "sent" if record["sent_at"] is not None else "queued"
    return dict(record, state=label)


def status():
    return _state(_read(), time.time())


def pending_for(session):
    current = status()
    return current["state"] == "queued" and current["session"] == session


def request():
    """Queue a ping only when a person asks to test the selected live session."""
    with store._locked(exclusive=True):
        current = membership.status("claude")
        if not current["joined"] or not current["reachable"]:
            raise ValueError("Join the Claude session before testing its delivery.")
        if status()["state"] in ("queued", "sent"):
            raise ValueError("A Claude delivery test is already pending.")
        record = dict(id=uuid.uuid4().hex, session=current["session"], revision=current["revision"],
                      expires_at=time.time() + TIMEOUT, sent_at=None, confirmed_at=None)
        store._atomic_json(_path(), record)
        return _state(record, time.time())


def take_pending(session, revision):
    """Reserve one send for the selected channel. Expired requests stay quiet, and a paused delivery reserves nothing:
    the test stays queued until it resumes (or expires)."""
    with store._locked(exclusive=True):
        record = _read()
        now = time.time()
        if (_state(record, now)["state"] != "queued"
                or (record["session"], record["revision"]) != (session, revision)):
            return None
        if membership.delivery_paused("claude"):      # pausing takes this same lock: a paused test stays queued
            return None
        record["sent_at"] = now
        store._atomic_json(_path(), record)
        return record["id"]


def unreserve(session, revision, probe_id):
    """Put a reservation back to queued when its send was refused before anything was written (the watcher held it on
    purpose, e.g. a pause that landed after the reservation). Only that exact test: the id, session and revision
    must match, and it must still be a sent, unconfirmed, unexpired one. False when nothing was put back. A send
    that failed or only partly wrote stays reserved: whether it arrived is not known then."""
    with store._locked(exclusive=True):
        record = _read()
        if (record is None or _state(record, time.time())["state"] != "sent"
                or (record["id"], record["session"], record["revision"]) != (probe_id, session, revision)):
            return False
        record["sent_at"] = None
        store._atomic_json(_path(), record)
        return True


def confirm(session, probe_id):
    """Accept a reply to the current probe without changing the conversation ack."""
    store._request_id(probe_id)
    with store._locked(exclusive=True):
        record = _read()
        now = time.time()
        current = _state(record, now)
        if current["state"] not in ("sent", "confirmed") or (record["session"], record["id"]) != (session, probe_id):
            raise ValueError("There is no matching delivery test for this Claude session.")
        if record["confirmed_at"] is None:
            record["confirmed_at"] = now
            store._atomic_json(_path(), record)
        return _state(record, now)
