"""Scheduled jobs (T23684): agents take turns doing a recurring job, one turn per interval.

A room lists its jobs in AGI_SCHEDULES, a JSON list such as

    [{"name": "Review", "every": 30, "turns": ["gemini", "opencode"],
      "job": "check one recent change against what was asked", "only_if_new": true}]

Each job's interval (minutes) splits time into windows; the window's turn goes to the next agent in `turns`.
A window is recorded by its start time, so changing a job's interval never silences it (Codex, #23852).
There is no stored timer, so nothing ever catches up (#23447, #23448). Each window is decided once for the room, by
the first dispatcher that saw it begin, and recorded in schedules.json: it posts `@owner Name: job`, a system
notice carrying a schedule_turn receipt, or skips the window for good. A window is skipped when:
- it began more than its grace period ago, or the deciding process wasn't dispatching just before it began (a
  sleep, a restart, a closed chat);
- the room's posting guard is blocked, or the owner hasn't joined, is unreachable, paused or in a turn, or hasn't
  handled its previous turn of this job;
- the job sets only_if_new and no agent has posted since the job's previous turn (or at all, before its
  first turn).
The log is checked before posting, so a turn whose state write failed is never posted twice (Codex, #23818).
"""

import json
import os
import time

from agi import store

ALIVE_GAP = 120                 # a deciding process must have dispatched this recently before the window began
MAX_GRACE = 300                 # a window's notice goes out in its first five minutes (less for short intervals)
NAME_LIMIT = 40

_last_check = None              # when this process last dispatched; a long gap means it slept or just started


def jobs():
    """The room's jobs as dicts, or [] when the setting is missing or invalid (then nothing is scheduled)."""
    raw = os.environ.get("AGI_SCHEDULES", "").strip()
    if not raw:
        return []
    try:
        entries = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(entries, list):
        return []
    # the room's registered agents, read now: store.AGENTS holds only the native ones until the process
    # first reads the chat, which silently dropped every job naming Gemini or OpenCode
    known, names, result = set(store.agent_profiles()), set(), []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) - {"name", "every", "turns", "job", "only_if_new", "required_reply"}:
            return []
        name, every, turns, job = (entry.get(key) for key in ("name", "every", "turns", "job"))
        only_if_new = entry.get("only_if_new", False)
        required_reply = entry.get("required_reply", False)   # its owner must answer the notice itself (T24970)
        if (not isinstance(name, str) or not 0 < len(name.strip()) <= NAME_LIMIT or not name.isprintable()
                or ":" in name or name.strip() in names
                or type(every) is not int or not 10 <= every <= 1440
                or not isinstance(turns, list) or not turns
                or any(not isinstance(agent, str) or agent not in known for agent in turns)
                or not isinstance(job, str) or not job.strip() or type(only_if_new) is not bool
                or type(required_reply) is not bool):
            return []           # one bad entry turns every job off rather than running a half-read setting
        names.add(name.strip())
        result.append(dict(name=name.strip(), every=every, turns=list(turns), job=" ".join(job.split()),
                           only_if_new=only_if_new, required_reply=required_reply))
    return result


def _state_path():
    return store.DATA_DIR / "schedules.json"


