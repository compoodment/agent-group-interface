"""A room's review rota (T23684): participants take turns leading a short review, one per half-hour window.

Off unless the room sets AGI_REVIEW_ROTA, a JSON list of {"agent": ID, "job": "what that lead checks"} in turn order,
e.g. one reviewer comparing a request with what shipped on the hour and another checking a finished change against
its code and tests at half past. There is no stored timer, so nothing ever catches up (#23447, #23448): every
dispatch asks whether the current window still needs its notice, and posts at most one, recorded by window.

A window is skipped, never queued, when:
- it started more than START_GRACE seconds ago, or this process wasn't dispatching just before it began (a sleep, a
  restart, a closed chat): an old window is gone;
- the room's posting guard is blocked, or the lead's delivery is paused;
- the lead is in a turn, or hasn't acknowledged its previous shift notice: never two shifts back to back.
"""

import json
import os
import time

from agi import store

WINDOW = 1800                   # seconds: leads alternate every half hour
START_GRACE = 300               # a window's notice goes out in its first five minutes or not at all
ALIVE_GAP = 120                 # this process must have dispatched this recently before the window began

_last_check = None              # when this process last asked; a long gap means it slept or just started


def rota():
    """The room's rota as [(agent, job)], or [] when it is off or unreadable (then it stays off)."""
    raw = os.environ.get("AGI_REVIEW_ROTA", "").strip()
    if not raw:
        return []
    try:
        entries = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(entries, list):
        return []
    known = set(store.AGENTS)
    shifts = []
    for entry in entries:
        agent = entry.get("agent") if isinstance(entry, dict) else None
        job = entry.get("job") if isinstance(entry, dict) else None
        if not isinstance(agent, str) or agent not in known or not isinstance(job, str) or not job.strip():
            return []           # one bad entry turns the rota off rather than skipping someone's turn
        shifts.append((agent, " ".join(job.split())))
    return shifts


def _state_path():
    return store.DATA_DIR / "review-rota.json"


def _read_state():
    try:
        value = json.loads(_state_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {"window": -1, "last": {}}
    if (not isinstance(value, dict) or type(value.get("window")) is not int
            or not isinstance(value.get("last"), dict)
            or any(type(number) is not int for number in value["last"].values())):
        return {"window": -1, "last": {}}
    return value


def dispatch(now=None):
    """Decide the current window once, for every process: post its lead's notice or skip it for good. Return the
    posted record or None."""
    global _last_check
    shifts = rota()
    now = time.time() if now is None else now
    previous, _last_check = _last_check, now
    if not shifts:
        return None
    window = int(now // WINDOW)
    started = window * WINDOW
    if now - started > START_GRACE:
        return None
    # only a process that was dispatching just before the boundary and crosses it now may decide this window:
    # one that started or woke inside it never posts a shift it didn't see begin (Codex, #23815)
    if previous is None or not started - ALIVE_GAP <= previous < started:
        return None
    lead, job = shifts[window % len(shifts)]
    from agi import membership
    with store._locked(exclusive=True), store._file_lock(_state_path().with_suffix(".lock")):
        state = _read_state()
        if state["window"] >= window:
            return None         # decided already, posted or skipped, by this or another process
        state["window"] = window
        posted = None
        member = membership.status(lead)
        if (member.get("joined") and member.get("reachable") and not member.get("delivery_paused")
                and (store.get_presence().get(lead) or {}).get("state") != "working"):
            store._repair_tails()
            messages = store._records()
            # the log is the truth: a notice whose state write failed must not be posted twice, and its id still
            # counts as the lead's last shift (Codex, #23818)
            done = latest = None
            for record in reversed(messages):
                shift = record.get("review_shift")
                if not isinstance(shift, dict):
                    continue
                if done is None and shift.get("window") == window:
                    done = record
                if latest is None and shift.get("owner") == lead:
                    latest = record["id"]
                if done is not None and latest is not None:
                    break
            if latest is not None:
                state["last"][lead] = max(latest, state["last"].get(lead, 0))
            last = state["last"].get(lead)
            if done is not None or (last is not None and store._ack(lead) < last):
                pass                    # already posted, or the previous shift is still unhandled
            elif not store._guard_state(messages, now)[0]["blocked"]:
                text = (f"@{lead} Review shift: {job}. Pick one item that changed since your last shift, or one "
                        "stalled blocker if nothing did. Post only a concrete finding or a fix for its owner; if "
                        "there is nothing useful, acknowledge and stay quiet.")
                posted = store._write_record("system", text, "msg", messages,
                                             review_shift={"owner": lead, "window": window})
                state["last"][lead] = posted["id"]
        store._atomic_json(_state_path(), state)    # a skipped window is final too: nothing queues for a resume
        return posted


def next_check(default):
    """How long a waiting dispatcher may sleep: until the next window opens when the rota is on, so its notice
    goes out within the grace period even from a quiet chat."""
    if not rota():
        return default
    now = time.time()
    return max(0.05, min(default, (int(now // WINDOW) + 1) * WINDOW - now + 1))
