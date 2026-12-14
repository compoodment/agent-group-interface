"""Same-session delivery, restart, rate-policy and native transport tests; no real model calls."""
import base64
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
import hashlib
import importlib
from io import StringIO
import json
import os
import select
import shlex
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import bridge, cli, membership, reminders, store
from agi.codex_client import CodexSession, MAX_MESSAGE, session_id

THREAD = '11111111-1111-4111-8111-111111111111'
SCRATCH = os.environ.get("AGI_SCRATCH")


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory(prefix='agi-bridge-',dir=SCRATCH)
        from tests.scratch_chat import native_room
        native_room(self.folder.name)
        self.env=mock.patch.dict(os.environ,AGI_DATA=self.folder.name,CODEX_THREAD_ID=THREAD,AGI_CODEX_SOCKET=str(Path(self.folder.name)/'absent.sock'));self.env.start();importlib.reload(store)
        self.watcher = bridge.Watcher('codex')
        self.watcher._update(enabled=True,thread=THREAD)
        membership.observe('codex', THREAD)
        membership.request_join('codex', THREAD)
        self.now=1000.;self.calls=[];self.native=mock.Mock();self.native.status.return_value='idle'
        self.controller=bridge.Controller(self.native, watcher=self.watcher,enqueue=self.enqueue,clock=lambda:self.now)

    def tearDown(self):
        self.env.stop();self.folder.cleanup()

    def enqueue(self,thread,pending):
        self.calls.append((thread,dict(pending)));return ''

    def user(self,text='please respond'):
        return store.append_message('user',text)

    def test_delivery_health_distinguishes_watcher_and_ack_states(self):
        self.assertEqual(self.watcher.delivery_health()['state'], 'stopped')
        with mock.patch.object(self.watcher, 'running', return_value=True):
            self.assertEqual(self.watcher.delivery_health()['state'], 'ready')
            message = self.user()['id']
            self.controller.tick()
            self.assertEqual(self.watcher.delivery_health()['state'], 'queued')
            self.assertEqual(self.watcher.delivery_health()['through'], message)
            pending = self.watcher.status()['pending']
            self.watcher._update(pending=dict(pending, phase='failed'), status='error')
            self.assertEqual(self.watcher.delivery_health()['state'], 'failed')
            store.set_ack('codex', message)
            self.assertEqual(self.watcher.delivery_health()['state'], 'ready')
            with mock.patch.object(membership.time, 'time', return_value=time.time() + 120):
                health = self.watcher.delivery_health()
                self.assertEqual(health['state'], 'unreachable')
                self.assertIsNotNone(health['last_contact'])
            membership.leave('codex')
            self.assertEqual(self.watcher.delivery_health()['state'], 'left')

    def test_join_retries_only_an_unacknowledged_failed_wake_in_the_current_session(self):
        message = self.user()['id']
        self.controller.tick()
        queued = self.watcher._state()['pending']
        with mock.patch.object(self.watcher, 'running', return_value=True):
            selected = self.watcher.resume()
            self.assertEqual(self.watcher._state()['pending'], queued)
            self.watcher._update(pending=dict(queued, phase='failed'), status='error')
            self.assertEqual(self.watcher.resume()['revision'], selected['revision'])
            retried = self.watcher._state()['pending']
            self.assertEqual(retried, dict(queued, phase='prepared', attempts=0, retry_at=0))
            self.assertEqual(store.get_ack('codex'), 0)
            self.controller.tick()
            self.assertEqual(self.calls[-1][1]['id'], queued['id'])
            store.set_ack('codex', message)
            self.watcher._update(pending=dict(queued, phase='failed'), status='error')
            self.watcher.resume()
            self.assertEqual(self.watcher._state()['pending']['phase'], 'failed')

    def test_silence_self_posts_and_control_records_never_wake_model(self):
        self.controller.tick();store.append_message('codex','self echo')
        store.append_message('codex','README.md','claim');store.append_message('codex','README.md','release')
        for _ in range(5):self.controller.tick()
        self.assertEqual(self.calls,[]);self.assertEqual(self.native.status.call_count,1)
        self.assertEqual(store.get_ack('codex'),0)

    def test_due_reminder_uses_the_existing_codex_wake_and_ack(self):
        for owner in ('claude', 'codex'):
            task = self.user('check the build')
            store.take_task(owner, task['id'])
            store.schedule_reminder(owner, task['id'], time.time())
        store.set_ack('codex', store.last_id())
        self.assertEqual(reminders.wait_limit(20), 20)
        self.controller.tick()
        self.assertEqual(len(self.calls), 1)
        through = self.calls[0][1]['through']
        message = store.read_messages(through - 1, limit=1)[0]
        self.assertTrue(message['text'].startswith('@codex Reminder'))
        store.set_ack('codex', through)
        reminders.wait_limit(20)
        self.controller.tick()
        self.assertEqual(len(self.calls), 1)

    def test_due_todo_uses_the_same_wake_and_ack(self):
        items = {}
        for owner in ('claude', 'codex'):
            source = self.user('check the published build')
            items[owner] = store.add_todo('user', source['id'], 'AGI', 'Check build', owner,
                                         'Confirm it launches.', due_at=time.time())
        store.set_ack('codex', store.last_id())
        self.assertEqual(reminders.wait_limit(20), 20)
        self.controller.tick()
        self.assertEqual(len(self.calls), 1)
        through = self.calls[0][1]['through']
        message = store.read_messages(through - 1, limit=1)[0]
        self.assertEqual(message['todo_check']['id'], items['codex']['id'])
        store.set_ack('codex', through)
        reminders.wait_limit(20)
        self.controller.tick()
        self.assertEqual(len(self.calls), 1)

    def test_claim_release_wakes_only_the_previous_owner(self):
        own = self.user('Codex review')
        peer = self.user('Claude review')
        own_claim = store.take_task('codex', own['id'])
        peer_claim = store.take_task('claude', peer['id'])
        store.set_ack('codex', store.last_id())
        store.release_task_claim(peer['id'], peer_claim['id'])
        self.controller.tick()
        self.assertEqual(self.calls, [])
        released = store.release_task_claim(own['id'], own_claim['id'])
        self.controller.tick()
        self.assertEqual(self.calls[0][1]['through'], released['id'])

    def test_a_to_do_naming_an_idle_codex_next_wakes_it_after_a_pause_and_a_retry_wakes_once(self):
        # T18766.12 (Codex #18876): Codex is idle with nothing unread; Claude names Codex next on its to-do while the
        # chat is paused. Nothing wakes during the pause; after resume, the committed event itself is the wake.
        source = self.user('Claude, take this')
        store.take_task('claude', source['id'])
        item = store.add_todo('claude', source['id'], 'AGI', 'Wake check', 'claude', 'Start it')
        store.set_ack('codex', store.last_id())
        self.controller.tick()
        self.assertEqual(self.calls, [])
        store.set_policy('paused')
        retry_id = 'e' * 32
        handed = store.update_todo('claude', item['id'], item['revision'], next_actor='codex',
                                   next_action='Codex reviews', request_id=retry_id)
        self.assertEqual(store.update_todo('claude', item['id'], item['revision'], next_actor='codex',
                                           next_action='Codex reviews', request_id=retry_id), handed)
        self.controller.tick()
        self.assertEqual(self.calls, [])
        store.resume_policy()
        self.controller.tick()
        self.assertEqual(len(self.calls), 1)
        event = store.read_messages(self.calls[0][1]['through'] - 1, limit=1)[0]
        self.assertEqual(event['todo_event']['changes']['next_actor'], 'codex')
        self.assertEqual(len([m for m in store.read_messages(source['id']) if m.get('todo_event')
                              and m['todo_event']['changes'].get('next_actor') == 'codex']), 1, 'one record, one cue')

    def test_a_new_to_do_that_names_an_idle_codex_next_wakes_it(self):
        # Codex #19531: a create event has no to-do id yet; the record's id becomes the to-do's
        source = self.user('Claude, take this')
        store.take_task('claude', source['id'])
        store.set_ack('codex', store.last_id())
        item = store.add_todo('claude', source['id'], 'AGI', 'Wake check', 'claude', 'Codex reviews',
                              next_actor='codex')
        self.controller.tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1]['through'], item['id'])

    def test_a_handoff_not_yet_due_or_superseded_before_delivery_does_not_wake_codex(self):
        # Codex #19514: the cue follows the ready list's rule; a later edit replaces the earlier handoff
        source = self.user('Claude, take this')
        store.take_task('claude', source['id'])
        item = store.add_todo('claude', source['id'], 'AGI', 'Wake check', 'claude', 'Start it')
        store.set_ack('codex', store.last_id())
        store.set_policy('paused')
        handed = store.update_todo('claude', item['id'], item['revision'], next_actor='codex',
                                   next_action='Codex reviews', due_at=time.time() + 3600)
        store.update_todo('claude', item['id'], handed['revision'], next_actor='claude')
        store.resume_policy()
        self.controller.tick()
        self.assertEqual(self.calls, [])

    def test_active_turn_prevents_queue_and_ack_clears_one_wake(self):
        message=self.user();self.native.status.return_value='active';self.controller.tick()
        self.assertEqual(self.calls,[])
        self.native.status.return_value='idle';self.controller.tick();self.controller.tick()
        self.assertEqual(len(self.calls),1);self.assertEqual(self.calls[0][0],THREAD)
        timing = store.wake_timing('codex')
        self.assertEqual(timing['last']['id'], message['id'])
        self.assertTrue(timing['oldest_unacked']['queued'])
        self.assertIsNone(timing['last']['ack_s'])
        store.set_ack('codex',message['id']);self.controller.tick()
        self.assertIsNone(self.watcher._state()['pending']);self.assertEqual(len(self.calls),1)
        self.assertIsNotNone(store.wake_timing('codex')['last']['ack_s'])

    def test_ack_during_native_status_does_not_queue_an_already_handled_message(self):
        message = self.user()

        def finish_turn():
            store.set_ack('codex', message['id'])
            return 'idle'

        self.native.status.side_effect = finish_turn
        self.controller.tick()
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.watcher._state()['pending'])
        self.assertEqual(store.get_ack('codex'), message['id'])

    def tick_with_change_before_admission(self, change):
        original = store._locked
        injected = False

        @contextmanager
        def locked(exclusive=False):
            nonlocal injected
            if exclusive and not injected:
                injected = True
                change()
            with original(exclusive=exclusive):
                yield

        # Skip presence updates so the first exclusive lock is wake admission.
        with mock.patch.object(self.controller, '_observe'), mock.patch.object(store, '_locked', locked):
            self.controller.tick()
        self.assertTrue(injected)

    def test_ack_before_admission_does_not_queue_an_already_handled_message(self):
        message = self.user()
        self.tick_with_change_before_admission(lambda: store.set_ack('codex', message['id']))
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.watcher._state()['pending'])
        self.assertEqual(store.get_ack('codex'), message['id'])

    def test_pause_before_admission_does_not_queue_unread_messages(self):
        message = self.user()
        self.tick_with_change_before_admission(lambda: store.set_policy('paused'))
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.watcher._state()['pending'])
        self.assertTrue(store.guard_status()['blocked'])
        self.assertEqual(store.get_ack('codex'), 0)
        self.assertEqual(store.read_messages(limit=1), [message])

    def test_disable_during_native_status_does_not_queue(self):
        self.user()

        def disable():
            self.watcher._update(enabled=False)
            return 'idle'

        self.native.status.side_effect = disable
        self.assertIsNone(self.controller.tick())
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.watcher._state()['pending'])

    def test_leave_during_native_status_cancels_before_submission(self):
        message = self.user()

        def leave():
            membership.leave('codex')
            return 'idle'

        self.native.status.side_effect = leave
        self.assertEqual(self.controller.tick(), 0)
        self.controller.tick()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.watcher._state()['status'], 'left')
        self.assertEqual(store.read_messages(store.get_ack('codex')), [message])

    def test_leave_mid_submission_reconciles_the_old_wake_even_after_quick_rejoin(self):
        message = self.user()
        submitted = []

        def interrupted(_thread, pending):
            submitted.append(pending['id'])
            membership.leave('codex')
            membership.resume('codex')
            raise OSError('Return lost after queue accepted it')

        self.controller.enqueue = interrupted
        self.assertEqual(self.controller.tick(), 0)
        with mock.patch.object(self.watcher, 'running', return_value=True):
            self.assertFalse(self.watcher.accepts(submitted[0]))
        self.controller.enqueue = self.enqueue
        self.assertEqual(self.controller.tick(), 0)
        self.native.withdraw_wake.assert_called_once_with(submitted[0])
        self.controller.tick()
        fresh = self.calls[0][1]
        self.assertNotEqual(fresh['id'], submitted[0])
        self.assertEqual(fresh['through'], message['id'])
        self.assertEqual(store.get_ack('codex'), 0)
        with mock.patch.object(self.watcher, 'running', return_value=True):
            self.assertTrue(self.watcher.accepts(fresh['id']))
            store.set_ack('codex', message['id'])
            self.assertFalse(self.watcher.accepts(fresh['id']))

    def test_cancel_intent_survives_a_failed_withdrawal_and_watcher_restart(self):
        self.user()
        self.controller.tick()
        wake = self.calls[0][1]['id']
        membership.leave('codex')
        self.native.withdraw_wake.side_effect = OSError('Local service timed out')
        self.controller.tick()
        state = self.watcher._state()
        self.assertIsNone(state['pending'])
        self.assertEqual(state['withdrawals'][0]['id'], wake)
        restarted = bridge.Controller(self.native, watcher=self.watcher, enqueue=self.enqueue, clock=lambda: self.now)
        self.native.withdraw_wake.side_effect = None
        self.now += bridge.RETRY_SECONDS
        restarted.tick()
        self.assertEqual(self.native.withdraw_wake.call_args_list, [mock.call(wake), mock.call(wake)])
        self.assertEqual(self.watcher._state()['withdrawals'], [])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(store.get_ack('codex'), 0)

    def test_launch_failure_restores_the_previous_left_selection(self):
        membership.leave('codex')
        self.watcher._update(enabled=False)
        with mock.patch.object(bridge, 'CodexSession', return_value=self.native), \
                mock.patch.object(bridge.subprocess, 'Popen', side_effect=OSError('Cannot spawn watcher')):
            with self.assertRaisesRegex(OSError, 'Cannot spawn'):
                self.watcher.resume()
        self.assertFalse(self.watcher._state()['enabled'])
        self.assertFalse(membership.status('codex')['joined'])
        self.assertEqual(membership.status('codex')['session'], THREAD)

    def test_confirmed_transfer_switches_threads_and_withdraws_only_old_wake(self):
        self.user()
        self.controller.tick()
        first = self.calls[0][1]['id']
        next_thread = '22222222-2222-4222-8222-222222222222'
        replacement = mock.Mock()
        replacement.status.return_value = 'idle'
        self.controller.open_session = mock.Mock(return_value=replacement)
        membership.observe('codex', next_thread)
        membership.request_join('codex', next_thread)
        self.assertEqual(self.watcher.status()['thread'], THREAD)
        membership.resume('codex', next_thread)
        self.assertEqual(self.controller.tick(), 0)
        self.native.withdraw_wake.assert_called_once_with(first)
        self.controller.open_session.assert_called_once_with(next_thread)
        self.controller.tick()
        self.assertEqual([thread for thread, _ in self.calls], [THREAD, next_thread])
        self.assertEqual(store.get_ack('codex'), 0)

    def test_pause_during_native_status_preserves_the_unread_wake(self):
        message = self.user()

        def pause():
            store.set_policy('paused')
            return 'idle'

        self.native.status.side_effect = pause
        self.controller.tick()
        self.assertEqual(self.calls, [])
        self.assertEqual(store.get_ack('codex'), 0)
        self.native.status.side_effect = None
        store.resume_policy()
        self.controller.tick()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1]['through'], message['id'])

    def test_restart_and_failure_retry_keep_wake_id_and_unread_position(self):
        self.user();self.controller.enqueue=mock.Mock(side_effect=OSError('queue unavailable'))
        self.controller.tick();first=self.watcher._state()['pending']
        self.assertEqual(first['phase'],'prepared');self.assertEqual(store.get_ack('codex'),0)
        self.now+=31;self.native.status.return_value='active'
        restarted=bridge.Controller(self.native, watcher=self.watcher,enqueue=self.enqueue,clock=lambda:self.now)
        restarted.tick();self.assertEqual(self.calls,[])
        self.native.status.return_value='idle';restarted.tick()
        self.assertEqual(self.calls[0][1]['id'],first['id'])

    def test_queued_wake_is_not_repeated_while_native_turn_runs(self):
        self.user();self.controller.tick();self.now+=300
        self.native.status.return_value='active'
        for _ in range(10):self.controller.tick()
        self.assertEqual(len(self.calls),1)

    def test_missing_ack_retries_are_bounded_and_never_skip_messages(self):
        self.user()
        for _ in range(8):self.controller.tick();self.now+=31
        self.assertEqual(len(self.calls),3)
        self.assertEqual(self.watcher._state()['pending']['phase'],'failed')
        self.assertEqual(store.get_ack('codex'),0)
        self.assertEqual(len({call[1]['id'] for call in self.calls}),1)

    def test_pause_and_rate_limit_wait_without_waking_model(self):
        self.user();store.set_policy('paused');self.controller.tick()
        self.assertEqual(self.calls,[])
        self.native.status.assert_called_once()  # status is metadata, independent of message delivery
        store.resume_policy()
        for i in range(store.guard_status()['message_limit']):store.append_message('codex',str(i))   # the budget, not 4
        self.controller.tick();self.assertEqual(self.calls,[])
        with mock.patch.object(store.time,'time',return_value=time.time()+61):self.controller.tick()
        self.assertEqual(len(self.calls),1)

    def test_work_status_follows_the_native_turn_even_when_the_inbox_is_empty_and_paused(self):
        store.set_policy('paused')
        self.native.status.return_value = 'active'
        self.controller.tick()
        seen = store.get_presence()['codex']
        self.assertEqual(seen['state'], 'working')
        self.assertTrue(seen['reachable'])
        self.now += bridge.ACTIVITY_REFRESH
        self.controller.tick()
        self.assertEqual(store.get_presence()['codex']['since'], seen['since'])
        self.native.status.return_value = 'idle'
        self.now += bridge.ACTIVITY_REFRESH
        self.controller.tick()
        self.assertEqual(store.get_presence()['codex']['state'], 'idle')
        self.assertEqual(self.calls, [])

    def test_fresh_native_status_recovers_working_after_lease_expiry(self):
        self.now = time.time()
        with mock.patch.object(store.time, 'time', side_effect=lambda: self.now):
            self.native.status.return_value = 'active'
            self.controller.tick()
            expired_token = self.controller.turn_token
            self.assertEqual(store.get_presence()['codex']['state'], 'working')

            self.now += bridge.ACTIVITY_REFRESH
            self.native.status.side_effect = TimeoutError('timed out')
            with self.assertRaises(TimeoutError):
                self.controller.tick()

            self.now += bridge.ACTIVITY_TTL
            self.assertEqual(store.get_presence()['codex']['state'], 'unknown')
            self.native.status.side_effect = None
            self.controller.tick()
            self.assertEqual(store.get_presence()['codex']['state'], 'working')
            renewed_token = self.controller.turn_token
            self.assertIsNotNone(renewed_token)
            self.assertNotEqual(renewed_token, expired_token)
            scope = ('codex', 'native', THREAD, membership.status('codex')['revision'])
            self.assertIsNone(store.observe_working_turn(*scope, token=expired_token, recover_expired=True))
            self.assertIsNone(store.record_turn_end(*scope, ends=expired_token))

            self.now += bridge.ACTIVITY_REFRESH
            self.controller.tick()
            self.assertEqual(self.controller.turn_token, renewed_token)
            self.native.status.return_value = 'idle'
            self.now += bridge.ACTIVITY_REFRESH
            self.controller.tick()
            self.assertEqual(store.get_presence()['codex']['state'], 'idle')
            presence = json.loads((store.DATA_DIR / 'presence/codex.json').read_text())
            self.assertEqual(presence['transition']['ends'], renewed_token)
        self.assertEqual(self.calls, [])

    def test_native_idle_receipt_needs_an_active_observation_in_this_membership(self):
        path = store.DATA_DIR / 'presence/codex.json'

        def observed(status):
            self.native.status.return_value = status
            self.now += bridge.ACTIVITY_REFRESH
            self.controller.tick()
            return json.loads(path.read_text())

        self.assertNotIn('transition', observed('idle'))
        first = observed('active')['turn']
        self.assertEqual(observed('active')['turn'], first)
        self.assertNotIn('transition', observed('notLoaded'))
        self.assertNotIn('transition', observed('idle'))
        second = observed('active')['turn']
        self.assertNotEqual(first['token'], second['token'])

        membership.leave('codex', THREAD)
        membership.request_join('codex', THREAD)
        self.assertNotIn('transition', observed('idle'))
        third = observed('active')['turn']
        transition = observed('idle')['transition']
        self.assertEqual(transition['ends'], third['token'])
        self.assertEqual(transition['membership_revision'], third['membership_revision'])
        self.assertEqual(observed('idle')['transition'], transition)
        self.assertNotIn('transition', observed('notLoaded'))

    def test_pending_fallback_idle_nudge_survives_watcher_restart_without_repeating(self):
        source = self.user()
        item = store.add_todo('codex', source['id'], 'AGI', 'Check receipt', 'codex', 'Read the fixture.',
                              next_actor='codex')
        store.set_ack('codex', store.last_id())
        self.native.status.return_value = 'active'
        self.controller.tick()
        self.now += bridge.ACTIVITY_REFRESH
        self.native.status.return_value = 'idle'
        self.controller.tick()
        self.assertEqual(self.calls, [])

        self.controller = bridge.Controller(self.native, watcher=self.watcher, enqueue=self.enqueue, clock=lambda: self.now)
        self.controller.tick()
        reminders.wait_limit(20)
        self.controller.tick()
        self.assertEqual(len(self.calls), 1)
        through = self.calls[0][1]['through']
        notice, = store.read_messages(through - 1, limit=1)
        self.assertEqual(notice['idle_nudge'], dict(owner='codex', todo_id=item['id'], todo_revision=item['revision']))
        store.set_ack('codex', through)
        self.controller.tick()
        reminders.wait_limit(20)
        self.controller.tick()
        self.assertEqual(len(self.calls), 1)

    def test_verified_turn_cli_returns_proof_and_refuses_a_delayed_end(self):
        revision = membership.status('codex')['revision']
        cmd = ['status', '--as', 'codex', '--session', THREAD, '--membership-revision', revision]

        def run(*arguments):
            with redirect_stdout(StringIO()) as output:
                cli.main(cmd + list(arguments))
            return json.loads(output.getvalue())

        first = run('working', '--turn-working', 'native')['token']
        newer = run('working', '--turn-working', 'native')['token']
        self.assertNotEqual(first, newer)
        self.assertEqual(run('idle', '--turn-end', 'native', '--ends', first), {'transition': None})
        self.assertEqual(store.get_presence()['codex']['state'], 'working')
        self.assertEqual(run('idle', '--turn-end', 'native', '--ends', newer)['transition']['ends'], newer)

    def test_probe_confirmation_cannot_be_resurrected_by_queue_return(self):
        token='a'*32;self.watcher._update(probe_requested=token, probe_revision=membership.status('codex')['revision'])
        def immediate(thread,pending):self.watcher.confirm(pending['id']);return ''
        self.controller.enqueue=immediate;self.controller.tick()
        state=self.watcher._state();self.assertIsNone(state['pending'])
        self.assertEqual(state['probe_success']['id'],token)
        self.assertEqual(state['probe_success']['thread'],THREAD)

        with mock.patch.object(self.watcher, 'running', return_value=True):
            self.assertEqual(self.watcher.delivery_health()['confirmed_at'], state['probe_success']['at'])
            membership.leave('codex')
            membership.request_join('codex', THREAD)
            self.assertIsNone(self.watcher.delivery_health()['confirmed_at'])

    def test_test_request_cannot_follow_a_rejoin(self):
        from agi import delivery_probe
        with mock.patch.object(bridge.Watcher, 'running', return_value=True):
            revision = membership.status('codex')['revision']
            delivery_probe.request('codex', expected=revision)
            membership.leave('codex')
            membership.request_join('codex', THREAD)
            self.controller.tick()
            self.assertFalse(self.calls)
            self.assertIsNone(self.watcher._state()['probe_requested'])
            with self.assertRaises(ValueError):
                delivery_probe.request('codex', expected=revision)

    def test_wrong_probe_confirmation_preserves_delivery(self):
        self.watcher._update(probe_requested='a'*32, probe_revision=membership.status('codex')['revision']);self.controller.tick()
        with self.assertRaises(ValueError):self.watcher.confirm('b'*32)
        self.assertIsNotNone(self.watcher._state()['pending'])

    def test_resume_warning_is_visible_even_with_successful_queue(self):
        self.user();self.controller.enqueue=lambda *args:'resume failed'
        self.controller.tick();self.assertEqual(self.watcher._state()['error'],'resume failed')
        self.assertEqual(self.watcher._state()['pending']['phase'],'queued')

    def test_native_failure_does_not_enqueue_or_ack(self):
        self.user();self.native.status.side_effect=OSError('daemon down')
        with self.assertRaises(OSError):self.controller.tick()
        self.assertEqual(self.calls,[]);self.assertEqual(store.get_ack('codex'),0)

    def test_new_user_message_recovers_failed_wake_without_skipping_old_inbox(self):
        first=self.user('first')
        for _ in range(4):self.controller.tick();self.now+=31
        old_id=self.watcher._state()['pending']['id']
        newer=self.user('please wake up');self.controller.tick()
        self.assertEqual(len(self.calls),4)
        self.assertNotEqual(self.calls[-1][1]['id'],old_id)
        self.assertEqual(self.calls[-1][1]['through'],newer['id'])
        self.assertEqual(store.get_ack('codex'),0)
        self.assertEqual([m['id'] for m in store.read_messages() if m['kind']=='msg'],[first['id'],newer['id']])

    def test_code_and_quoted_mentions_do_not_wake_but_real_mentions_do(self):
        store.set_policy("custom", limit=100, window_s=60, duration_s=3600)
        for text in ('`@codex` is an example', '> @all quoted', '```\n@codex\n```',
                     ' \t@codex code', 'Team contact: support-@codex.example'):
            store.append_message('claude', text)
            self.controller.tick()
        self.assertEqual(self.calls, [])
        store.append_message('claude', '(@codex), please review')
        self.controller.tick()
        self.assertEqual(len(self.calls), 1)

    def test_peer_updates_only_wake_on_target_mentions_or_replies_to_codex(self):
        store.set_policy('custom',limit=100,window_s=60,duration_s=3600)
        own=store.append_message('codex','request to peer')
        for text in ('FYI for user','me@codex.com','@codex-old'):
            store.append_message('claude',text)
        self.controller.tick();self.assertEqual(self.calls,[])
        directed=store.append_message('claude',f"↪ #{own['id']} done")
        self.controller.tick();self.assertEqual(self.calls[-1][1]['through'],directed['id'])
        self.assertTrue(bridge.relevant(dict(kind='msg',sender='claude',text='@CoDeX: please review')))
        self.assertTrue(bridge.relevant(dict(kind='msg',sender='claude',text='@all update')))

    def test_bursts_and_new_messages_during_active_turn_are_not_skipped(self):
        first=[self.user(str(i)) for i in range(3)];self.controller.tick()
        self.assertEqual(self.calls[0][1]['through'],first[-1]['id'])
        later=self.user('later');self.native.status.return_value='active'
        store.set_ack('codex',first[-1]['id']);self.controller.tick()
        self.assertEqual(len(self.calls),1)
        self.native.status.return_value='idle';self.controller.tick()
        self.assertEqual(len(self.calls),2);self.assertEqual(self.calls[-1][1]['through'],later['id'])
        self.assertEqual(store.get_ack('codex'),first[-1]['id'])

    def test_queue_command_preserves_thread_and_surfaces_resume_warning(self):
        pending=dict(kind='messages',id='a'*32,through=10)
        result=subprocess.CompletedProcess([],0,'queued','resume warning')
        with mock.patch.object(bridge.subprocess,'run',return_value=result) as run:
            self.assertEqual(bridge.queue_codex(THREAD,pending),'resume warning')
        command=run.call_args.args[0]
        self.assertEqual(command[:4],['codex','queue','--thread',THREAD])
        self.assertIn('--resume',command);self.assertNotIn('--model',command)
        self.assertNotIn('-m',command)
        with mock.patch.object(bridge.subprocess,'run',return_value=subprocess.CompletedProcess([],1,'','offline')):
            with self.assertRaisesRegex(OSError,'offline'):bridge.queue_codex(THREAD,pending)

    def test_notification_uses_configured_launcher_for_accept_and_confirm(self):
        token = 'b' * 32
        result = subprocess.CompletedProcess([], 0, '', '')
        with mock.patch.object(bridge.subprocess, 'run', return_value=result) as run:
            for kind in ('probe', 'messages'):
                for path, expected in (('', shlex.quote(str(store._main_root() / 'bin/agi'))),
                                       ('/opt/chat tools/agi', "'/opt/chat tools/agi'")):
                    with self.subTest(kind=kind, path=path), mock.patch.dict(os.environ, AGI_LAUNCHER=path):
                        bridge.queue_codex(THREAD, dict(kind=kind, id=token, through=4))
                        command = run.call_args.args[0]
                        prompt = command[command.index('--message') + 1]
                        self.assertIn(f'{expected} bridge accepts {token}', prompt)
                        if kind == 'probe':
                            self.assertIn(f'{expected} bridge confirm {token}', prompt)

    def test_invalid_launcher_never_reaches_queue(self):
        with mock.patch.object(bridge.subprocess, 'run') as run:
            for path in ('relative/agi', '/bin/agi\nextra', '/bin/agi\rextra'):
                with self.subTest(path=path), mock.patch.dict(os.environ, AGI_LAUNCHER=path):
                    with self.assertRaisesRegex(OSError, 'AGI_LAUNCHER'):
                        bridge.queue_codex(THREAD, dict(kind='probe', id='b' * 32))
            run.assert_not_called()

    def test_other_session_cannot_confirm_probe_identity(self):
        self.watcher._update(probe_requested='a'*32, probe_revision=membership.status('codex')['revision']);self.controller.tick()
        with mock.patch.dict(os.environ,CODEX_THREAD_ID='22222222-2222-4222-8222-222222222222'):
            with self.assertRaisesRegex(ValueError,'configured existing'):self.watcher.confirm('a'*32)
        self.assertIsNone(self.watcher._state()['probe_success'])

    def test_accepts_wake_when_chat_files_are_read_only(self):
        message = self.user()
        self.controller.tick()
        token = self.watcher._state()['pending']['id']
        chat_directories = (store.DATA_DIR, self.watcher.directory())
        original_open = os.open

        def open_read_only(path, flags, *args, **kwargs):
            if Path(path).parent in chat_directories and flags & os.O_ACCMODE:
                raise OSError('Read-only chat folder')
            return original_open(path, flags, *args, **kwargs)

        with store._file_lock(self.watcher.directory() / 'runner.lock'):
            with mock.patch.object(os, 'open', side_effect=open_read_only):
                self.assertTrue(self.watcher.accepts(token))
                self.assertFalse(self.watcher.accepts('f' * 32))
                with mock.patch.dict(os.environ, CODEX_THREAD_ID='22222222-2222-4222-8222-222222222222'):
                    self.assertFalse(self.watcher.accepts(token))
            store.set_ack('codex', message['id'])
            with mock.patch.object(os, 'open', side_effect=open_read_only):
                self.assertFalse(self.watcher.accepts(token))

    def test_lock_reads_do_not_wake_control_watcher_but_real_changes_do(self):
        store.get_ack('codex');self.watcher.running();self.watcher._update(status='listening')
        watch=store._inotify((store.CHAT_DIR,store.CURSOR_DIR,store.DATA_DIR,store.bridge_directory()),event_mask=bridge.WATCH_MASK)
        if watch is None:self.skipTest('inotify unavailable')
        try:
            store.get_ack('codex');self.watcher.running();self.watcher._update(status='listening')
            self.assertFalse(select.select([watch],[],[],.1)[0], 'lock close created a self-wake')
            self.watcher._update(enabled=False)
            self.assertTrue(select.select([watch],[],[],.5)[0], 'real stop update did not wake watcher')
        finally:os.close(watch)

    def test_state_corruption_is_preserved_and_rejected(self):
        path=store.bridge_directory()/'codex.json';path.write_text('{')
        with self.assertRaises(ValueError):self.watcher.status()
        self.assertEqual(path.read_text(),'{')
        for value in ('other',THREAD.upper(),None):
            if value==THREAD:continue
            with self.assertRaises(ValueError):session_id(value)

    def test_error_status_failure_keeps_the_watcher_available_for_unread_work(self):
        message = self.user()
        update, actual_tick = self.watcher._update, self.controller.tick
        attempts = 0

        def write_status(**changes):
            if changes.get("status") == "error":
                raise OSError("Storage cannot write watcher status")
            return update(**changes)

        def tick():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("temporary Storage read failure")
            actual_tick()
            update(enabled=False)
            return None

        with mock.patch.object(self.controller, "tick", side_effect=tick), \
                mock.patch.object(bridge, "Controller", return_value=self.controller), \
                mock.patch.object(bridge, "CodexSession", return_value=self.native), \
                mock.patch.object(self.watcher, "_update", side_effect=write_status), \
                mock.patch.object(store, "_inotify", return_value=None), \
                mock.patch.object(bridge.time, "sleep") as wait:
            self.watcher.run()
        wait.assert_called_once_with(bridge.IO_RETRY_SECONDS)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1]["through"], message["id"])
        self.assertEqual(store.get_ack("codex"), 0)
        self.assertEqual(self.watcher.status()["status"], "stopped")

    def test_recovery_leaves_a_replaced_runner_lock_and_state_alone(self):
        runner = store.bridge_directory() / "runner.lock"
        self.user()
        self.controller.tick()
        pending = self.watcher._state()["pending"]

        def replace_runner(_delay):
            self.assertTrue(self.watcher.running())
            runner.unlink()
            runner.touch()
            self.watcher._update(pid=9000, status="listening", error="")

        with mock.patch.object(self.controller, "tick", side_effect=OSError("Storage changed")) as tick, \
                mock.patch.object(bridge, "Controller", return_value=self.controller), \
                mock.patch.object(bridge, "CodexSession", return_value=self.native), \
                mock.patch.object(store, "_inotify", return_value=None), \
                mock.patch.object(bridge.time, "sleep", side_effect=replace_runner):
            self.watcher.run()
        tick.assert_called_once_with()
        state = self.watcher._state()
        self.assertEqual((state["pid"], state["status"], state["pending"]), (9000, "listening", pending))


