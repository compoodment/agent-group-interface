""

import ctypes
import ctypes.util
import os
import socket

SHIFT_MASK = 1
_x = None


def shift_held():
    stand_in = os.environ.get("AGENTCHAT_SHIFT_FILE")
    if stand_in:
        return os.path.exists(stand_in)
    global _x
    if _x is None:
        _x = _open()
    if _x and not _alive(_x[1], _x[0]):
        _x = _open()
    if not _x:
        return False
    library, display, root = _x
    root_found, child = ctypes.c_ulong(), ctypes.c_ulong()
    root_x, root_y, x, y = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
    mask = ctypes.c_uint()
    if not library.XQueryPointer(display, root, ctypes.byref(root_found), ctypes.byref(child), ctypes.byref(root_x),
                                 ctypes.byref(root_y), ctypes.byref(x), ctypes.byref(y), ctypes.byref(mask)):
        return False
    return bool(mask.value & SHIFT_MASK)


def _alive(display, library):
    ""
    try:
        with socket.socket(fileno=os.dup(library.XConnectionNumber(display))) as peer:
            return peer.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) != b""
    except BlockingIOError:
        return True
    except OSError:
        return False


def _open():
    if os.environ.get("AGENTCHAT_SHIFT_ENTER") == "0" or not os.environ.get("DISPLAY"):
        return False
    name = ctypes.util.find_library("X11")
    if not name:
        return False
    try:
        library = ctypes.cdll.LoadLibrary(name)
    except OSError:
        return False
    library.XOpenDisplay.restype = ctypes.c_void_p
    library.XOpenDisplay.argtypes = [ctypes.c_char_p]
    library.XDefaultRootWindow.restype = ctypes.c_ulong
    library.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    library.XQueryPointer.argtypes = [ctypes.c_void_p, ctypes.c_ulong] + [ctypes.c_void_p] * 7
    library.XConnectionNumber.argtypes = [ctypes.c_void_p]
    display = library.XOpenDisplay(None)
    if not display:
        return False
    return library, display, library.XDefaultRootWindow(display)
