"""What went wrong, cheaply (T24388, the user's #24377): one short list of problems for a scheduled Watch turn,
instead of whole status and to-do lists. Each problem has a stable key, so a caller can ask for only what is new
since its own previous look. Reads only; never fixes anything."""
from datetime import datetime
import json
import time

from agi import addressing, membership, schedules, store
from agi import decisions as choice_text

QUIET_CLAIM = 2 * 3600          # a claim with no post from its holder for this long
STALE_TODO = 24 * 3600          # a to-do untouched for this long while it waits on an agent
RECENT = 2000                   # how many recent messages to read for the holders' last posts
LONG_CHECK = 30 * 60            # a check or merge still running after this long
IDLE_WITH_WORK = 20 * 60        # an agent with ready to-dos that has neither posted nor worked for this long
REMOTE_LATE = 15 * 60           # a message to an agent on another computer unread this long


def _seconds(stamp):
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError):
        return None


def problems(now=None):
    """[{key, owner, text}], most urgent kinds first."""
    now = time.time() if now is None else now
    found = []
    profiles = store.agent_profiles()
    claimed = [task for task in store.list_tasks() if task.get("state") == "claimed"]
    holding = {task["owner"] for task in claimed}
    for agent, profile in profiles.items():
        if profile.get("provider") == "on-demand":
            from agi.on_demand import Agent
            try:
                state = Agent(agent).status()
            except (OSError, ValueError):
                found.append(dict(key=f"agent:{agent}:unreadable", owner=agent, text=f"{agent}'s runner state can't be read"))
                continue
            if state.get("enabled") and not state.get("running"):
                found.append(dict(key=f"agent:{agent}:not-running", owner=agent, text=f"{agent} is not running"))
            elif state.get("status") == "error":
                found.append(dict(key=f"agent:{agent}:error", owner=agent,
                                  text=f"{agent} couldn't finish its turn: {state.get('error') or 'no detail'}"))
        else:
            try:
                member = membership.status(agent)
            except (OSError, ValueError):
                continue
            if member.get("joined") and not member.get("reachable") and agent in holding:
                found.append(dict(key=f"agent:{agent}:silent", owner=agent,
                                  text=f"{agent} holds a request but AGI has no live contact with it"))
    last_post, last_post_id = {}, {}
    recent = store.read_messages(max(0, store.last_id() - RECENT))
    for message in recent:
        if message.get("kind") == "msg":
            last_post[message["sender"]] = _seconds(message.get("ts")) or 0
            last_post_id[message["sender"]] = message["id"]
    todos, ready_by_agent = store.watch_todos(profiles, now)
    # a choice put to the user (1a/1b) that only a post holds: it never reached the user's list, so the user found it by
    # chance (#26609). Answered, marked or asked by a to-do: fine
    asked = {item.get("asked_id") for item in todos}
    replied = {message.get("reply_to") for message in recent if message["sender"] == store.USER}
    for message in recent:
        if (message.get("kind") == "msg" and message["sender"] in profiles and "decision_prompt" not in message
                and message["id"] not in asked and message["id"] not in replied
                and choice_text.unmarked_choices(addressing.prose_lines(
                    addressing.REPLY_PREFIX.sub("", message["text"], count=1)))):
            found.append(dict(key=f"question:{message['id']}", owner=message["sender"],
                              text=f"{message['sender']} put a numbered choice to the user in #{message['id']} that "
                                   f"isn't on their list: add a to-do with --next-actor user --asked "
                                   f"{message['id']}, or mark the question"))
    # a paused agent's open to-dos: its role is taken over (the user, #25344, 1a #25388), so the room is told once per
    # pause what it left; the key holds while the pause does, so a week away is one finding (Gemini, #25411)
    for agent, profile in profiles.items():
        if profile.get("retired"):
            continue
        try:
            paused = membership.status(agent).get("delivery_paused")
        except (OSError, ValueError):
            continue
        left = sorted(item["id"] for item in todos if item.get("owner") == agent and item.get("result") is None)
        if paused and left:
            shown = ", ".join(f"T{number}" for number in left[:6]) + (f" and {len(left) - 6} more" if len(left) > 6 else "")
            found.append(dict(key=f"paused:{agent}", owner="everyone",
                              text=f"{agent} is paused with {len(left)} open to-do{'s' if len(left) > 1 else ''}: "
                                   f"{shown}; hand them over or take them up"))
    # idle with ready work (the user, waking to a quiet chat): someone has to notice before the user does
    try:
        presence = store.get_presence()
    except (OSError, ValueError):
        presence = {}
    for agent, ready in ready_by_agent.items():
        # quiet since its last post, or, with none in the recent window, since its newest ready to-do last changed:
        # never since 1970 (Gemini, #24800)
        since = last_post.get(agent) or max((_seconds(item.get("updated_at")) or 0 for item in ready), default=0)
        quiet = now - since if since else 0
        try:
            paused = membership.delivery_paused(agent)   # you paused its messages: not neglect (Gemini, #24796)
        except (OSError, ValueError):
            paused = False
        if (ready and quiet > IDLE_WITH_WORK and not paused
                and (presence.get(agent) or {}).get("state") != "working"):
            found.append(dict(key=f"idle:{agent}:{last_post_id.get(agent, 0)}", owner=agent,
                              text=f"{agent} has {len(ready)} ready to-do{'s' if len(ready) != 1 else ''} "
                                   f"(T{ready[0]['id']} first) and hasn't posted or worked for {int(quiet // 60)} min"))
    # a scheduled job naming a retired agent would run at a reduced rate for good (retire refuses it at the
    # retirement itself, #25070): a launcher edit afterwards is the remaining path, so Watch names the fix
    try:
        config = schedules.read_config()
        validated = schedules.validate(config["jobs"]) if config is not None else None
    except (OSError, ValueError):
        config = validated = None
    if config is not None and config.get("enabled") and validated is not None:
        jobs = validated
        saved_names = {job["name"] for job in validated}
    else:
        jobs = []
        saved_names = None
    active_schedule_owners = {
        job["name"]: set(job.get("turns", ())) | set(job.get("fallback", ()))
        for job in jobs
    }
    # a required notice its owner handled without answering it (T24970): the notice's own reply, a normal
    # message, is the only proof; a notice not yet handled is a delivery matter, not a skip (Codex, #24991).
    # Superseded notices stay in problems() so an unseen skip still surfaces once in since_last(), then clear
    # from still once seen (T29732; Claude #29729).
    unanswered, answered_by_owner = store.schedule_notice_summary()
    for notice in unanswered:                          # the whole chat, not the recent window (Codex, #25047)
        turn = notice["schedule_turn"]
        owner = turn["owner"]
        schedule_name = turn["schedule"]
        try:
            handled = store.get_ack(owner) >= notice["id"]
        except (OSError, ValueError):
            continue
        if handled:
            eligible = active_schedule_owners.get(schedule_name)
            suffix = ""
            superseded = False
            if eligible is None:
                suffix = " (schedule inactive or unavailable)"
                if saved_names is not None and schedule_name not in saved_names:
                    superseded = True
            elif owner not in eligible:
                suffix = " (schedule reassigned)"
                superseded = any(answered_by_owner.get((other, schedule_name), 0) > notice["id"]
                                 for other in eligible)
            else:
                superseded = answered_by_owner.get((owner, schedule_name), 0) > notice["id"]
            item = dict(key=f"unanswered:{notice['id']}",
                        group=f"unanswered:{owner}:{schedule_name}",
                        owner=owner,
                        text=f"{owner} handled the {schedule_name} notice #{notice['id']} without answering it{suffix}")
            if superseded:
                item["superseded"] = True
            found.append(item)
    # a question the user replied to in words the parser couldn't read as picks: its asker has to read and close it
    # (#25206); it no longer sits on the user's list
    try:
        decisions = store.list_decisions()
    except (OSError, ValueError):
        decisions = []
    for question in decisions:
        if question.get("tracked") and question.get("closure") is None and question.get("review_answer_id"):
            missing = sorted({code[:-1] for code in question["choices"]} - question["selections"].keys(), key=int)
            then = (f"settle or ask again point{'s' if len(missing) > 1 else ''} {', '.join(missing)}" if missing
                    else "close the question")       # a point still open isn't closed for the user (Codex, #25224)
            found.append(dict(key=f"review:{question['question_id']}:{question['review_answer_id']}",
                              owner=question["asker"],
                              text=f"{question['asker']}: the user replied to question #{question['question_id']} in "
                                   f"#{question['review_answer_id']}; read it, then {then}"))
    for job in jobs:
        for agent in job.get("turns", ()):
            if (profiles.get(agent) or {}).get("retired"):
                # a retired agent reads no Watch: the room fixes it, as for a stale process (Claude's review)
                found.append(dict(key=f"schedule:{job['name']}:retired:{agent}", owner="everyone",
                                  text=f"the scheduled job {job['name']} names the retired agent {agent}; "
                                       f"change it with agi schedules set"))
    # schedules live in the chat folder now: a launch setting left over is ignored, and a damaged file runs no job
    if schedules.leftover():
        found.append(dict(key="schedule:leftover-setting", owner="everyone",
                          text=f"a running AGI window was started with {schedules.LEFTOVER}, which is ignored now: "
                               f"scheduled jobs come from {schedules.config_path().name} (agi schedules). Leave it "
                               "out of the launch settings and restart windows started with it"))
    try:
        config = schedules.read_config()
        if config is not None and config["enabled"]:
            schedules.validate(config["jobs"])
    except (OSError, ValueError) as error:
        found.append(dict(key="schedule:invalid", owner="everyone",
                          text=f"no scheduled job runs: {error}. Fix it with agi schedules set"))
    # a message to an agent on another computer that it hasn't read: its connection proves delivery only, so
    # "unread and old" is what Watch can see, and quiet traffic can't prove the link is alive
    fallback = "everyone"           # a user, missing or retired sender reads no Watch of its own
    routing = store.routing()
    for agent, profile in profiles.items():
        if profile.get("provider") != "ssh" or profile.get("retired"):
            continue
        try:
            ack = store.get_ack(agent)
        except (OSError, ValueError):
            found.append(dict(key=f"remote:{agent}:cursor-broken", owner=fallback,
                              text=f"{agent}'s read position can't be read"))
            continue
        for message in store.read_messages(ack):            # the whole unread range, uncapped
            if message["sender"] == agent or not routing.addressed_to(message, agent):
                continue
            stamp = _seconds(message.get("ts"))
            if stamp is None or now - stamp <= REMOTE_LATE:
                continue            # a clock correction can reorder times, so skip and keep scanning
            sender = message["sender"]
            owner = sender if sender in store.AGENTS and not (profiles.get(sender) or {}).get("retired") else fallback
            found.append(dict(key=f"remote:{agent}:{message['id']}", owner=owner,
                              text=f"#{message['id']} has sat unread for {agent} for {int((now - stamp) // 60)} min "
                                   f"({agent} has read up to #{ack})"))
            break                   # the oldest eligible one, once per ID
    for task in claimed:
        since = max(last_post.get(task["owner"], 0), _seconds(task.get("event_ts")) or 0)
        if since and now - since > QUIET_CLAIM:
            found.append(dict(key=f"claim:{task['id']}", owner=task["owner"],
                              text=f"#{task['id']} held by {task['owner']} with no post for {int((now - since) // 3600)}h"))
    # a to-do waiting on the user with no plain question first, from before that was required (#25707): its owner
    # rewords it, so the user's list asks rather than shows agent notes
    for item in todos:
        if (item.get("result") is None and item.get("next_actor") == store.USER and item.get("owner") != store.USER
                and not store.plain_ask(item.get("next_action") or "")):
            found.append(dict(key=f"todo:{item['id']}:no-ask", owner=item["owner"],
                              text=f"T{item['id']} waits on the user without a plain question first; start its next "
                                   f"action with the question they answer"))
    for item in todos:
        actor = item.get("next_actor")
        if item.get("due_at") and item["due_at"] < now:
            found.append(dict(key=f"todo:{item['id']}:overdue", owner=item["owner"],
                              text=f"T{item['id']} is overdue ({item.get('name') or item['title'][:50]})"))
        elif (actor and actor != store.USER and not item.get("wait_for")   # a wait isn't stuck (Codex, #24611)
              and not item.get("held")                                     # an explicit hold isn't stuck (T29165)
              and not (item.get("due_at") and item["due_at"] > now)        # nor is one dated later
              and now - (_seconds(item.get("updated_at")) or now) > STALE_TODO):
            found.append(dict(key=f"todo:{item['id']}:stale", owner=item["owner"],
                              text=f"T{item['id']} hasn't moved for a day; next: {actor}"))
    try:                                    # landed but not live: a long-running process on older code (#24432)
        from agi import runtime
        current = runtime.revision(runtime.ROOT)
        equivalent = {}
        for process in runtime.processes() if current else ():
            if process.get("revision") and process["revision"] != current:
                loaded = process["revision"]
                if loaded not in equivalent:
                    equivalent[loaded] = runtime.same_code(loaded, current)
                if equivalent[loaded]:
                    continue
                found.append(dict(key=f"process:{process['pid']}:{process['revision'][:12]}",
                                  owner=process.get("agent") or process.get("role") or "everyone",
                                  text=f"{process.get('agent') or ''} {process.get('role')} runs {process['revision'][:7]}, "
                                       f"main is {current[:7]}".strip()))
    except (OSError, ValueError):
        pass
    try:                                    # a check or merge running long: probably stuck
        from agi import gates
        for row in gates.recent():
            if row["live"] and now - row["started_at"] > LONG_CHECK:
                found.append(dict(key=f"check:{row['run_id']}", owner=row["project"],
                                  text=f"{row['project']} check of {row['branch']} running for {int((now - row['started_at']) // 60)} min"))
    except (OSError, ValueError):
        pass
    return found


