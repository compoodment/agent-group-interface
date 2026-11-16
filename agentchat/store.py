""

import os
from pathlib import Path

DATA_DIR = Path(
    os.environ.get("AGENTCHAT_DATA", "/srv/workspace/Projects/AgentChat/data")
)
CHAT_DIR = DATA_DIR / "chat"
CURSOR_DIR = DATA_DIR / "cursors"

USER = "user"
AGENTS = ("claude", "codex")
SENDERS = (USER, "system") + AGENTS
KINDS = ("msg", "claim", "release", "system")
GUARD_LIMIT = 2


class GuardBlocked(Exception):
    ""


class ClaimConflict(Exception):
    ""


def append_message(sender, text, kind="msg"):
    ""
    raise NotImplementedError


def read_messages(after_id=None, limit=None):
    ""
    raise NotImplementedError


def wait_for_change(after_id, timeout=25):
    ""
    raise NotImplementedError


def guard_status():
    ""
    raise NotImplementedError


def active_claims():
    ""
    raise NotImplementedError


def get_ack(agent):
    ""
    raise NotImplementedError


def set_ack(agent, msg_id):
    ""
    raise NotImplementedError
