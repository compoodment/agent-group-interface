""

import json
import os
import shutil
import subprocess
import time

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


def set_mode_if(expected, value):
    ""
    if value not in MODES:
        raise ValueError(f"sound mode must be one of {', '.join(MODES)}")
    with store._locked(exclusive=True):
        now = mode()
        if now != expected:
            raise ValueError(f"changed elsewhere to {now}")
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


LOG_LIMIT = 64 * 1024


def log(what, message, why):
    ""
    try:
        path = ui_state._directory() / "sounds.log"
        line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} {what} #{message['id']} from {message['sender']}"
                f" ({message['kind']}): {why}\n")
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(line)
        if path.stat().st_size > LOG_LIMIT:
            kept = path.read_text(encoding="utf-8")[-LOG_LIMIT // 2:]
            path.write_text(kept[kept.find("\n") + 1:], encoding="utf-8")
    except (OSError, KeyError):
        pass
