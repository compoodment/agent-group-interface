"""Retire an agent: settle its work, keep its ID and label for history, and stop it (T22848.1).

Order (Codex, #24814, #24842): one locked step reads what the agent holds, records a durable intent (where its work
goes, the original listing) and sets the retired mark, so from then on nothing new can reach it: no claim, to-do,
handoff, session, delivery or post. Then each piece of work moves through the ordinary store calls, each checked
against the current state, so a rerun after a crash skips what already moved. One notice, posted at most once.
Then the runner and membership stop. Rerunning `retire` finishes whatever a crash left.
"""

import hashlib
import uuid

from agi import membership, store


def _intent_path(agent):
    return store.DATA_DIR / "retiring" / f"{agent}.json"


def _key(intent, *parts):
    """A stable request ID per step of one retirement, so a retry never repeats a move."""
    return hashlib.sha256("|".join((intent["id"], *map(str, parts))).encode()).hexdigest()[:32]


def retire(agent, to=None):
    store._agent(agent)
    path = _intent_path(agent)
    intent = store.begin_retirement(agent, to, path, uuid.uuid4().hex)
    if intent is None:                                  # finished already: only make sure nothing still runs
        _stop(agent)
        return dict(retired=agent, to=None, tasks=[], files=[], todos=[], already=True)
    to = intent["to"]
    work = store.work_of(agent)                         # after the mark: nothing new can join this list
    moved = dict(tasks=[], files=[], todos=[])
    for number in work["tasks"]:
        store.release_task(agent, number, handoff_to=to, note=f"{agent} retired; this is yours now",
                           result=f"Handed on: {agent} was retired", check="none: retired before finishing",
                           skills="none, because it was handed on by retirement")
        moved["tasks"].append(number)
    for claimed in work["files"]:
        try:
            store.append_message(agent, claimed, kind="release")
        except store.ClaimConflict:
            if store.active_claims().get(claimed) == agent:
                raise
            continue                                    # another run of this retirement released it first
        moved["files"].append(claimed)
    for item in work["todos"]:
        changes = {field: to for field in ("owner", "next_actor") if item.get(field) == agent}
        actor = agent if item["owner"] == agent else item["owner"]   # only a to-do's owner may change it
        store.update_todo(actor, item["id"], item["revision"], request_id=_key(intent, "todo", item["id"]),
                          **changes)                    # its wait, asked question and other actor stay
        moved["todos"].append(item["id"])
    where = f"; its work goes to {to}: {intent['work']}" if to and intent.get("work") else ""
    store.post_system_once(f"{agent} retired. It keeps its name in the history{where}.", intent["after"])
    _stop(agent)
    path.unlink(missing_ok=True)
    return dict(retired=agent, to=to, **moved)


def _stop(agent):
    """Stop what still runs for it. Each step is safe to repeat, and none can bring it back."""
    from agi import on_demand
    if store.agent_profiles()[agent]["provider"] not in ("claude", "codex"):
        try:
            on_demand.Agent(agent).stop()
        except (OSError, ValueError):
            pass                                        # the retired mark already refuses its delivery
    membership.leave(agent)
    membership.set_delivery_paused(agent, True)
