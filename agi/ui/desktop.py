""

import hashlib
import os
import shutil
import socket
import subprocess
import threading

from agi import store
from agi.ui import sound


class Desktop:
    def __init__(self):
        chat = hashlib.sha256(str(store.DATA_DIR.absolute()).encode()).hexdigest()[:12]
        self.prefix = f"agi-{os.getuid()}-{chat}-"
        self.notifier = None
        self.focus = None

    def focused(self, focused):
        ""
        if focused and self.focus is None:
            self.focus = _claim(f"{self.prefix}focused-{os.getpid()}")
        elif not focused and self.focus is not None:
            self.focus.close()
            self.focus = None

    def notify(self, title, body, message=None):
        ""
        command = os.environ.get("AGI_NOTIFY_CMD", "notify-send")
        if os.environ.get("AGI_NOTIFY") == "0" or not shutil.which(command):
            return False
        if self.focus is not None or self._someone_focused():
            return False
        if self.notifier is None:
            self.notifier = _claim(f"{self.prefix}notifier")
            if self.notifier is None:
                return False
        threading.Thread(target=subprocess.run, args=([command, "-a", "AGI", "--", title, body],), daemon=True,
                         kwargs={"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}).start()
        if sound.mode() != "off":
            sound.play()
            if message is not None:
                sound.log("sound and popup", message, "for you while away")
        return True

    def _someone_focused(self):
        marker = f"@{self.prefix}focused-"
        try:
            with open("/proc/net/unix") as table:
                return any(line.rstrip("\n").rsplit(" ", 1)[-1].startswith(marker) for line in table)
        except OSError:
            return False


def _claim(name):
    ""
    held = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        held.bind("\0" + name)
    except OSError:
        held.close()
        return None
    return held
