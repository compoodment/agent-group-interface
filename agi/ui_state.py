"""Durable human read position and per-window drafts. Owner: Codex."""
from contextlib import contextmanager
import json
import math
import os
import re
import threading
import time
import uuid

from agi import store

VERSION = 1
DRAFT_VERSION = 2          # draft and unsent files; older ones are refused, never upgraded
UNSENT_SUFFIX = '.unsent.json'
SESSION_ID = re.compile(r'[0-9a-f]{32}')


def _path(name):
    """A file in ui/ for reading: never creates the folder. On a fresh data folder _directory() syncs the data folder,
    which ran on the main thread before the first frame (T23236.1, Codex #23914); only writes call it."""
    return store.DATA_DIR / 'ui' / name


@contextmanager
def launch_lock():
    """Held while a window an agent opens checks for others and registers itself (Codex, #25190)."""
    with store._file_lock(_directory() / "launch.lock"):
        yield


def _directory():
    store._prepare()
    root = store.DATA_DIR / 'ui'
    created = not root.exists()
    root.mkdir(exist_ok=True, mode=0o700)
    if created:
        store._sync_directory(store.DATA_DIR)
    return root


SETTING_ENV = {"notifications": "AGI_NOTIFY", "mouse": "AGI_MOUSE"}
SETTING_NAMES = (*SETTING_ENV, "keep_agents_working", "idle_reminder")
# settings with named values, the first the default (T22721): the palette for your terminal's background, and whether
# the side panel shows when the window is wide enough for it
CHOICES = {"theme": ("auto", "dark", "light"), "side_panel": ("auto", "off")}
COLOUR = re.compile(r"(?:[a-z]{3,16}|#[0-9a-f]{6})")     # the user's own colour: a name or #rrggbb, as an agent's


def _saved_settings():
    try:
        data = json.loads(_path("settings.json").read_text())
    except FileNotFoundError:
        return {}
    if (not isinstance(data, dict) or data.get("version") != VERSION
            or set(data) - {"version", "user_colour", *SETTING_NAMES, *CHOICES}
            or any(type(data[name]) is not bool for name in SETTING_NAMES if name in data)
            or any(data[name] not in values for name, values in CHOICES.items() if name in data)
            or ("user_colour" in data and not (isinstance(data["user_colour"], str)
                                               and COLOUR.fullmatch(data["user_colour"])))):
        raise ValueError("Invalid AGI user settings.")
    return {name: data[name] for name in (*SETTING_NAMES, *CHOICES, "user_colour") if name in data}


def user_colour():
    """The colour you chose for yourself (a name or #rrggbb), or None for the default."""
    return _saved_settings().get("user_colour")


def set_user_colour(colour):
    """Save your own colour; None goes back to the default. Its own write, apart from the on/off switches."""
    if colour is not None and not (isinstance(colour, str) and COLOUR.fullmatch(colour)):
        raise ValueError("Choose a colour name or #rrggbb.")
    directory = _directory()
    with store._locked(exclusive=True):
        saved = _saved_settings()
        if colour is None:
            saved.pop("user_colour", None)
        else:
            saved["user_colour"] = colour
        store._atomic_json(directory / "settings.json", dict(saved, version=VERSION))
    return colour


def user_settings():
    """Read the saved values and any explicit per-process overrides."""
    saved = _saved_settings()
    settings = {name: saved.get(name, True) for name in SETTING_NAMES}
    settings.update({name: saved.get(name, values[0]) for name, values in CHOICES.items()})
    settings.update({name: os.environ[env] != "0" for name, env in SETTING_ENV.items() if env in os.environ})
    return settings


class SettingsChanged(ValueError):
    """Some settings were changed elsewhere since they were read: nothing was written. `now` holds their values."""

    def __init__(self, now):
        super().__init__("changed elsewhere: " + ", ".join(sorted(now)))
        self.now = now