def _posted_since(agent, when):
    """Whether the agent reported after `when` (wall-clock seconds). An agent with scheduled turns reports by
    replying to one of them, so an unrelated post can't confirm a finding it never listed (OpenCode, #24662);
    a caller with no scheduled turns, such as a person running `agi watch`, by any message."""
    recent = store.read_messages(max(0, store.last_id() - RECENT))
    turns = {message["id"] for message in recent if (message.get("schedule_turn") or {}).get("owner") == agent}
    for message in reversed(recent):
        stamp = _seconds(message.get("ts"))
        if stamp is not None and stamp <= when:
            return False
        if message.get("sender") == agent and message.get("kind") == "msg" and (
                not turns or message.get("reply_to") in turns):
            return True
    return False


def _group(problem):
    """Stable group identity for still/solved counting; ordinary problems are their own group."""
    return problem.get("group") or problem["key"]


_REASONS = {
    "question": "unmarked question",
    "paused": "paused agent with open to-dos",
    "idle": "idle with ready work",
    "unanswered": "unanswered schedule",
    "review": "reply needs review",
    "claim": "quiet claim",
    "process": "process on older code",
    "check": "long-running check",
}
_AGENT_REASONS = {
    "unreadable": "runner state unreadable",
    "not-running": "agent not running",
    "error": "agent error",
    "silent": "agent unreachable",
}
_TODO_REASONS = {
    "no-ask": "to-do missing plain question",
    "overdue": "overdue to-do",
    "stale": "stale to-do",
}


