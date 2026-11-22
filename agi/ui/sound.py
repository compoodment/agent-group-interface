""

import json
import os
import shutil
import subprocess

from agi import store, ui_state

VERSION = 1
SOUND = "/usr/share/sounds/freedesktop/stereo/message-new-instant.oga"


def _path():
    return ui_state._directory() / "sound.json"


MODES = ("away", "always", "off")


def mode():
    ""
    try:
        value = json.loads(_path().read_text())
        if isinstance(value, dict) and value.get("version") == VERSION and value.get("mode") in MODES:
            return value["mode"]
    except (OSError, ValueError):
        pass
    return "away"


def set_mode(value):
    if value not in MODES:
        raise ValueError(f"sound mode must be one of {', '.join(MODES)}")
    store._atomic_json(_path(), {"version": VERSION, "mode": value})


def play():
    ""
    command = os.environ.get("AGI_SOUND_CMD", "paplay")
    sound = os.environ.get("AGI_SOUND_FILE", SOUND)
    if not shutil.which(command) or not os.path.exists(sound):
        return False
    subprocess.Popen([command, sound], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return True