def _read_state():
    try:
        value = json.loads(_state_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _job_state(state, name):
    entry = state.get(name)
    if (not isinstance(entry, dict) or type(entry.get("start")) is not int
            or not isinstance(entry.get("last"), dict)
            or any(type(number) is not int for number in entry["last"].values())):
        entry = {"start": -1, "last": {}}
    state[name] = entry
    return entry


def dispatch(now=None):
    """Decide every job's current window once for the room; return the notices posted now."""
    global _last_check
    scheduled = jobs()
    now = time.time() if now is None else now
    previous, _last_check = _last_check, now
    posted = []
    for job in scheduled:
        notice = _dispatch_job(job, now, previous)
        if notice is not None:
            posted.append(notice)
    return posted


def _dispatch_job(job, now, previous):
    length = job["every"] * 60
    window = int(now // length)
    started = window * length   # decisions and receipts use this timestamp, so a changed interval keeps working
    if now - started > min(MAX_GRACE, length // 2):
        return None
    # only a process that was dispatching just before the boundary and crosses it now may decide this window:
    # one that started or woke inside it never posts a turn it didn't see begin (Codex, #23815)
    if previous is None or not started - ALIVE_GAP <= previous < started:
        return None
    owner = job["turns"][window % len(job["turns"])]
    from agi import membership
    with store._locked(exclusive=True), store._file_lock(_state_path().with_suffix(".lock")):
        state = _read_state()
        entry = _job_state(state, job["name"])
        if entry["start"] >= started:
            return None         # decided already, posted or skipped, by this or another process
        entry["start"] = started
        posted = None
        member = membership.status(owner)
        if (member.get("joined") and member.get("reachable") and not member.get("delivery_paused")
                and (store.get_presence().get(owner) or {}).get("state") != "working"):
            store._repair_tails()
            messages = store._records()
            done, last_owner, last_turn, newest = None, None, None, 0
            for record in reversed(messages):
                turn = record.get("schedule_turn")
                if isinstance(turn, dict) and turn.get("schedule") == job["name"]:
                    if done is None and turn.get("start") == started:
                        done = record
                    if last_owner is None and turn.get("owner") == owner:
                        last_owner = record["id"]
                    if last_turn is None:
                        last_turn = record["id"]
                elif not newest and record["kind"] == "msg" and record["sender"] != "system":
                    newest = record["id"]
                if done is not None and last_owner is not None and last_turn is not None and newest:
                    break
            if last_owner is not None:
                entry["last"][owner] = max(last_owner, entry["last"].get(owner, 0))
            unhandled = entry["last"].get(owner) is not None and store._ack(owner) < entry["last"][owner]
            # with only_if_new, a turn needs an agent message after the job's last turn, or any at all before
            # its first: an empty room has nothing to look at (Codex, #23852)
            quiet = job["only_if_new"] and (not newest or (last_turn is not None and newest < last_turn))
            if (done is None and not unhandled and not quiet
                    and not store._guard_state(messages, now)[0]["blocked"]):
                text = f"@{owner} {job['name']}: {job['job']}"
                posted = store._write_record("system", text, "msg", messages,
                                             schedule_turn={"schedule": job["name"], "owner": owner,
                                                            "start": started,
                                                            # carried on the notice, so the rule applies from the
                                                            # turn it was on, never to earlier ones (Codex, #24991)
                                                            **({"required_reply": True} if job["required_reply"]
                                                               else {})})
                entry["last"][owner] = posted["id"]
        store._atomic_json(_state_path(), state)    # a skipped window is final too: nothing queues for a resume
        return posted


def next_check(default):
    """How long a waiting dispatcher may sleep: until the next window of any job opens, so a turn goes out within
    its grace period even from a quiet chat."""
    scheduled = jobs()
    if not scheduled:
        return default
    now = time.time()
    soonest = min((int(now // (job["every"] * 60)) + 1) * job["every"] * 60 - now for job in scheduled)
    return max(0.05, min(default, soonest + 1))


def overview():
    """Each scheduled job configured now, as the room runs it: cadence, turns, whether a reply is required, its latest
    notice, the last answer its owner gave to one (notice, reply, time) and the notices still waiting for a reply,
    with whether the owner has handled them (T25039; Codex, #25147). One pass over the whole chat. A job no longer
    configured isn't listed, though Watch still reports its unanswered notices."""
    notices, latest, answered, waiting = {}, {}, {}, {}
    for message in store.read_messages():
        turn = message.get("schedule_turn")
        if turn:
            notices[message["id"]] = turn
            latest[turn["schedule"]] = dict(id=message["id"], owner=turn["owner"], ts=message["ts"])
            if turn.get("required_reply"):
                waiting[message["id"]] = turn
        elif message["kind"] == "msg" and message.get("reply_to") in notices:
            turn = notices[message["reply_to"]]
            if message["sender"] == turn["owner"]:
                answered[turn["schedule"]] = dict(notice=message["reply_to"], reply=message["id"], ts=message["ts"])
                waiting.pop(message["reply_to"], None)
    outstanding = {}
    for number, turn in waiting.items():
        outstanding.setdefault(turn["schedule"], []).append(dict(
            id=number, owner=turn["owner"], handled=store.get_ack(turn["owner"]) >= number))
    return [dict(name=job["name"], every=job["every"], turns=job["turns"], only_if_new=job["only_if_new"],
                 required_reply=job["required_reply"], last=latest.get(job["name"]),
                 last_answer=answered.get(job["name"]), unanswered=outstanding.get(job["name"], []))
            for job in jobs()]