def set_user_settings(changes, expected):
    """Several switches in one write, only if each is still what it was when it was read (`expected`); otherwise
    SettingsChanged and nothing is written (T6712, Codex #10983: a save overwrote a change made elsewhere)."""
    if not changes or any(not (name in SETTING_NAMES and type(value) is bool
                                   or name in CHOICES and value in CHOICES[name]) for name, value in changes.items()):
        raise ValueError("Choose settings and a value each can take.")
    directory = _directory()
    with store._locked(exclusive=True):
        saved = _saved_settings()
        now = {name: saved.get(name, CHOICES[name][0] if name in CHOICES else True) for name in changes}
        moved = {name: now[name] for name in changes if now[name] != expected.get(name)}
        if moved:
            raise SettingsChanged(moved)
        saved.update(changes)
        store._atomic_json(directory / "settings.json", dict(saved, version=VERSION))
    return user_settings()


def set_user_setting(name, enabled):
    if name not in SETTING_NAMES or type(enabled) is not bool:
        raise ValueError("Choose a setting and whether to turn it on.")
    directory = _directory()
    # Call outside the store lock. Continuation and reminder readers use that
    # same lock so a switch change cannot overtake a reminder already dispatching.
    with store._locked(exclusive=True):
        saved = _saved_settings()
        saved[name] = enabled
        store._atomic_json(directory / "settings.json", dict(saved, version=VERSION))
    return user_settings()


def get_read_marker():
    path = _path('read.json')
    try:
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != VERSION:
            raise ValueError('unsupported marker version')
        return store._integer(value['read_through'], 'human read marker')
    except FileNotFoundError:
        return 0
    except (ValueError, TypeError, KeyError) as error:
        raise ValueError(f'Invalid human read marker: {path}') from error


def mark_read(message_id):
    store._integer(message_id, 'human read marker')
    with store._file_lock(_directory() / 'read.lock'):
        current = get_read_marker()
        if message_id <= current:
            return current
        tail = store.read_tail(1)
        if not tail or message_id > tail[-1]['id']:
            raise ValueError('Human read marker cannot exceed the latest message')
        store._atomic_json(_directory() / 'read.json', {'version': VERSION, 'read_through': message_id})
        return message_id


def _read_position(path):
    try:
        with path.open('rb') as stream:
            data = stream.read(257)
        if len(data) > 256:
            return None
        record = json.loads(data)
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(record, dict) or set(record) != {'version', 'revision', 'message_id'}:
        return None
    version, revision, anchor = record['version'], record['revision'], record['message_id']
    if (type(version) is not int or version != VERSION
            or not isinstance(revision, str) or not SESSION_ID.fullmatch(revision)
            or (anchor is not None and (type(anchor) is not int or anchor < 1))):
        return None
    return record


class ReadingPosition:
    """Save the view from this window only if its opening revision is still current."""

    def __init__(self):
        self.path = _path('position.json')
        self._record = _read_position(self.path)

    @property
    def anchor(self):
        return self._record['message_id'] if self._record else None

    def save(self, message_id):
        if message_id is not None and (type(message_id) is not int or message_id < 1):
            raise ValueError('Reading position requires a positive message id')
        if message_id == self.anchor:
            return
        _directory()                        # the first save makes ui/, before its lock file goes in it
        with store._file_lock(self.path.with_suffix('.lock')):
            if _read_position(self.path) != self._record:
                return
            record = {'version': VERSION, 'revision': uuid.uuid4().hex, 'message_id': message_id}
            store._atomic_json(self.path, record)
            self._record = record


CHIP_FIRST = 0xF0000


def is_chip(character):
    """Return whether this is a saved paste-chip marker, a single private-use character."""
    return len(character) == 1 and CHIP_FIRST <= ord(character) <= 0xFFFFD


def _payload(draft, cursor, chips, chip_count, *, attachments=None):
    if not isinstance(draft, str):
        raise ValueError('Draft must be text')
    store._integer(cursor, 'draft cursor')
    store._integer(chip_count, 'paste chip count')
    if cursor > len(draft):
        raise ValueError('Draft cursor is past the end of the text')
    chips = {} if chips is None else chips
    if not isinstance(chips, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                          for k, v in chips.items()):
        raise ValueError('Draft chips must map keys to text')
    if any(not is_chip(key) for key in chips):
        raise ValueError('unsupported paste-chip format')
    payload = {'draft': draft, 'cursor': cursor, 'chips': dict(chips), 'chip_count': chip_count}
    images = store._attachments(attachments)
    if images:
        payload['attachments'] = images
    return payload


