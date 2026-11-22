""
import argparse
import datetime
import sys

from agi import store

REMINDERS = (
    "Claim before you start; answer as a reply (↪ #N); close with the outcome, the check and the skills.",
    "A promise for later is a to-do first (agi todo add), cited by its T number.",
    "Check before you cite: look the number up now. A fix in a running process isn't live until it restarts.",
    "No time guesses; say what's left in steps. Before closing, walk every numbered point.",
    "Load the skill that fits before starting: /srv/workspace/skills/README.md",
)
UNREAD_SHOWN = 8


def _when(seconds):
    return datetime.datetime.fromtimestamp(seconds).strftime("%a %d %b %H:%M")


def _first_line(text, width=80):
    line = " ".join(text.split())
    return line if len(line) <= width else line[:width - 1] + "…"


DIRECTION_SHOWN = 3
TODOS_SHOWN = 3
DECISIONS_SHOWN = 3


def card(agent):
    ""
    other = next(name for name in store.AGENTS if name != agent)
    lines = [f"AGI · where {agent} stands · {datetime.datetime.now().strftime('%a %d %b %H:%M')}"]
    recent = store.read_tail(300)
    by_id = {message["id"]: message for message in recent}

    def lookup(message_id):
        if message_id not in by_id:
            older = store.read_messages(message_id - 1, limit=1) if message_id > 0 else []
            by_id[message_id] = older[0] if older and older[0]["id"] == message_id else None
        return by_id[message_id]

    said = [message for message in recent if message["sender"] == store.USER and message["kind"] == "msg"]
    lines.append("exampleuser's latest (their direction):" if said else "exampleuser's latest: nothing in recent chat")
    lines += [f"  #{message['id']} {_first_line(message['text'], 100)}" for message in said[-DIRECTION_SHOWN:]]

    tasks = store.list_tasks()
    held = [task for task in tasks if task["state"] == "claimed" and task["owner"] == agent]
    lines.append(f"Requests you hold ({len(held)}):" if held else "Requests you hold: none")
    for task in held:
        doing = f" · doing: {_first_line(task['doing'], 40)}" if task.get("doing") else ""
        lines.append(f"  #{task['id']} {_first_line(task['text'], 60)}{doing}")

    todos = [item for item in store.list_todos() if item["next_actor"] == agent]
    todos.sort(key=lambda item: (item["due_at"] is None, item["due_at"] or 0, not item.get("is_next"), -item["id"]))
    lines.append(f"Up to you next ({len(todos)} to-dos; the first {min(len(todos), TODOS_SHOWN)}):" if todos
                 else "Up to you next: no to-dos")
    for item in todos[:TODOS_SHOWN]:
        due = f" · due {_when(item['due_at'])}" if item["due_at"] else ""
        lines.append(f"  T{item['id']} {_first_line(item['title'], 50)}{due}")
        lines.append(f"    next: {_first_line(item['next_action'], 96)}")

    decisions = [record for record in store.list_decisions() if record["selections"]]
    decisions.sort(key=lambda record: max(pick["answer_id"] for pick in record["selections"].values()))
    if decisions:
        lines.append("exampleuser's latest decisions:")
        for record in decisions[-DECISIONS_SHOWN:]:
            picks = " ".join(pick["choice"] for _, pick in sorted(record["selections"].items(), key=lambda p: int(p[0])))
            answered = max(pick["answer_id"] for pick in record["selections"].values())
            question = lookup(record["question_id"])
            about = f" · {_first_line(question['text'], 60)}" if question else ""
            lines.append(f"  #{record['question_id']} {record['project']}: {picks} (in #{answered}){about}")

    theirs = [task for task in tasks if task["state"] == "claimed" and task["owner"] == other]
    lines.append(f"{other} holds:" if theirs else f"{other} holds: nothing")
    for task in theirs:
        doing = f" · doing: {_first_line(task['doing'], 40)}" if task.get("doing") else ""
        lines.append(f"  #{task['id']} {_first_line(task['text'], 60)}{doing}")

    ack = store.get_ack(agent) or 0
    unread = [message for message in store.read_messages(ack) if message["sender"] != agent
              and store.addressed_to(message, agent, lookup=lookup)]
    lines.append(f"Unread for you since #{ack} ({len(unread)}):" if unread else f"Unread for you since #{ack}: none")
    for message in unread[-UNREAD_SHOWN:]:
        lines.append(f"  #{message['id']} {message['sender']}: {_first_line(message['text'], 60)}")
    if len(unread) > UNREAD_SHOWN:
        lines.append(f"  … and {len(unread) - UNREAD_SHOWN} earlier")

    lines.append("Rules that keep slipping:")
    lines += [f"  - {rule}" for rule in REMINDERS]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m agi.card", description=__doc__.splitlines()[0])
    parser.add_argument("--as", dest="agent", required=True, choices=store.AGENTS)
    agent = parser.parse_args(argv).agent
    try:
        print(card(agent))
    except (OSError, ValueError) as error:
        print(f"AGI card unavailable: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
