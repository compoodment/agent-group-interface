""
import os
import shutil
import tempfile
from pathlib import Path

_SAVED = {}


def setUpModule():
    from agi import store
    folder = Path(tempfile.mkdtemp(prefix="agi-unit-chat-", dir=os.environ.get("AGI_SCRATCH")
                                   or "/var/tmp"))
    _SAVED.update(env=os.environ.get("AGI_DATA"), data=store.DATA_DIR, chat=store.CHAT_DIR,
                  cursors=store.CURSOR_DIR, folder=folder)
    os.environ["AGI_DATA"] = str(folder)
    store.DATA_DIR, store.CHAT_DIR, store.CURSOR_DIR = folder, folder / "chat", folder / "cursors"


def tearDownModule():
    from agi import store
    if _SAVED.get("env") is None:
        os.environ.pop("AGI_DATA", None)
    else:
        os.environ["AGI_DATA"] = _SAVED["env"]
    store.DATA_DIR, store.CHAT_DIR, store.CURSOR_DIR = _SAVED["data"], _SAVED["chat"], _SAVED["cursors"]
    shutil.rmtree(_SAVED["folder"], ignore_errors=True)
