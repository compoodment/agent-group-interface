"""Read installed skills and keep the latest local receipt per agent and skill."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from agi import store


NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")


def _shared_root():
    value = os.environ.get("AGI_SKILLS_DIR")
    return Path(value).expanduser() if value else None


def _source(agent, name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError("Give an installed skill name, without a path")
    home = Path.home()
    provider = home / f".{agent}" / "skills"
    roots = (provider, provider / ".system")
    if shared := _shared_root():
        roots += (shared,)
    for root in roots:
        file = root / name / "SKILL.md"
        if file.is_file():
            return file.resolve(strict=True)
    raise ValueError(f"No installed skill named {name}")


def _directory(agent):
    if agent not in store.agent_profiles():
        raise ValueError(f"Unknown skill reader: {agent}")
    return store.DATA_DIR / "skills" / agent


def read(agent, name):
    """Publish a receipt for the same bytes returned to the operator."""
    directory = _directory(agent)
    source = _source(agent, name)
    store._prepare()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    store._sync_directory(store.DATA_DIR)
    store._sync_directory(directory.parent)
    with store._file_lock(directory / ".lock"):
        data = source.read_bytes()
        data.decode("utf-8")
        receipt = {"name": name, "path": str(source), "sha256": hashlib.sha256(data).hexdigest(),
                   "read_at": datetime.now(timezone.utc).isoformat()}
        store._atomic_json(directory / f"{name}.json", receipt)
    return data, receipt


def recent(agent):
    """Read current receipts without creating state or changing the inbox."""
    return sorted((json.loads(file.read_text(encoding="utf-8")) for file in _directory(agent).glob("*.json")),
                  key=lambda receipt: (receipt["read_at"], receipt["name"]), reverse=True)


def _digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def stale(agent, *, named=None):
    """Compare recorded skill bytes with those installed now."""
    changed = []
    for receipt in recent(agent):
        name = receipt["name"]
        if named is not None and name not in named:
            continue
        try:
            current = _digest(_source(agent, name))
        except (OSError, ValueError):
            current = None
        if current != receipt["sha256"]:
            changed.append({"name": name, "read_sha256": receipt["sha256"], "current_sha256": current})
    return changed


def status(agent, *, expected_rules=None):
    """Compare the workspace rules with a session's earlier hash, and list stale skill reads."""
    if expected_rules is not None and not re.fullmatch(r"[a-f0-9]{64}", expected_rules):
        raise ValueError("Expected rules hash must contain 64 lowercase hexadecimal characters")
    shared = _shared_root()
    files = {}
    rule_paths = (shared.parent / "AGENTS.md", shared / "README.md") if shared else ()
    for path in rule_paths:
        try:
            files[str(path)] = _digest(path)
        except FileNotFoundError:
            files[str(path)] = None
    hashes = list(files.values())
    rules = (hashlib.sha256("".join(hashes).encode("ascii")).hexdigest()
             if hashes and all(hashes) else None)
    return {"rules_sha256": rules, "rule_files": files,
            "rules_changed": rules != expected_rules if expected_rules is not None and rules is not None else None,
            "stale_skills": stale(agent)}
