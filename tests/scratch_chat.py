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


def native_room(directory):
    """The two explicitly configured clients used by the original chat fixtures."""
    from agi import participant_registry
    root = Path(directory)
    root.mkdir(exist_ok=True, parents=True)
    (root / "participants.json").write_text(json.dumps(participant_registry.NATIVE))


def setUpModule():
    from agi import store
    folder = Path(tempfile.mkdtemp(prefix="agi-unit-chat-", dir=os.environ.get("AGI_SCRATCH")
                                   or tempfile.gettempdir()))
    native_room(folder)
    _SAVED.update(env=os.environ.get("AGI_DATA"), data=store.DATA_DIR, chat=store.CHAT_DIR,
                  cursors=store.CURSOR_DIR, folder=folder)
    os.environ["AGI_DATA"] = str(folder)
    store.DATA_DIR, store.CHAT_DIR, store.CURSOR_DIR = folder, folder / "chat", folder / "cursors"
    store._refresh_participants()


def tearDownModule():
    from agi import store
    if _SAVED.get("env") is None:
        os.environ.pop("AGI_DATA", None)
    else:
        os.environ["AGI_DATA"] = _SAVED["env"]
    store.DATA_DIR, store.CHAT_DIR, store.CURSOR_DIR = _SAVED["data"], _SAVED["chat"], _SAVED["cursors"]
    shutil.rmtree(_SAVED["folder"], ignore_errors=True)
