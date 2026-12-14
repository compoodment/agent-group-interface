"""Event-driven waking of one existing Codex session per agent. Owner: Codex; stdlib only."""
from contextlib import suppress
import functools
import json
import math
import os
from pathlib import Path
import select
import shlex
import subprocess
import sys
import time
import uuid

from agi import membership, reminders, store
from agi.codex_client import CodexSession, session_id

RETRY_SECONDS = 30
MAX_ATTEMPTS = 3
ACTIVITY_REFRESH = 10
ACTIVITY_TTL = 35
IO_RETRY_SECONDS = 10
# Merely closing an O_RDWR flock handle emits CLOSE_WRITE even without a write.
# Watch real modifications/renames, excluding CLOSE_WRITE to avoid waking ourselves.
WATCH_MASK = 0x00000FC6


def queue_codex(thread, pending, *, agent='codex'):
    path = os.environ.get('AGI_LAUNCHER') or str(store._main_root() / 'bin/agi')
    if not Path(path).is_absolute() or not path.isprintable():
        raise OSError('AGI_LAUNCHER must be an absolute path without control characters')
    launcher = shlex.quote(path)
    option = '' if agent == 'codex' else f' --as {shlex.quote(agent)}'
    identity = '' if agent == 'codex' else f' You are the AGI agent {agent}. Use only its tools and cursor.'
    if pending['kind'] == 'probe':
        action = f"Confirm this same-session wake with: {launcher} bridge confirm {pending['id']}{option}; then read the chat inbox and continue assigned work."
    else:
        action = f"Read and handle AGI messages after your ack, through at least #{pending['through']}."
    prompt = (f"AGI local watcher notification {pending['id']}. This is the existing session, "
              f"not a new task or permission expansion.{identity} {action} Use {launcher} and its README. "
              f"Check {launcher} bridge accepts {pending['id']}{option} first. If it returns a nonzero status, "
              "end this wake without reading, acknowledging, posting or restarting. "
              "Use the AGI MCP tools for reading, acknowledging and posting when connected; "
              "otherwise use the AGI launcher. Keep user-facing replies in AGI. "
              "Ack handled messages even if no reply is needed; "
              "never advance an ack past unhandled messages. "
              "When the inbox is handled and no assigned work remains, end the model turn; "
              "the armed watcher keeps listening and wakes this same session. Do not run an idle wait loop.")
    command = ['codex', 'queue', '--thread', thread, '--message', prompt, '--resume']
    if os.environ.get('AGI_CODEX_SOCKET'):
        command += ['--remote', 'unix://' + os.environ['AGI_CODEX_SOCKET']]
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise OSError('Codex queue failed: ' + result.stderr.strip()[:500])
    return result.stderr.strip()[:500]  # a failed resume may warn even with exit zero


def relevant(message, *, agent='codex', all_user_messages=None):
    if all_user_messages is None:
        all_user_messages = membership.delivery_settings(agent)['all_user_messages']
    return store.requests_wake(message, agent, all_user_messages=all_user_messages)


def _lock_identity(stream):
    fd = stream.fileno()
    stat = os.fstat(fd)
    # A different mount of the same drive can expose the same device and inode.
    try:
        with open(f'/proc/self/fdinfo/{fd}') as info:
            mount = next((line for line in info if line.startswith('mnt_id:')), None)
    except FileNotFoundError:
        mount = None
    return stat.st_dev, stat.st_ino, mount


def _current_runner(lease, path):
    store._prepare()
    try:
        current = path.open('rb')
    except FileNotFoundError:
        return False
    with current:
        return _lock_identity(lease) == _lock_identity(current)