def _saved_payload(path):
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != DRAFT_VERSION:
        raise ValueError('unsupported draft version')
    updated = value.get('updated_at')
    if type(updated) not in (int, float) or not math.isfinite(updated):
        raise ValueError('invalid draft timestamp')
    payload = _payload(value['draft'], value['cursor'], value['chips'], value['chip_count'],
                       attachments=value.get('attachments'))
    pending = value.get('pending_send')
    if pending is not None:
        if not isinstance(pending, dict) or not isinstance(pending.get('text'), str):
            raise ValueError('invalid pending send')
        images = store._attachments(pending.get('attachments'))
        if images != payload.get('attachments', []) or (not images and not pending['text'].strip()):
            raise ValueError('invalid pending send')
        store._request_id(pending.get('request_id'))
        pending = dict(pending)
    return payload, pending, value


def _same_content(first, second):
    return (first['draft'] == second['draft'] and first['chips'] == second['chips']
            and first.get('attachments', []) == second.get('attachments', []))


class IntentNotSaved(OSError):
    """A send failed before its unsent file was on disk: nothing was appended, and nothing keeps the message."""


class DraftSession:
    """Own one draft lock; recover an inactive window rather than another live one.

    The box draft lives in `<session>.json`, each write stamped with a fresh `revision`. A message being sent has its own file beside it,
    `<session>.unsent.json`: the sent payload and its request id, written before the append and removed after the
    commit, so the box keeps saving normally while a slow drive holds the send. `unsent` is set when a start
    finds such a file that did not go through and its text could not go back into the box (the box held
    something else): the screen shows it as a failed message."""

    def __init__(self):
        self.restored = None
        self.unsent = None
        self.warnings = []
        self._mutex = threading.RLock()
        root = _directory()
        self.directory = root / 'drafts'
        created = not self.directory.exists()
        self.directory.mkdir(exist_ok=True, mode=0o700)
        if created:
            store._sync_directory(root)
        self._lock = None
        self._pending = None            # the request id the box draft would send under (a retried text)
        self._failed = None             # the request id in the unsent file
        self._superseded = None         # the revision the last send replaced (kept for a rewrite of its unsent file)
        self._revision = None           # the revision of the box draft file on disk, None when there is none
        candidates = {}
        for path in self.directory.glob('*.json'):
            stem = path.name[:-len(UNSENT_SUFFIX)] if path.name.endswith(UNSENT_SUFFIX) else path.stem
            if SESSION_ID.fullmatch(stem):
                try:
                    candidates[stem] = max(candidates.get(stem, 0), path.stat().st_mtime_ns)
                except FileNotFoundError:
                    pass
        for stem, _ in sorted(candidates.items(), key=lambda item: item[1], reverse=True):
            path = self.directory / (stem + '.json')
            unsent_path = self.directory / (stem + UNSENT_SUFFIX)
            try:
                lock = store._file_lock(path.with_suffix('.lock'), nonblocking=True)
            except BlockingIOError:
                continue
            except OSError as error:
                self.warnings.append(f'Saved draft {path.name} could not be locked; preserved ({type(error).__name__})')
                continue
            saved = pending = unsent = revision = None
            name = path.name
            try:
                try:
                    saved, pending, record = _saved_payload(path)
                    revision = record.get('revision')
                    if not saved['draft'] and not saved.get('attachments'):
                        saved = pending = revision = None
                except FileNotFoundError:
                    pass
                name = unsent_path.name
                try:
                    payload, sent, record = _saved_payload(unsent_path)
                    if sent is None:
                        raise ValueError('unsent file without its send')
                    unsent = (payload, sent, record.get('supersedes'))
                except FileNotFoundError:
                    pass
            except (ValueError, TypeError, KeyError, OSError) as error:
                lock.close()
                detail = str(error) if isinstance(error, ValueError) else type(error).__name__
                self.warnings.append(f'Saved draft {name} could not be read; preserved ({detail})')
                continue
            if pending is not None:
                try:
                    if self._committed(pending):
                        self._remove(path, 'An already sent draft')
                        saved = pending = revision = None
                except (ValueError, OSError) as error:
                    self.warnings.append(f'Draft delivery could not be confirmed; preserved ({type(error).__name__})')
            if unsent is not None:
                try:
                    if self._committed(unsent[1]):
                        # the exact draft this send superseded goes first (a newer one stays, whatever it says),
                        # and only once it is gone and synced does the intent go: any failure keeps the intent
                        gone = True
                        if saved is not None and revision is not None and revision == unsent[2]:
                            gone = self._remove(path, 'An already sent draft')
                            saved = pending = revision = None       # sent either way: never put back in the box
                        if gone:
                            self._remove(unsent_path, 'An already sent message')
                        unsent = None               # confirmed sent: not adopted, whether or not its files went
                except (ValueError, OSError) as error:
                    self.warnings.append(f'Draft delivery could not be confirmed; preserved ({type(error).__name__})')
            if saved is None and unsent is None:
                lock.close()
                continue
            if unsent is not None and saved is not None and revision is not None and revision == unsent[2]:
                saved = pending = revision = None       # the draft this send superseded: the message replaces it
            self.path, self._lock = path, lock
            self.unsent_path = unsent_path
            self.restored, self._pending, self._revision = saved, pending, revision
            if unsent is not None:
                self._adopt(unsent, saved, pending)
            break
        if self._lock is None:
            self.path = self.directory / (uuid.uuid4().hex + '.json')
            self._lock = store._file_lock(self.path.with_suffix('.lock'), nonblocking=True)
        self.session_id = self.path.stem
        self.unsent_path = self.path.with_name(self.session_id + UNSENT_SUFFIX)
        self._last_payload = _payload(**self.restored) if self.restored else None

    @staticmethod
    def _committed(pending):
        """True when this pending send is already in the log (and says the same); ValueError if the record differs."""
        committed = store.find_request(pending['request_id'])
        if committed is None:
            return False
        if (committed['sender'] != store.USER or committed['text'] != pending['text']
                or committed.get('attachments', []) != pending.get('attachments', [])):
            raise ValueError('pending send does not match its committed record')
        return True

    def _remove(self, path, what):
        """Delete `path` and sync the folder; False (with a warning) if that could not be done."""
        try:
            path.unlink()
            store._sync_directory(self.directory)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            self.warnings.append(f'{what} could not be cleaned up; it was not restored')
            return False

    def _adopt(self, unsent, saved, pending):
        """An unsent message that did not go through. With an empty box (or the same text in it) it goes back into
        the box under its request id, so a retry stays one message; with other text in the box it stays apart, as
        `unsent`, for the screen to show."""
        payload, sent, _ = unsent
        if saved is not None and (pending is None or pending['request_id'] != sent['request_id']):
            self.unsent = {'payload': payload, 'pending': sent}
            self._failed = sent
            return
        try:
            self._reclaim(payload, sent)
        except OSError as error:
            self.warnings.append(f'Unsent message could not be moved into the draft; preserved ({type(error).__name__})')
            self.unsent = {'payload': payload, 'pending': sent}
            self._failed = sent
            return
        self.restored = payload

    def _reclaim(self, payload, pending):
        """The box draft becomes `payload` with `pending` as its request id; the unsent file goes."""
        revision = uuid.uuid4().hex
        record = dict(payload, version=DRAFT_VERSION, updated_at=time.time(), pending_send=pending, revision=revision)
        store._atomic_json(self.path, record)
        self._pending, self._last_payload, self._failed, self._revision = pending, _payload(**payload), None, revision
        try:
            self.unsent_path.unlink()
            store._sync_directory(self.directory)
        except FileNotFoundError:
            pass
        except OSError:
            pass                        # the same request id sits in both: the next start drops the unsent one

    def reclaim(self, draft, cursor, chips=None, chip_count=0, *, attachments=None):
        """A failed message goes back into the box: saved as the draft, keeping its request id so a retry is
        idempotent. Whatever draft was saved is replaced: the screen only asks with an empty box."""
        payload = _payload(draft, cursor, chips, chip_count, attachments=attachments)
        with self._mutex:
            if self._lock is None:
                raise ValueError('Draft session is closed')
            store._prepare()
            if self._failed is None:
                self.save(draft, cursor, chips, chip_count, attachments=attachments)
                return
            self._reclaim(payload, self._failed)
            self.restored = None

    def save(self, draft, cursor, chips=None, chip_count=0, *, attachments=None):
        payload = _payload(draft, cursor, chips, chip_count, attachments=attachments)
        with self._mutex:
            if self._lock is None:
                raise ValueError('Draft session is closed')
            store._prepare()
            if payload == self._last_payload:
                return
            pending = None
            if not draft and not payload.get('attachments'):
                try:
                    self.path.unlink()
                    store._sync_directory(self.directory)
                except FileNotFoundError:
                    pass
                self._revision = None
            else:
                revision = uuid.uuid4().hex
                record = dict(payload, version=DRAFT_VERSION, updated_at=time.time(), revision=revision)
                if self._pending is not None and self._last_payload and _same_content(payload, self._last_payload):
                    pending = record['pending_send'] = self._pending
                store._atomic_json(self.path, record)
                self._revision = revision
            self._pending = pending
            self._last_payload = payload
            self.restored = None

    def _journal(self, text, payload, supersedes):
        """Write the unsent file for `text` (the box as sent is `payload`), under the request id of an earlier
        try of the same text if there is one. Returns the pending send."""
        images = payload.get('attachments', [])
        pending = next((p for p in (self._pending, self._failed)
                        if p is not None and p['text'] == text and p.get('attachments', []) == images), None)
        if pending is None:
            pending = {'request_id': uuid.uuid4().hex, 'text': text}
            if images:
                pending['attachments'] = images
        record = dict(payload, version=DRAFT_VERSION, updated_at=time.time(), pending_send=pending,
                      supersedes=supersedes)       # the saved draft this message replaces, by revision
        store._atomic_json(self.unsent_path, record)
        self._failed = pending              # on disk now: a failure from here on can be retried under this id
        return pending

    def keep_unsent(self, text, draft, cursor, chips=None, chip_count=0, *, attachments=None):
        """Write the unsent file of a message whose first write failed, so it survives a restart; nothing is sent."""
        payload = _payload(draft, cursor, chips, chip_count, attachments=attachments)
        with self._mutex:
            if self._lock is None:
                raise ValueError('Draft session is closed')
            store._prepare()                # (a failure here comes back to the screen as it is: it retries)
            self._journal(text, payload, self._superseded)

    def send(self, text, draft, cursor, chips=None, chip_count=0, *, attachments=None, committed=None):
        """Journal the message in its own unsent file before the append; a committed retry never becomes a second
        message. `draft`..`attachments` are the box as it was sent (what a failed send puts back). `committed`, if
        given, is called with the record as soon as it is durable; an error in it is dropped, never a failed send.
        The box draft is not touched, except to clear it when it still holds the text just sent."""
        payload = _payload(draft, cursor, chips, chip_count, attachments=attachments)
        images = payload.get('attachments', [])
        if not isinstance(text, str) or (not text.strip() and not images):
            raise ValueError('Message text must not be empty')
        if not draft and not images:
            raise ValueError('Sending requires a nonempty saved draft')
        with self._mutex:
            if self._lock is None:
                raise ValueError('Draft session is closed')
            self._superseded = self._revision   # fixed now: a later draft is not what this message replaces
            try:
                store._prepare()
                pending = self._journal(text, payload, self._superseded)
            except OSError as error:
                raise IntentNotSaved(error.errno, error.strerror or str(error)) from error
            message = store.append_message(store.USER, text, request_id=pending['request_id'], attachments=images)
            self._failed = None
            if committed is not None:
                try:
                    committed(message)
                except Exception:           # noqa: BLE001 - only a hint to draw sooner: the send's own result
                    pass                    # still reaches the caller, and the intent is cleared below
            cleared = True
            if self._revision is not None:
                try:
                    self.save('', 0)        # the saved draft is an earlier edit of this text: it must not come back
                except OSError:
                    # The unsent file stays, committed: the next start drops that exact draft by its revision.
                    cleared = False
                    self._pending = self._last_payload = self.restored = None
            if self._pending is not None and self._pending['request_id'] == pending['request_id']:
                self._pending = None
            if cleared:
                try:
                    self.unsent_path.unlink()
                    store._sync_directory(self.directory)
                except OSError:
                    pass                    # committed: the next start finds it so and removes it
            return message

    def close(self):
        with self._mutex:
            if self._lock is not None:
                self._lock.close()
                self._lock = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
