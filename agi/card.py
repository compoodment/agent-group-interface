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


def card(agent):
    lines = [f"AGI · where {agent} stands · {datetime.datetime.now().strftime('%a %d %b %H:%M')}"]
    held = [task for task in store.list_tasks() if task["state"] == "claimed" and task["owner"] == agent]
    lines.append(f"Requests you hold ({len(held)}):" if held else "Requests you hold: none")
    lines += [f"  #{task['id']} {_first_line(task['text'], 70)}" for task in held]

    todos = [item for item in store.list_todos()
             if item["owner"] == agent or item["next_actor"] == agent]
    yours_now = [item for item in todos if item["next_actor"] == agent]
    later = len(todos) - len(yours_now)
    lines.append(f"To-dos waiting on you ({len(yours_now)}, {later} more you own that wait on others):")
    for item in sorted(yours_now, key=lambda item: (item["due_at"] is None, item["due_at"] or 0, item["id"])):
        due = f" · due {_when(item['due_at'])}" if item["due_at"] else ""
        lines.append(f"  T{item['id']} {_first_line(item['title'], 60)}{due}")

    ack = store.get_ack(agent) or 0
    messages = store.read_messages(ack)
    by_id = {message["id"]: message for message in messages}

    def lookup(message_id):
        if message_id not in by_id:
            older = store.read_messages(message_id - 1, limit=1) if message_id > 0 else []
            by_id[message_id] = older[0] if older and older[0]["id"] == message_id else None
        return by_id[message_id]

    unread = [message for message in messages if message["sender"] != agent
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
