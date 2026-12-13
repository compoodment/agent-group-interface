"""Kept only for admin's old relay entry point until admin has switched to an SSH agent (T26616); AGI itself no
longer imports it. Delete it once the switch is confirmed. Was: what the chat screen shows about admin, read-only:
whether a message reaches admin's inbox, and how far admin has read. Kept apart from admin's restricted entry point (admin_mentions, bin/admin-mentions), which imports these, so the
screen runs in a tree without that entry point (T4669, for the public release); with no admin data it shows nothing."""

import json

from agi import addressing, store


def _agent_message(message):
    return message["kind"] == "msg" and message["sender"] in (store.USER, *store.AGENTS)


def _explicit_mention(message):
    return bool(addressing.mentioned(message["text"], ("admin",)))


def addressed_to_admin(message, *, lookup=None):
    """Apply the admin inbox scope using an optional local reply lookup."""
    if not _agent_message(message):
        return False
    if _explicit_mention(message):
        return True
    # A typed reply target was registered at send time. Older reply prefixes
    # did not give admin inbox access under the policy at the time.
    if "reply_to" not in message:
        return False
    target = store.routing(lookup=lookup).reply_target(message)
    return target is not None and target["sender"] == "admin"


def _cursor_path():
    return store.DATA_DIR / "admin-mentions" / "cursor.json"


def _cursor(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return store._integer(value["acked"], "admin acknowledgment")
    except FileNotFoundError:
        return 0
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        raise ValueError("Invalid admin acknowledgment") from error


def get_ack():
    """The admin cursor, read-only (the screen's read marks); None until the admin has acknowledged once."""
    with store._locked():
        path = _cursor_path()
        return _cursor(path) if path.exists() else None
