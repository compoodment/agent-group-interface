"""Compare two channel delivery rules with the same conversation fixture.

    python3 tests/channel_hold_replay.py DATA_COPY FIRST LAST

The command copies the chat records and participant registry to scratch before writing receipts. Messages arrive
at the times they were posted; Claude is assumed to ack each wake's last_id as it arrives. Prints, per rule: wakes,
what made each wake, messages delivered (each exactly once), ack safety, delays, and wake receipts store.woke refused.
"""
import json
import os
import shutil
import statistics
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class OldHold:
    """The rule before T9713 (b03de1b): routine messages after 45 s quiet or 120 s from the first held."""
    QUIET, HOLD = 45.0, 120.0

    def __init__(self, channel):
        self.channel, self.held, self.first, self.last, self.called = channel, [], 0.0, 0.0, None

    def carried(self, message):
        channel = self.channel
        reminder = any(key in message for key in ("task_reminder_ids", "todo_ready", "todo_check", "todo_answer"))
        return channel.taken_back(message) or (message["sender"] != channel.AGENT
                                               and (message["kind"] == "msg" or message.get("todo_ready"))
                                               and (not reminder or channel.urgent(message)))

    def add(self, rows, now):
        fresh = [message for message in rows if self.carried(message)]
        if fresh:
            self.first = self.first if self.held else now
            self.last = now
            self.held += fresh
            if self.called is None and any(self.channel.urgent(message) for message in fresh):
                self.called = now
        return fresh

    def due(self, now):
        if not self.held:
            return None
        soon = min(self.first + self.HOLD, self.last + self.QUIET)
        if self.called is None:
            return soon
        return min(soon, self.last + self.channel.SETTLE, self.called + self.channel.SETTLE_MAX)

    def take(self):
        batch, self.held = self.channel.split(self.held)
        if not self.held:
            self.called = None
        return batch


def simulate(records, hold, waking):
    """Deliver `records` (posted in order) through `hold`. Returns the wakes: (time, batch, reason)."""
    wakes = []

    def flush(until):
        while (due := hold.due(until)) is not None and due <= until:
            batch = hold.take()
            reason = "wake" if any(waking(message) for message in batch) else "held only"
            wakes.append((due, batch, reason))

    for message in records:
        now = posted(message)
        flush(now)
        hold.add([message], now)
        flush(now)                          # a count cap is due the moment it's reached
    flush(float("inf"))                     # whatever is still held goes out at its cap
    return wakes


def posted(message):
    from datetime import datetime
    return datetime.fromisoformat(message["ts"]).timestamp()


def check(records, wakes, carried, waking):
    """Each carried record delivered exactly once, and none still undelivered when an ack moves past it."""
    delivered, at = [], {}
    unsafe = []
    for when, batch, _ in wakes:
        for message in batch:
            delivered.append(message["id"])
            at[message["id"]] = when
        ack = batch[-1]["id"]               # Claude acks the last id it was handed
        unsafe += [m["id"] for m in records if carried(m) and m["id"] <= ack and m["id"] not in at]
    wanted = [m["id"] for m in records if carried(m)]
    delays = {"wake": [], "held": []}
    for message in records:
        if message["id"] in at:
            delays["wake" if waking(message) else "held"].append(at[message["id"]] - posted(message))
    return dict(carried=len(wanted), delivered=len(delivered), once=sorted(delivered) == sorted(wanted),
                duplicates=len(delivered) - len(set(delivered)), missing=sorted(set(wanted) - set(delivered)),
                acked_before_delivery=sorted(set(unsafe)), delays=delays)


def receipts(store, agent, wakes):
    refused = []
    for _, batch, _ in wakes:
        try:
            store.woke(agent, batch[-1]["id"], first_id=batch[0]["id"])
        except ValueError:
            refused.append((batch[-1]["id"], batch[-1]["sender"], batch[-1]["kind"]))
    return refused


def summary(name, wakes, result, refused):
    reasons = {reason: sum(1 for *_, r in wakes if r == reason) for reason in ("wake", "held only")}
    spread = lambda values: (f"median {statistics.median(values):.1f} s, max {max(values):.1f} s" if values
                             else "none")
    return {
        "rule": name, "wakes": len(wakes), "wakes_with_a_waking_message": reasons["wake"],
        "wakes_of_held_messages_only": reasons["held only"],
        "carried": result["carried"], "delivered": result["delivered"], "exactly_once": result["once"],
        "duplicates": result["duplicates"], "missing": result["missing"],
        "acked_before_delivery": result["acked_before_delivery"],
        "delay_waking": spread(result["delays"]["wake"]), "delay_held": spread(result["delays"]["held"]),
        "receipts_refused": len(refused), "receipts_refused_last": refused,
    }


def replay(first, last):
    """Both rules over FIRST..LAST of the store AGI_DATA names (set before calling)."""
    from agi import claude_channel as channel, store
    records = [m for m in store.read_messages(first - 1) if m["id"] <= last]
    out = []
    for name, hold, carried, waking in (
            ("old (QUIET 45 s / HOLD 120 s)", OldHold(channel), None, channel.urgent),
            (f"new (hold to next wake, cap {channel.HOLD_MAX_COUNT} msgs / {channel.HOLD_MAX_S / 60:.0f} min)",
             channel.Hold(), channel.carried, channel.wakes)):
        carried = carried or hold.carried
        wakes = simulate(records, hold, waking)
        out.append(summary(name, wakes, check(records, wakes, carried, waking), receipts(store, channel.AGENT, wakes)))
    return records, out


def main(argv):
    if len(argv) != 4:
        sys.exit(__doc__)
    data, first, last = Path(argv[1]).resolve(), int(argv[2]), int(argv[3])
    with tempfile.TemporaryDirectory(prefix="agi-replay-", dir=os.environ.get("AGI_SCRATCH")) as directory:
        snapshot = Path(directory)
        chat = snapshot / "chat"
        chat.mkdir()
        for path in (data / "chat").glob("*.jsonl"):
            shutil.copyfile(path, chat / path.name)
        profiles = data / "participants.json"
        if profiles.is_file():
            shutil.copyfile(profiles, snapshot / profiles.name)
        os.environ["AGI_DATA"] = str(snapshot)
        sys.path.insert(0, str(ROOT))
        records, results = replay(first, last)
    if not records:
        sys.exit("The requested range contains no messages")
    print(json.dumps({"records": len(records), "first": records[0]["id"], "last": records[-1]["id"],
                      "rules": results}, indent=1))


if __name__ == "__main__":
    main(sys.argv)