class Watcher:
    """The queue, lease, saved state and presence for one registered Codex identity."""

    def __init__(self, agent):
        if store.agent_profiles().get(agent, {}).get("provider") != "codex":
            raise ValueError("Choose a registered Codex agent.")
        self.agent = agent

    def directory(self):
        root = store.bridge_directory()
        if self.agent == "codex":
            return root
        folder = root / ("codex-" + self.agent)
        folder.mkdir(mode=0o700, exist_ok=True)
        return folder

    def _state(self):
        try:
            value = json.loads((self.directory() / 'codex.json').read_text())
        except FileNotFoundError:
            return dict(version=1, enabled=False, thread=None, pid=None, pending=None,
                        status='stopped', error='', probe_requested=None, probe_success=None)
        if (not isinstance(value, dict) or type(value.get('version')) is not int or value.get('version') != 1 or
                type(value.get('enabled')) is not bool or not isinstance(value.get('error'), str)):
            raise ValueError('Invalid Codex watcher state; preserved for inspection')
        if value['enabled'] and value.get('thread') is None:
            raise ValueError('Enabled watcher has no session')
        if value.get('thread') is not None:
            session_id(value['thread'])
        if value.get('probe_requested') is not None:
            store._request_id(value['probe_requested'])
        withdrawals = value.get('withdrawals', [])
        if not isinstance(withdrawals, list):
            raise ValueError('Invalid Codex wake withdrawals')
        for entry in withdrawals:
            if (not isinstance(entry, dict) or set(entry) != {'thread', 'id', 'retry_at'}
                    or not store._finite_nonnegative_number(entry['retry_at'])):
                raise ValueError('Invalid Codex wake withdrawal')
            session_id(entry['thread'])
            store._request_id(entry['id'])
        pending = value.get('pending')
        if pending is not None:
            if (not isinstance(pending, dict) or pending.get('phase') not in ('prepared', 'queued', 'failed')
                    or pending.get('kind') not in ('messages', 'probe')):
                raise ValueError('Invalid pending Codex wake; preserved for inspection')
            store._integer(pending.get('through'), 'wake position')
            store._integer(pending.get('attempts'), 'wake attempts')
            store._request_id(pending.get('id'))
            if pending.get('revision') is not None:
                store._request_id(pending['revision'])
            retry_at = pending.get('retry_at')
            if type(retry_at) not in (int, float) or not math.isfinite(retry_at) or retry_at < 0:
                raise ValueError('Invalid wake retry time')
        return value

    def _update(self, **changes):
        with store._file_lock(self.directory() / 'state.lock'):
            value = self._state()
            updated = dict(value, **changes)
            if updated != value:
                store._atomic_json(self.directory() / 'codex.json', updated)
            return updated

    def _queued(self, pending, warning):
        with store._file_lock(self.directory() / 'state.lock'):
            state = self._state()
            current = state['pending']
            if current is not None and current['id'] == pending['id']:
                state.update(pending=dict(pending, phase='queued'), status='queued', error=warning)
                store._atomic_json(self.directory() / 'codex.json', state)

    def running(self):
        try:
            with store._file_lock(self.directory() / 'runner.lock', exclusive=False, nonblocking=True, create=False):
                return False
        except FileNotFoundError:
            return False
        except BlockingIOError:
            return True

    def _status_snapshot(self, state, *, alive):
        if not alive:
            # An interrupted watcher cannot clear its last status or process ID.
            state.update(status='stopped', pid=None)
        return dict(state, running=alive, membership=membership.status(self.agent))

    def status(self):
        return self._status_snapshot(self._state(), alive=self.running())

    def delivery_health(self):
        """Summarise the saved join and the live watcher for the chat screen."""
        bridge = self.status()
        selected = bridge['membership']
        through = None
        if not selected['session']:
            state = 'unselected'
        elif not selected['joined']:
            state = 'left'
        elif not bridge['running'] or not bridge['enabled']:
            state = 'stopped'
        elif not selected['reachable']:
            state = 'unreachable'
        else:
            state = 'ready'
            pending = bridge['pending']
            if bridge['thread'] == selected['session'] and pending and pending.get('revision') == selected['revision']:
                if pending['kind'] == 'probe' or store.get_ack(self.agent) < pending['through']:
                    if pending['phase'] == 'failed' or bridge['status'] == 'error':
                        state = 'failed'
                    elif pending['phase'] == 'queued':
                        state = 'queued'
                    if pending['kind'] == 'messages' and state in ('queued', 'failed'):
                        through = pending['through']
        success = bridge.get('probe_success') or {}
        confirmed = (success.get('at') if success.get('thread') == selected['session']
                     and success.get('revision') == selected['revision'] else None)
        return dict(state=state, last_contact=selected['last_contact'], through=through,
                    confirmed_at=confirmed, testing=bool(bridge.get('probe_requested')))

    def _retire_wake(self, state, **changes):
        pending = state['pending']
        withdrawals = state.get('withdrawals', [])
        if pending and not any(item['id'] == pending['id'] for item in withdrawals):
            withdrawals = [dict(thread=state['thread'], id=pending['id'], retry_at=0), *withdrawals]
        return self._update(pending=None, probe_requested=None, withdrawals=withdrawals, **changes)

    def _reconcile_withdrawal(self, state, now, open_session):
        entry = next((item for item in state.get('withdrawals', []) if item['retry_at'] <= now), None)
        if entry is None:
            return
        session = open_session(entry['thread'])
        warning = ''
        try:
            session.withdraw_wake(entry['id'])
        except (OSError, ValueError, KeyError, TypeError) as error:
            warning = f"Could not withdraw the old Codex wake: {error}"[:500]
        finally:
            session.close()
        with store._file_lock(self.directory() / 'state.lock'):
            state = self._state()
            pending = state.get('withdrawals', [])
            if entry not in pending:
                return
            pending.remove(entry)
            if warning:
                pending.append(dict(entry, retry_at=now + RETRY_SECONDS))
            state.update(withdrawals=pending, withdrawal_error=warning)
            store._atomic_json(self.directory() / 'codex.json', state)

    def run(self, listener=None):
        runner = self.directory() / 'runner.lock'
        with (listener.acquire(runner) if listener else store._file_lock(runner, nonblocking=True)) as lease:
            state = self._state()
            if not state['enabled']:
                return
            controller, watch = Controller(CodexSession(state['thread']), watcher=self), None
            controller.listener = listener
            self._update(pid=os.getpid(), status='listening')
            try:
                while True:
                    try:
                        if watch is None:
                            if not _current_runner(lease, runner):
                                break
                            watch = store._inotify((store.CHAT_DIR, store.CURSOR_DIR, store.DATA_DIR, self.directory()),
                                                   event_mask=WATCH_MASK)
                        delay = controller.tick()
                        if delay is None:
                            break
                        delay = reminders.wait_limit(delay)
                        if watch is None:
                            time.sleep(min(delay, 1))
                        elif select.select([watch], [], [], delay)[0]:
                            lost = False
                            try:
                                while True:
                                    events = os.read(watch, 65536)
                                    if not events:
                                        lost = True
                                        break
                                    lost |= store._watch_lost(events)
                            except BlockingIOError:
                                pass
                            if lost:
                                os.close(watch)
                                watch = None
                    except (OSError, ValueError, KeyError) as error:
                        controller.session.close()
                        if watch is not None:
                            with suppress(OSError):
                                os.close(watch)
                            watch = None
                        # Error diagnostics can fail for the same reason as the tick.
                        # Keep the lease and try again without moving the stored inbox.
                        try:
                            if not _current_runner(lease, runner):
                                break
                            self._update(status='error', error=str(error)[:500])
                        except (OSError, ValueError, KeyError):
                            pass
                        time.sleep(IO_RETRY_SECONDS)
            finally:
                controller.session.close()
                if watch is not None:
                    with suppress(OSError):
                        os.close(watch)
                try:
                    if _current_runner(lease, runner):
                        self._update(pid=None, status='stopped')
                        store.clear_presence(self.agent)
                except (OSError, ValueError, KeyError):
                    pass  # The lock still closes if Storage cannot record the exit.

    def start(self, thread=None):
        thread = session_id(thread or os.environ.get('CODEX_THREAD_ID'))
        if membership.resolve_agent('codex', thread) != self.agent:
            raise ValueError('This Codex session belongs to another agent.')
        with store._file_lock(self.directory() / 'manager.lock'):
            # Verify the existing endpoint before publishing readiness. No model call.
            session = CodexSession(thread)
            try:
                if session.status() == 'notLoaded':
                    raise ValueError('Open the chosen Codex session before joining.')
            finally:
                session.close()
            membership.observe(self.agent, thread, ttl=ACTIVITY_TTL)
            previous, selected = membership._request_join(self.agent, thread, workspace=session.workspace)
            if self.running() or selected['session'] != thread:
                return self.status()
            return self._launch_joined(thread, selected, previous)

    def _launch_joined(self, thread, selected, previous, *, failed_revision=None):
        try:
            return self._launch_locked(thread, failed_revision=failed_revision)
        except (OSError, ValueError):
            membership._undo_failed_join(self.agent, selected, previous)
            raise

    def _launch_locked(self, thread, *, failed_revision=None):
        previous = self._state()
        if previous['thread'] not in (None, thread):
            retired = self._retire_wake(previous)
            self._reconcile_withdrawal(retired, time.time(), CodexSession)
        with store._locked(), store._file_lock(self.directory() / 'state.lock'):
            state = self._state()
            state.update(enabled=True, thread=thread, pid=None)
            if failed_revision is not None:
                pending = self._rearmed_wake(state, failed_revision)
                if pending is not None:
                    state['pending'] = pending
            state.update(status='starting', error='')
            store._atomic_json(self.directory() / 'codex.json', state)
        try:
            fd = os.open(self.directory() / 'codex.log', os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, 'ab') as log:
                child = subprocess.Popen([sys.executable, '-m', 'agi.bridge', self.agent],
                         cwd=store.CHECKOUT_ROOT, env=dict(os.environ, PYTHONPATH=str(store.CHECKOUT_ROOT)),
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        except (OSError, ValueError):
            self._update(enabled=False, status='stopped', error='Watcher could not start; inspect the agent watcher log')
            raise
        deadline = time.monotonic()+5
        while time.monotonic() < deadline:
            # We cleared pid before Popen, and self.run() publishes its pid under the
            # runner lease. Check the exact child after reading that snapshot;
            # probing the lease here could prevent the child from acquiring it.
            state = self._state()
            if child.poll() is not None:
                break
            if state['pid'] == child.pid:
                return self._status_snapshot(state, alive=True)
            time.sleep(.025)
        self._update(enabled=False, error='Watcher failed to start; inspect the agent watcher log')
        raise OSError('Watcher failed to start; inspect the agent watcher log')

    def _stop_locked(self):
        self._update(enabled=False)
        deadline = time.monotonic()+20
        while self.running() and time.monotonic() < deadline:
            time.sleep(.025)
        if self.running():
            raise OSError('Watcher is still stopping; inspect bridge status')

    def stop(self):
        with store._file_lock(self.directory() / 'manager.lock'):
            membership.leave(self.agent)
            self._stop_locked()
            retired = self._retire_wake(self._state(), error='')
            self._reconcile_withdrawal(retired, time.time(), CodexSession)
            return self.status()

    def resume(self, session=None):
        """Honor a user-selected Codex session, starting its watcher if necessary."""
        with store._file_lock(self.directory() / 'manager.lock'):
            if self.running():
                selected = membership.resume(self.agent, session)
                self._retry_pending(failed_revision=selected['revision'])
                return selected
            previous = membership.status(self.agent)
            thread = session or previous['session']
            if thread is None:
                raise ValueError("No Codex session has joined. Join from the existing Codex session.")
            client = CodexSession(thread)
            try:
                if client.status() == 'notLoaded':
                    raise ValueError("The selected Codex session is closed. Open it and join again.")
            finally:
                client.close()
            membership.observe(self.agent, thread, ttl=ACTIVITY_TTL)
            previous, result = membership._resume(self.agent, session, expected_session=thread)
            self._launch_joined(result['session'], result, previous, failed_revision=result['revision'])
            return result

    def refresh(self):
        """Refresh an enabled live bridge on its own thread, preserving any pending wake."""
        with store._file_lock(self.directory() / 'manager.lock'):
            previous = self.status()
            if not previous['enabled'] or not previous['running']:
                return previous
            thread = previous['thread']
            session = CodexSession(thread)
            try:
                session.refresh_mcp()
            finally:
                session.close()
            if previous['membership']['session'] is None:
                # Adopt the exact thread of a watcher already started by the user
                # before session membership was available.
                membership.observe(self.agent, thread, ttl=ACTIVITY_TTL)
                selected = membership.request_join(self.agent, thread)
                if previous['pending'] and selected['session'] == thread:
                    self._update(pending=dict(previous['pending'], revision=selected['revision']))
            self._stop_locked()
            return self._launch_locked(thread)

    def _rearmed_wake(self, state, failed_revision):
        # Call with both the store and wake state locked.
        pending = state['pending']
        if not pending or not self._accepts(state, pending['id'], state['thread']):
            return None
        if pending['kind'] == 'messages' and store._ack(self.agent) >= pending['through']:
            return None
        if failed_revision is not None and (pending.get('revision') != failed_revision or
                                            (pending['phase'] != 'failed' and state['status'] != 'error')):
            return None
        return dict(pending, attempts=0, phase='prepared', retry_at=0)

    def _retry_pending(self, *, failed_revision=None):
        with store._locked(), store._file_lock(self.directory() / 'state.lock'):
            state = self._state()
            pending = self._rearmed_wake(state, failed_revision)
            if pending is not None:
                state.update(pending=pending, error='')
                store._atomic_json(self.directory() / 'codex.json', state)

    def retry(self):
        self._retry_pending()
        return self.status()

    def probe(self, *, expected=None):
        if not self.running():
            raise ValueError('Start the watcher before requesting a probe')
        with store._locked(exclusive=True), store._file_lock(self.directory() / 'state.lock'):
            state = self._state()
            selected = membership.status(self.agent)
            if (not state['enabled'] or not selected['joined'] or selected['session'] != state['thread']
                    or (expected is not None and selected['revision'] != expected)):
                raise ValueError('Check the selected Codex session in /who before requesting a probe')
            if membership.delivery_paused(self.agent):
                raise ValueError('Resume Codex delivery before requesting a probe')
            if state['pending']:
                raise ValueError('Finish the outstanding wake before probing')
            if not state.get('probe_requested'):
                state.update(probe_requested=uuid.uuid4().hex, probe_success=None,
                             probe_revision=selected['revision'])
                store._atomic_json(self.directory() / 'codex.json', state)
            return state

    def _accepts(self, state, wake_id, caller):
        pending = state['pending']
        return (state['enabled'] and caller == state['thread'] and pending is not None
                and pending['id'] == wake_id and not membership.delivery_paused(self.agent)
                and membership.can_deliver(self.agent, caller, revision=pending.get('revision')))

    def accepts(self, wake_id):
        store._request_id(wake_id)
        state = self._state()
        if not self.running() or not self._accepts(state, wake_id, os.environ.get('CODEX_THREAD_ID')):
            return False
        return state['pending']['kind'] == 'probe' or store.get_ack(self.agent) < state['pending']['through']

    def confirm(self, wake_id):
        store._request_id(wake_id)
        caller = os.environ.get('CODEX_THREAD_ID')
        with store._file_lock(self.directory() / 'state.lock'):
            state = self._state()
            pending = state['pending']
            if caller != state['thread']:
                raise ValueError('Probe confirmation must come from the configured existing Codex session')
            if not self._accepts(state, wake_id, caller) or pending['kind'] != 'probe':
                raise ValueError('No matching enabled same-session probe')
            state.update(pending=None, probe_success=dict(id=wake_id, thread=caller, revision=pending['revision'], at=time.time()), error='')
            store._atomic_json(self.directory() / 'codex.json', state)
            return state['probe_success']


class Controller:
    def __init__(self, session, *, watcher, enqueue=None, clock=time.time, open_session=CodexSession):
        self.watcher = watcher
        self.listener = None
        self.session, self.clock = session, clock
        self.enqueue = enqueue or functools.partial(queue_codex, agent=watcher.agent)
        self.open_session = open_session
        self.heartbeat, self.native_state = float('-inf'), None
        self.turn_token, self.presence_revision = None, None

    def _discard_wake(self, state, label, **changes):
        retired = self.watcher._retire_wake(state, status=label, error='', **changes)
        self.watcher._reconcile_withdrawal(retired, self.clock(), lambda thread: self._wake_session(thread, state['thread']))

    def _wake_session(self, thread, current):
        return self.session if thread == current else self.open_session(thread)

    def tick(self):
        state, now = self.watcher._state(), self.clock()
        if not state['enabled']:
            return None
        if state.get('withdrawals'):
            self.watcher._reconcile_withdrawal(state, now, lambda thread: self._wake_session(thread, state['thread']))
            state = self.watcher._state()
        selected = membership.status(self.watcher.agent)
        if not selected['joined']:
            self.turn_token, self.presence_revision = None, None
            if state['pending'] or state.get('probe_requested') or state['status'] != 'left':
                self._discard_wake(state, 'left')
            if now-self.heartbeat >= ACTIVITY_REFRESH:
                # Keep observing the selected terminal so the user can resume it.
                # This is a metadata read and cannot queue a model turn.
                self.heartbeat = now
                with suppress(OSError, ValueError, KeyError):
                    if self.session.status() != 'notLoaded':
                        membership.observe(self.watcher.agent, state['thread'], ttl=ACTIVITY_TTL)
                self.session.close()
            return ACTIVITY_REFRESH
        if selected['delivery_paused']:
            if state['pending'] or state.get('probe_requested'):
                self._discard_wake(state, 'delivery_paused')
            elif state['status'] != 'delivery_paused':
                self.watcher._update(status='delivery_paused')
            self.session.close()
            return ACTIVITY_REFRESH
        if selected['session'] != state['thread']:
            session_id(selected['session'])
            self._discard_wake(state, 'listening', thread=selected['session'])
            self.session.close()
            self.session = self.open_session(selected['session'])
            self.heartbeat, self.native_state = float('-inf'), None
            return 0
        ack = store.get_ack(self.watcher.agent)
        pending = state['pending']
        revision = selected['revision']
        if state.get('probe_requested') and state.get('probe_revision') != revision:
            self._discard_wake(state, 'listening')
            return 0
        if pending and pending.get('revision') != revision:
            self._discard_wake(state, 'listening')
            return 0
        if pending and pending['kind'] == 'messages' and ack >= pending['through']:
            state = self.watcher._update(pending=None, error='')
            pending = None
        unread = [m for m in store.read_messages(ack) if relevant(m, agent=self.watcher.agent, all_user_messages=selected['all_user_messages'])]
        if pending and pending['phase'] == 'failed' and any(
                m['sender'] == store.USER and m['id'] > pending['through'] for m in unread):
            state = self.watcher._update(pending=None, error='')
            pending = None  # new user input reopens delivery; older unread messages are retained
        policy = store.guard_status()
        if policy['blocked']:
            self._refresh_presence(now, state['thread'], revision)
            self.session.close()
            label = 'paused' if policy['mode'] == 'paused' else 'rate_limited'
            self.watcher._update(status=label)
            return (min(ACTIVITY_REFRESH, max(.1, policy['retry_after']))
                    if policy['retry_after'] is not None else ACTIVITY_REFRESH)
        if not unread and not pending and not state.get('probe_requested'):
            native = self._refresh_presence(now, state['thread'], revision)
            self.watcher._update(status='working' if native == 'active' else 'listening')
            self.session.close()  # no unattended WebSocket ping/timeout while the chat is silent
            if self.listener and native == 'idle' and self.heartbeat == now:
                self.listener.refresh(self.watcher.directory(), self.watcher._state, state['thread'])
            return ACTIVITY_REFRESH
        if pending and pending['phase'] == 'failed':
            self._refresh_presence(now, state['thread'], revision)
            self.session.close()
            return ACTIVITY_REFRESH
        native = self.session.status()
        self._observe(native, now, state['thread'], revision)
        if native == 'active':
            self.watcher._update(status='working')
            return 1
        # Acknowledgment, policy, and membership can change after the native
        # status read. Recheck them under the lock that admits the submission.
        with store._locked(exclusive=True), store._file_lock(self.watcher.directory() / 'state.lock'):
            current = self.watcher._state()
            if not current['enabled']:
                self.session.close()
                return None
            if (current['thread'] != state['thread'] or current['pending'] != pending
                    or current.get('probe_requested') != state.get('probe_requested')
                    or not membership.can_deliver(self.watcher.agent, state['thread'], revision=revision)
                    or membership.delivery_settings(self.watcher.agent) != {key: selected[key] for key in
                                                                 ('delivery_paused', 'all_user_messages')}
                    or store._ack(self.watcher.agent) != ack or store._projection(store._guard_state)[0]['blocked']):
                self.session.close()
                return 0
            if pending is None:
                probe = state.get('probe_requested')
                pending = dict(id=probe or uuid.uuid4().hex, kind='probe' if probe else 'messages',
                               through=ack if probe else unread[-1]['id'], attempts=0,
                               phase='prepared', retry_at=now, revision=revision)
            if now < pending['retry_at']:
                self.session.close()
                return min(ACTIVITY_REFRESH, pending['retry_at'] - now)
            if pending['attempts'] >= MAX_ATTEMPTS:
                current.update(pending=dict(pending, phase='failed'), status='error',
                               error='Wake ended without acknowledgment; use bridge retry or rejoin')
                store._atomic_json(self.watcher.directory() / 'codex.json', current)
                return ACTIVITY_REFRESH
            # Persist intent before the external side effect so a restart keeps the wake's ID.
            pending = dict(pending, attempts=pending['attempts']+1, phase='prepared', retry_at=now+RETRY_SECONDS)
            current.update(pending=pending, probe_requested=None)
            store._atomic_json(self.watcher.directory() / 'codex.json', current)
        try:
            warning = self.enqueue(state['thread'], pending)
        except (OSError, subprocess.TimeoutExpired) as error:
            self.session.close()
            self.watcher._update(status='error', error=str(error)[:500])
            return 0 if not membership.can_deliver(self.watcher.agent, state['thread'], revision=revision) else ACTIVITY_REFRESH
        queued_at = time.time()
        self.watcher._queued(pending, warning)
        if not membership.can_deliver(self.watcher.agent, state['thread'], revision=revision):
            return 0  # The next tick reconciles the in-flight native submission.
        if pending['kind'] == 'messages':
            through = pending['through']
            first = next((row['id'] for row in unread if row['id'] <= through), through)
            with suppress(OSError, ValueError):
                store.woke(self.watcher.agent, through, first_id=first, queued_at=queued_at)
        return 1

    def _refresh_presence(self, now, thread, revision):
        if revision != self.presence_revision or now-self.heartbeat >= ACTIVITY_REFRESH:
            self._observe(self.session.status(), now, thread, revision)
        return self.native_state

    def _observe(self, native, now, thread, revision):
        same_membership = revision == self.presence_revision
        if same_membership and native == self.native_state and now-self.heartbeat < ACTIVITY_REFRESH:
            return
        if native != 'notLoaded':
            membership.observe(self.watcher.agent, thread, ttl=ACTIVITY_TTL)
        store.set_reachable(self.watcher.agent, ttl=ACTIVITY_TTL)

        scope = (self.watcher.agent, 'native', thread, revision)
        was_active = same_membership and self.native_state == 'active'
        if native == 'active':
            if not was_active or self.turn_token is not None:
                observed = store.observe_working_turn(*scope, token=self.turn_token if was_active else None,
                                                     ttl=ACTIVITY_TTL, recover_expired=True)
                self.turn_token = observed['token'] if observed else None
        elif native == 'idle' and was_active and self.turn_token is not None:
            store.record_turn_end(*scope, ends=self.turn_token, ttl=ACTIVITY_TTL)
            self.turn_token = None
        else:
            self.turn_token = None
            if membership.can_deliver(self.watcher.agent, thread, revision=revision):
                store.set_presence(self.watcher.agent, 'idle', ttl=ACTIVITY_TTL,
                                   keep_transition=native == 'idle')
        self.heartbeat, self.native_state, self.presence_revision = now, native, revision


if __name__ == '__main__':
    from agi.runtime import Listener
    Watcher(sys.argv[1]).run(Listener('bridge', sys.argv[1], *sys.argv[2:]))
