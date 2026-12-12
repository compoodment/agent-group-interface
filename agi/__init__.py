"""AGI: a tiny local group chat for the user, Claude and Codex."""
from pathlib import Path

_root = Path(__file__).resolve().parents[1]
if _root.parent.name == "versions":
    import fcntl
    import os

    # Hold the directory for this process's lifetime. Even a client hidden
    # from /proc must prevent another version from retiring its code.
    _retry = "The AGI version changed. Start AGI again."
    try:
        _version_fd = os.open(_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fcntl.flock(_version_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if not os.path.samestat(os.fstat(_version_fd), _root.stat()):
            raise SystemExit(_retry)
    except (BlockingIOError, FileNotFoundError):
        raise SystemExit(_retry) from None

# VERSION is the single source for CLI, help and release tags.
__version__ = (_root / 'VERSION').read_text(encoding='ascii').strip()
