"""One scratch chat folder for a test module, so no test can touch the user's live chat (29 Nov: a Settings test
whose mocks named the old functions saved mouse off and sound always). The store's three paths move together and
come back together; AGI_DATA points there too, so a reloaded store finds the same folder (Codex, #11055, #11057).

In a test module: `from scratch_chat import setUpModule, tearDownModule`."""
import json
import os
import shutil
import tempfile
from pathlib import Path

_SAVED = {}
KEEP_ENV = frozenset({"AGI_SCRATCH"})


def clean_env(source=None, **overrides):
    """Copy `source` (default `os.environ`) without host-inherited `AGI_*` settings except `AGI_SCRATCH`,
    then apply explicit `overrides` last (`None` removes a key)."""
    env = {key: value for key, value in (os.environ if source is None else source).items()
           if not key.startswith("AGI_") or key in KEEP_ENV}
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def native_room(directory):
    """The two explicitly configured clients used by the original chat fixtures."""
    from agi import agent_registry
    root = Path(directory)
    root.mkdir(exist_ok=True, parents=True)
    (root / "agents.json").write_text(json.dumps(agent_registry.NATIVE))


def _restore_state(saved):
    from agi import store
    for key in list(os.environ):
        if key.startswith("AGI_") and key not in KEEP_ENV:
            os.environ.pop(key, None)
    os.environ.update(saved["env"])
    store.DATA_DIR, store.CHAT_DIR, store.CURSOR_DIR = saved["data"], saved["chat"], saved["cursors"]
    store.DATA_MOUNT = saved["data_mount"]
    store.DATA_MOUNT_UUID = saved["data_mount_uuid"]
    store.USER_ALIASES = saved["user_aliases"]
    shutil.rmtree(saved["folder"], ignore_errors=True)


def setUpModule():
    from agi import store
    folder = Path(tempfile.mkdtemp(prefix="agi-unit-chat-", dir=os.environ.get("AGI_SCRATCH")
                                   or tempfile.gettempdir()))
    saved = dict(
        env={key: os.environ[key] for key in list(os.environ) if key.startswith("AGI_") and key not in KEEP_ENV},
        data=store.DATA_DIR, chat=store.CHAT_DIR, cursors=store.CURSOR_DIR,
        data_mount=store.DATA_MOUNT, data_mount_uuid=store.DATA_MOUNT_UUID,
        user_aliases=store.USER_ALIASES, folder=folder,
    )
    try:
        native_room(folder)
        for key in saved["env"]:
            os.environ.pop(key, None)
        os.environ["AGI_DATA"] = str(folder)
        store.DATA_DIR, store.CHAT_DIR, store.CURSOR_DIR = folder, folder / "chat", folder / "cursors"
        store.DATA_MOUNT, store.DATA_MOUNT_UUID = None, None
        store.USER_ALIASES = (store.USER, "you", "all")
        store._refresh_agents()
    except BaseException:
        _restore_state(saved)
        raise
    _SAVED.clear()
    _SAVED.update(saved)


def tearDownModule():
    if not _SAVED:
        return
    saved = dict(_SAVED)
    _SAVED.clear()
    _restore_state(saved)


class schedule_file:
    """The chat's scheduled jobs as the JSON text `value` names, put back as they were afterwards. Text that parses
    is saved as an enabled job list; "" means no file; anything else is saved as written (a damaged file)."""

    def __init__(self, value, enabled=True):
        self.value, self.enabled = value, enabled

    def __enter__(self):
        from agi import schedules
        self.path = schedules.config_path()
        self.saved = self.path.read_bytes() if self.path.exists() else None
        if not self.value:
            self.path.unlink(missing_ok=True)
            return self
        try:
            jobs = json.loads(self.value)
        except ValueError:
            self.path.write_text(self.value)
        else:
            self.path.write_text(json.dumps({"enabled": self.enabled, "jobs": jobs}))
        return self

    def __exit__(self, *exc):
        if self.saved is None:
            self.path.unlink(missing_ok=True)
        else:
            self.path.write_bytes(self.saved)
        return False