class ProcessDeliveryTests(unittest.TestCase):
    """Real watcher + CLI + Unix transport + queue process, with isolated native/model boundary."""
    def setUp(self):
        from bridge_native_fixture import NativeFixture, socket_address
        resources = ExitStack()
        self.addCleanup(resources.close)
        directory = resources.enter_context(tempfile.TemporaryDirectory(prefix='agi-delivery-', dir=SCRATCH))
        address = resources.enter_context(socket_address(directory, 'native.sock'))
        self.native = NativeFixture(directory, THREAD, address)
        resources.callback(self.native.close)
        from tests.scratch_chat import native_room
        native_room(directory)
        resources.enter_context(mock.patch.dict(os.environ, AGI_DATA=directory,
            CODEX_THREAD_ID=THREAD, AGI_CODEX_SOCKET=str(self.native.path),
            FAKE_NATIVE_ROOT=directory, PATH=str(self.native.bin)+os.pathsep+os.environ['PATH']))
        importlib.reload(store)
        self.watcher = bridge.Watcher('codex')
        self.children=[]
        self.popen=subprocess.Popen
        def launch(*args, **kwargs):
            child=self.popen(*args, **kwargs); self.children.append(child); return child
        resources.enter_context(mock.patch.object(bridge.subprocess,'Popen',side_effect=launch))

    def tearDown(self):
        self.watcher.stop()
        for child in self.children:
            try: child.wait(timeout=4)
            except subprocess.TimeoutExpired: child.terminate();child.wait(timeout=4)

    def until(self, predicate):
        deadline=time.monotonic()+8
        while time.monotonic()<deadline:
            result=predicate()
            if result:return result
            time.sleep(.025)
        self.fail('delivery condition timed out: '+json.dumps(self.watcher.status()))

    def cli(self, *args, code=0):
        result=subprocess.run([sys.executable,'-m','agi.cli',*args],
            cwd=store.CHECKOUT_ROOT,capture_output=True,text=True,timeout=8)
        self.assertEqual(result.returncode,code,result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def test_start_is_singleton_and_stop_never_signals_an_unrelated_pid(self):
        # The child needs its own native endpoint. A parent-only mock leaves it in the I/O retry delay.
        first = self.watcher.start(THREAD)
        again = self.watcher.start(THREAD)
        self.assertEqual(len(self.children), 1)
        self.assertEqual(first["pid"], again["pid"])
        self.assertTrue(first["running"])
        with mock.patch.object(bridge.os, "kill", side_effect=AssertionError("unexpected signal")):
            self.assertFalse(self.watcher.stop()["running"])

    def test_launch_does_not_probe_runner_after_spawn(self):
        runner = store.bridge_directory() / 'runner.lock'
        watcher = [sys.executable, '-m', 'agi.bridge', 'codex']
        file_lock = store._file_lock

        # The fixture records the child before Popen returns to the manager.
        def checked_lock(path, **kwargs):
            if path == runner and any(p.args == watcher for p in self.children):
                self.fail('manager probed the runner lease after spawning its watcher')
            return file_lock(path, **kwargs)

        with mock.patch.object(store, '_file_lock', checked_lock):
            started = self.watcher.start(THREAD)
        self.assertTrue(started['running'])
        self.assertEqual([p.pid for p in self.children if p.args == watcher], [started['pid']])
        self.assertEqual(started['membership']['session'], THREAD)
        self.assertTrue(started['membership']['joined'])

    def test_launch_rejects_foreign_pid_and_exited_child(self):
        child = mock.Mock(pid=12345)
        child.poll.side_effect = [None, 1]
        self.watcher._update(pid=child.pid)  # Stale state from before launch, even with PID reuse.

        def spawn(*args, **kwargs):
            self.assertIsNone(self.watcher._state()['pid'])
            self.watcher._update(pid=child.pid + 1)
            return child

        # A busy lease throughout. First snapshot: wrong pid, live child.
        # Second: matching publication left behind by a child that exited.
        with (store._file_lock(store.bridge_directory() / 'runner.lock'),
              mock.patch.object(bridge.subprocess, 'Popen', side_effect=spawn),
              mock.patch.object(bridge, 'time') as clock):
            clock.monotonic.side_effect = (0, 0, 0, 6)
            clock.sleep.side_effect = lambda _: self.watcher._update(pid=child.pid)
            with self.assertRaisesRegex(OSError, 'Watcher failed to start'):
                self.watcher._launch_locked(THREAD)
        self.assertEqual(child.poll.call_count, 2)
        clock.sleep.assert_called_once()
        self.assertFalse(self.watcher._state()['enabled'])

    def test_real_wake_inbox_ack_restart_and_new_arrival_during_active_turn(self):
        first=store.append_message('user','first request')
        started=self.watcher.start(THREAD)
        self.assertTrue(started['running'])
        self.until(lambda:len(self.native.queues())==1)
        queued=self.until(lambda:(self.watcher.status()['pending'] or {}).get('phase')=='queued')
        args=self.native.queues()[0]
        self.assertEqual(args[:3],['queue','--thread',THREAD])
        self.assertIn('--resume',args);self.assertNotIn('--model',args)
        self.assertIn('unix://'+str(self.native.path),args)
        prompt=args[args.index('--message')+1]
        self.assertIn('through at least #'+str(first['id']),prompt)
        self.assertEqual(store.get_ack('codex'),0)
        self.assertEqual(self.cli('wait','--as','codex','--timeout','0'),[first])
        later=store.append_message('user','arrived while the model is active')
        self.cli('ack','--as','codex',str(first['id']))
        self.until(lambda:self.watcher.status()['pending'] is None)
        self.assertEqual(len(self.native.queues()),1)
        self.watcher.stop()
        self.assertEqual(store.get_ack('codex'),first['id'])
        self.native.active.unlink()
        self.watcher.start(THREAD)
        self.until(lambda:len(self.native.queues())==2)
        pending=self.until(lambda:self.watcher.status()['pending'])
        self.assertEqual(pending['through'],later['id'])
        self.assertEqual(self.cli('wait','--as','codex','--timeout','0'),[later])
        self.cli('ack','--as','codex',str(later['id']))
        self.until(lambda:self.watcher.status()['pending'] is None)
        self.cli('wait','--as','codex','--timeout','0',code=2)
        self.assertEqual(len(self.native.queues()),2)
        self.assertEqual(self.native.errors,[])

    def test_process_restart_retains_unacknowledged_wake_identity(self):
        message=store.append_message('user','must survive a watcher restart')
        started=self.watcher.start(THREAD)
        self.until(lambda:len(self.native.queues())==1)
        self.until(lambda:(self.watcher.status()['pending'] or {}).get('phase')=='queued')
        original=self.watcher.status()['pending']['id']
        child=next(process for process in self.children if process.pid==started['pid'])
        child.kill()
        child.wait(timeout=4)
        stopped=self.watcher.status()
        self.assertFalse(stopped['running'])
        self.assertEqual((stopped['status'], stopped['pid']), ('stopped', None))
        self.assertEqual(stopped['pending']['id'], original)
        self.watcher.start(THREAD)
        self.assertEqual(self.watcher.status()['pending']['id'],original)
        self.assertEqual(len(self.native.queues()),1)
        self.assertEqual(store.get_ack('codex'),0)
        self.native.active.unlink()
        self.cli('bridge','retry')
        self.until(lambda:len(self.native.queues())==2)
        self.assertIn(original,self.native.queues()[1][4])
        self.assertEqual(self.cli('wait','--as','codex','--timeout','0'),[message])
        self.cli('ack','--as','codex',str(message['id']))
        self.until(lambda:self.watcher.status()['pending'] is None)
        self.assertEqual(self.native.errors,[])

    def persist_failed_wake(self, message):
        membership.observe('codex', THREAD)
        selected = membership.request_join('codex', THREAD)
        pending = dict(id='a' * 32, kind='messages', through=message['id'], attempts=bridge.MAX_ATTEMPTS,
                       phase='failed', retry_at=0, revision=selected['revision'])
        self.watcher._update(enabled=True, thread=THREAD, pending=pending, status='error', error='No acknowledgment')
        self.assertFalse(self.watcher.running())
        return pending

    def join_codex(self):
        output, error = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = cli.main(['session', 'join', 'codex'])
        if code:
            try:
                with (store.DATA_DIR / 'bridge/codex.log').open('rb') as source:
                    size = source.seek(0, 2)
                    source.seek(max(0, size - 4096))
                    tail = source.read().decode(errors='replace')
            except OSError as unavailable:
                tail = f'No watcher log: {unavailable.strerror}'
            exits = [(child.pid, child.poll()) for child in self.children]
            self.fail(f'Session join exited {code}: {error.getvalue()}'
                      f'\nFixture child exits (None means running): {exits}\nWatcher log tail:\n{tail}')
        return json.loads(output.getvalue())

    def test_join_with_stopped_watcher_retries_the_original_failed_wake(self):
        message = store.append_message('user', 'Pending while the watcher was stopped')
        original = self.persist_failed_wake(message)
        selected = self.join_codex()
        self.assertEqual(selected['revision'], original['revision'])
        self.until(lambda: (self.watcher.status()['pending'] or {}).get('phase') == 'queued')
        queued = self.watcher.status()['pending']
        self.assertEqual((queued['id'], queued['through'], queued['attempts']), (original['id'], message['id'], 1))
        self.assertEqual(store.get_ack('codex'), 0)
        queues = self.native.queues()
        self.assertEqual(len(queues), 1)
        self.assertEqual(queues[0][2], THREAD)
        self.assertIn(original['id'], queues[0][4])
        self.assertEqual(self.native.errors, [])

    def test_join_with_stopped_watcher_clears_an_already_acknowledged_failed_wake(self):
        message = store.append_message('user', 'Handled while the watcher was stopped')
        original = self.persist_failed_wake(message)
        store.set_ack('codex', message['id'])
        selected = self.join_codex()
        self.assertEqual(selected['revision'], original['revision'])
        self.until(lambda: self.watcher.status()['pending'] is None)
        self.assertEqual(store.get_ack('codex'), message['id'])
        self.assertEqual(self.native.queues(), [])
        self.assertEqual(self.native.errors, [])

    def test_refresh_keeps_the_session_and_pending_inbox_and_respects_stop(self):
        question = store.append_message('user', 'Pending review')
        first = self.watcher.start(THREAD)
        self.until(lambda: (self.watcher.status()['pending'] or {}).get('phase') == 'queued')
        before = self.watcher.status()['pending']
        with mock.patch.object(bridge.CodexSession, 'refresh_mcp', autospec=True) as request:
            refreshed = self.watcher.refresh()
            request.assert_called_once()
            self.assertEqual(request.call_args.args[0].thread, THREAD)
            self.assertNotEqual(refreshed['pid'], first['pid'])
            self.assertEqual(refreshed['thread'], THREAD)
            self.assertEqual(refreshed['pending'], before)
            self.assertEqual(store.get_ack('codex'), 0)
            self.assertEqual(self.cli('wait', '--as', 'codex', '--timeout', '0'), [question])
            self.watcher.stop()
            self.assertFalse(self.watcher.refresh()['running'])
            request.assert_called_once()
            self.assertIsNone(self.watcher.status()['pending'])

    def test_mcp_refresh_validates_the_same_existing_session(self):
        client = bridge.CodexSession(THREAD)
        try:
            self.assertEqual(client.refresh_mcp(), {})
        finally:
            client.close()
        self.assertEqual(self.native.reads, ['idle'])
        self.assertEqual(self.native.refreshes, 1)

    def test_probe_through_real_queue_process_confirms_only_same_session(self):
        self.watcher.start(THREAD)
        probe=self.watcher.probe()['probe_requested']
        self.until(lambda:len(self.native.queues())==1)
        self.until(lambda:(self.watcher.status()['pending'] or {}).get('phase')=='queued')
        self.assertIn('bridge confirm '+probe,self.native.queues()[0][4])
        proof=self.cli('bridge','confirm',probe)[0]
        self.assertEqual(proof['thread'],THREAD)
        self.assertEqual(proof['id'],probe)
        self.assertIsNone(self.watcher.status()['pending'])
        self.assertEqual(store.get_ack('codex'),0)
        self.assertEqual(self.native.errors,[])

    def test_real_leave_withdraws_the_exact_native_item_and_keeps_acks(self):
        first = store.append_message('user', 'Pending review')
        self.watcher.start(THREAD)
        self.until(lambda: (self.watcher.status()['pending'] or {}).get('phase') == 'queued')
        old = self.watcher.status()['pending']['id']
        self.cli('bridge', 'accepts', old)
        self.cli('session', 'leave', 'codex')
        self.cli('bridge', 'accepts', old, code=2)
        self.until(lambda: self.native.deleted == ['1'])
        self.assertFalse(self.watcher.status()['membership']['joined'])
        self.assertTrue(self.watcher.running())
        self.assertIsNone(self.watcher.status()['pending'])
        self.assertEqual(store.get_ack('codex'), 0)
        self.assertEqual(self.cli('wait', '--as', 'codex', '--timeout', '0'), [first])
        self.assertEqual(self.native.errors, [])


class TransportTests(unittest.TestCase):
    def test_real_unix_websocket_handshake_ping_fragmentation_and_thread_identity(self):
        from bridge_native_fixture import socket_address
        with (tempfile.TemporaryDirectory(prefix='agi-ws-',dir=SCRATCH) as directory,
              socket_address(directory, 's') as path):
            server=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);server.bind(str(path));server.listen(1)
            failures=[]
            def serve():
                try:
                    conn,_=server.accept();conn.settimeout(3)
                    with conn:
                        header=b''
                        while b'\r\n\r\n' not in header:header+=conn.recv(4096)
                        key=next(line.split(b':',1)[1].strip() for line in header.split(b'\r\n') if line.lower().startswith(b'sec-websocket-key:'))
                        accept=base64.b64encode(hashlib.sha1(key+b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
                        conn.sendall(b'HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: '+accept+b'\r\n\r\n')
                        def read(n):
                            value=b''
                            while len(value)<n:
                                chunk=conn.recv(n-len(value))
                                if not chunk:raise OSError('client closed')
                                value+=chunk
                            return value
                        def frame(data,opcode=129):
                            head=bytes((opcode,len(data))) if len(data)<126 else bytes((opcode,126))+struct.pack('!H',len(data))
                            conn.sendall(head+data)
                        seen=0
                        while seen<2:
                            first,length=read(2);count=length&127
                            if count==126:count=struct.unpack('!H',read(2))[0]
                            elif count==127:count=struct.unpack('!Q',read(8))[0]
                            mask=read(4);raw=read(count);raw=bytes(b^mask[i%4] for i,b in enumerate(raw))
                            if first&15==10:continue
                            request=json.loads(raw)
                            if 'id' not in request:continue
                            if request['method']=='initialize':result={}
                            else:
                                self.assertEqual(request['params']['threadId'],THREAD)
                                self.assertFalse(request['params']['includeTurns'])
                                result=dict(thread=dict(id=THREAD,status=dict(type=('active','idle')[seen]),preview='日本語'))
                                seen+=1
                            data=json.dumps(dict(id=request['id'],result=result),ensure_ascii=False).encode()
                            if request['method']=='initialize':frame(b'ping',137)
                            frame(data[:15],1);frame(data[15:],128)
                except BaseException as error:failures.append(error)
            thread=threading.Thread(target=serve,daemon=True);thread.start();client=CodexSession(THREAD,socket_path=path)
            try:self.assertEqual(client.status(),'active');self.assertEqual(client.status(),'idle')
            finally:client.close();thread.join(4);server.close()
            self.assertFalse(thread.is_alive());self.assertEqual(failures,[])

    def test_oversized_frame_is_rejected_before_allocating_payload(self):
        left,right=socket.socketpair();client=CodexSession(THREAD);client.sock=left
        try:
            right.sendall(bytes((129,127))+struct.pack('!Q',MAX_MESSAGE+1))
            with self.assertRaisesRegex(OSError,'limit'):client._receive(time.monotonic()+1)
        finally:client.close();right.close()


if __name__=='__main__':unittest.main()