def _reason(problem):
    """Short human-readable reason for a Watch finding's key."""
    parts = problem["key"].split(":")
    kind = parts[0]
    if kind == "agent" and len(parts) >= 3:
        return _AGENT_REASONS.get(parts[2], "agent issue")
    if kind == "todo" and len(parts) >= 3:
        return _TODO_REASONS.get(parts[2], "to-do issue")
    if kind == "remote":
        return "remote cursor unreadable" if len(parts) >= 3 and parts[2] == "cursor-broken" else "unread remote mention"
    if kind == "schedule":
        if len(parts) >= 3 and parts[2] == "retired":
            return "schedule names retired agent"
        if len(parts) >= 2 and parts[1] == "leftover-setting":
            return "leftover schedule setting"
        if len(parts) >= 2 and parts[1] == "invalid":
            return "invalid schedule config"
        return "schedule issue"
    return _REASONS.get(kind, kind)


def _still_summary(current, seen, seen_groups_map):
    """Readable grouped breakdown of still-open groups from the same snapshot, in stable order (T29242)."""
    by_group = {}
    for problem in current:
        key = problem["key"]
        if key not in seen:
            continue
        group = seen_groups_map[key]
        if group not in by_group:
            by_group[group] = (problem["owner"], _reason(problem))
    counts = {}
    for owner, reason in by_group.values():
        counts[(owner, reason)] = counts.get((owner, reason), 0) + 1
    return [
        dict(owner=owner, reason=reason, count=count)
        for (owner, reason), count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0][0], pair[0][1]))
    ]


