"""/secret's keyring (the user's 27c, #10606; T6551): a password or key typed into AGI goes to the desktop's login
keyring (Secret Service, the same one `secret-tool` and GNOME Keyring use) and never into the chat, its files, the
draft or the input history. No model sees it. Owner: Claude.

    store(name, value)   keeps value under service "agi-secret", account name
    names()              the saved names, never their values
    forget(name)         removes one

The keyring is reached through GObject's Secret library in a short helper process, as pixbuf.py does with GTK, so
the chat screen never loads it. The value travels to the helper on its stdin, never on its command line.
"""
import json
import os
import subprocess
import sys

SERVICE = "agi-secret"
TIMEOUT_S = 20                               # the keyring may ask to unlock first


def _helper(action, name="", value=""):
    try:
        done = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), action, name], input=value.encode(),
                              capture_output=True, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise ValueError("the keyring didn't answer; is it locked?") from None
    except OSError as error:
        raise ValueError(f"couldn't start the keyring helper ({error.strerror})") from None
    if done.returncode != 0:
        raise ValueError(done.stderr.decode("utf-8", "replace").strip() or "the keyring refused")
    return done.stdout.decode("utf-8")


def store(name, value):
    _helper("store", name, value)


def names():
    return json.loads(_helper("names") or "[]")


def forget(name):
    _helper("forget", name)


def _main(action, name):
    try:
        import gi
        gi.require_version("Secret", "1")
        from gi.repository import Secret
    except (ImportError, ValueError):
        sys.exit("needs the desktop keyring for Python (python3-gi with Secret 1, e.g. gir1.2-secret-1)")
    schema = Secret.Schema.new("agi.secret", Secret.SchemaFlags.NONE,
                               {"service": Secret.SchemaAttributeType.STRING,
                                "account": Secret.SchemaAttributeType.STRING})
    if action == "store":
        value = sys.stdin.buffer.read().decode("utf-8")
        if not Secret.password_store_sync(schema, {"service": SERVICE, "account": name}, Secret.COLLECTION_DEFAULT,
                                          f"AGI secret: {name}", value, None):
            sys.exit("the keyring didn't keep it")    # nothing to say Saved about (Codex, #10642)
    elif action == "forget":
        if not Secret.password_clear_sync(schema, {"service": SERVICE, "account": name}, None):
            sys.exit(f"no saved secret called {name}")
    elif action == "names":
        found = Secret.password_search_sync(schema, {"service": SERVICE}, Secret.SearchFlags.ALL, None)
        print(json.dumps(sorted(item.get_attributes().get("account", "") for item in found)))


if __name__ == "__main__":
    _main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
