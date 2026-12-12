"""Drive task reminders and timed to-do checks from the programs already listening."""

from contextlib import suppress
import time

from agi import review_rota, store


def wait_limit(default):
    """Deliver due reminders and cap the caller's existing wait at the next deadline."""
    store.dispatch_todo_answers()
    store.dispatch_gate_reminders()
    store.dispatch_todo_waiters()
    limit = timed_wait_limit(default)
    store.dispatch_idle_nudges()
    with suppress(OSError, ValueError):     # a failed rota write must never stop the caller's wait loop
        review_rota.dispatch()
    return min(limit, review_rota.next_check(default))


def timed_wait_limit(default):
    """Check local timed work without polling gate or release prerequisites."""
    now = time.time()
    deadline = store.next_reminder_deadline(now)
    if deadline is not None and deadline <= now:
        store.dispatch_due_reminders(now)
        now = time.time()
        deadline = store.next_reminder_deadline(now)
    return default if deadline is None else min(default, max(0.05, deadline - now))