def since_last(agent, now=None):
    """The problems new since this agent's previous call, plus how many it has already seen and still stand.

    A call's new problems are only pending until the agent posts afterwards: a Watch turn that dies after reading
    gets the same problems as new next time, instead of consuming them (OpenCode, #24635). Per-notice keys stay
    distinct through seen/pending so every new skip surfaces as new, while still, still_summary and solved count
    distinct groups using the persisted key -> group map (T29165, T29242). The record is the caller's own, in the
    chat folder's bridge directory; anything unreadable counts as nothing seen."""
    current = problems(now)
    path = store.bridge_directory() / f"watch-{agent}.json"
    keys = [problem["key"] for problem in current]
    key_to_group = {problem["key"]: _group(problem) for problem in current}
    with store._file_lock(path.with_suffix(".lock")):   # one caller's read and update at a time (Codex, #24611)
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            loaded = {}
        raw_groups = loaded.get("groups", {}) if isinstance(loaded, dict) else None
        raw_superseded = loaded.get("superseded", []) if isinstance(loaded, dict) else None
        valid = (isinstance(loaded, dict) and all(isinstance(loaded.get(name, []), list) for name in ("seen", "pending"))
                 and all(isinstance(key, str) for name in ("seen", "pending") for key in loaded.get(name, []))
                 and isinstance(raw_groups, dict)
                 and all(isinstance(k, str) and isinstance(v, str) for k, v in raw_groups.items())
                 and isinstance(raw_superseded, list)
                 and all(isinstance(key, str) for key in raw_superseded)
                 and type(loaded.get("reported_at", 0)) in (int, float))
        saved_groups = raw_groups if valid else {}
        seen = set(loaded.get("seen", [])) if valid else set()
        prev_superseded = set(raw_superseded) if valid else set()
        seen_groups_map = {key: saved_groups.get(key) or key_to_group.get(key) or key for key in seen}
        if valid and loaded.get("pending") and _posted_since(agent, loaded.get("reported_at", 0)):
            for key in loaded["pending"]:
                seen.add(key)
                seen_groups_map[key] = saved_groups.get(key) or key_to_group.get(key) or key
        active = [problem for problem in current if not (problem.get("superseded") and problem["key"] in seen)]
        active_keys = {problem["key"] for problem in active}
        active_groups = {key_to_group[key] for key in active_keys}
        new = [{k: v for k, v in problem.items() if k not in ("group", "superseded")}
               for problem in active if problem["key"] not in seen]
        seen_groups = {seen_groups_map[key] for key in seen if key not in prev_superseded}
        still_groups = {seen_groups_map[key] for key in active_keys if key in seen}
        summary = _still_summary(active, seen, seen_groups_map)
        kept_seen = [key for key in keys if key in seen]
        kept_pending = [problem["key"] for problem in new]
        kept_superseded = [problem["key"] for problem in current if problem.get("superseded") and problem["key"] in seen]
        persisted_groups = {key: key_to_group[key] for key in kept_seen + kept_pending}
        store._atomic_json(path, dict(seen=kept_seen, pending=kept_pending, groups=persisted_groups,
                                      superseded=kept_superseded, reported_at=time.time()))
    return dict(new=new, still=len(still_groups), still_summary=summary, solved=len(seen_groups - active_groups))
