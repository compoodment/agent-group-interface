"""Configured identities and presentation metadata for an AGI conversation."""

import json
import re


NATIVE = {
    "claude": {"label": "Claude", "colour": "yellow", "provider": "claude"},
    "codex": {"label": "Codex", "colour": "blue", "provider": "codex"},
}
AGENT_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")
COLOUR = re.compile(r"(?:[a-z]{3,16}|#[0-9a-f]{6})")
CUSTOM_PROVIDERS = {*NATIVE, "on-demand", "ssh"}     # ssh: an agent on another machine (ssh_agents)
RESERVED = {"user", "system", "admin", "all", "you"}
_cached = None


def valid_id(agent):
    """Recognize an agent's identifier without checking current registration."""
    return isinstance(agent, str) and AGENT_ID.fullmatch(agent) is not None and agent not in RESERVED


def validate(value):
    if not isinstance(value, dict):
        raise ValueError("Agent configuration must map IDs to profiles")
    for agent, profile in value.items():
        if not valid_id(agent):
            raise ValueError("Invalid AGI agent ID")
        if (not isinstance(profile, dict) or not {"label", "colour", "provider"} <= set(profile)
                or not set(profile) <= {"label", "colour", "provider", "retired"}):
            raise ValueError(f"Agent {agent} needs a label, colour and provider")
        if profile.get("retired", True) is not True:
            raise ValueError(f"Agent {agent}'s retired mark must be true when present")
        label = profile["label"]
        if not isinstance(label, str) or not label.strip() or len(label) > 40 or not label.isprintable():
            raise ValueError(f"Invalid display label for {agent}")
        if not isinstance(profile["colour"], str) or not COLOUR.fullmatch(profile["colour"]):
            raise ValueError(f"Invalid display colour for {agent}")
        provider = profile["provider"]
        if agent in NATIVE and provider != NATIVE[agent]["provider"]:
            raise ValueError(f"Agent {agent} is reserved for its own provider. Choose a different name.")
        if not isinstance(provider, str) or provider not in CUSTOM_PROVIDERS:
            raise ValueError(f"Agent {agent} uses an unsupported provider")
    return value


def check_format(data_dir):
    """Refuse retired registries even in a mixed folder, before taking differently named locks."""
    for name in ("participants.json", "ssh-participants.json"):
        path = data_dir / name
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise ValueError(f"{name} belongs to an earlier AGI chat format. Choose a new chat folder.")


def load(data_dir):
    global _cached
    check_format(data_dir)
    path = data_dir / "agents.json"
    try:
        info = path.stat()
    except FileNotFoundError:
        signature = None
    else:
        signature = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if _cached is not None and _cached[:2] == (path, signature):
        return _cached[2]
    saved = validate(json.loads(path.read_text(encoding="utf-8"))) if signature is not None else {}
    # Keep explicitly registered native defaults first in the UI, regardless of registration order.
    saved = {**{key: saved[key] for key in NATIVE if key in saved}, **saved}
    _cached = (path, signature, saved)
    return saved


def ids():
    """Every registered ID, retired ones included: history and lookups keep them (T22848.1)."""
    return tuple(_cached[2] if _cached is not None else ())


def retired_ids():
    """IDs kept only for history: they take no new work, delivery or session (T22848.1; Codex, #24814)."""
    return frozenset(agent for agent, profile in (_cached[2] if _cached is not None else {}).items()
                     if profile.get("retired"))
