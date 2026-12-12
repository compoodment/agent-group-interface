"""Local MCP transport and CLI-equivalent store behavior; isolated data only."""
import importlib
import io
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = os.environ.get("AGI_SCRATCH")
sys.path.insert(0, str(ROOT))
from agi import codex_mcp, mcp_tools, membership, store


TOOL_NAMES = {"chat_read", "chat_post", "chat_ack", "chat_release_notes", "chat_help", "chat_task",
              "chat_task_evidence", "chat_status", "chat_todo", "chat_lookup"}


class MCPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='agi-mcp-', dir=SCRATCH)
        from tests.scratch_chat import native_room
        native_room(self.temp.name)
        self.env = patch.dict(os.environ, AGI_DATA=self.temp.name)
        self.env.start()
        os.environ.pop("CODEX_THREAD_ID", None)
        importlib.reload(store)
        self.server = codex_mcp.Server('codex', io.StringIO())

    def tearDown(self):
        self.env.stop();self.temp.cleanup()

    def test_client_thread_survives_registration_but_never_overrides_another_binding(self):
        one = "11111111-1111-4111-8111-111111111111"
        two = "22222222-2222-4222-8222-222222222222"
        membership.bind("codex", one)
        with patch.dict(os.environ, CODEX_THREAD_ID=one):
            original = codex_mcp.Server("codex")
            store.configure_agent("editor", "Editor", "green", provider="codex")
            membership.bind("editor", two)
            self.assertEqual(original.call("chat_post", {"text": "still here"})["sender"], "codex")
            with self.assertRaises(ValueError):
                codex_mcp.Server("editor", session=two)
            with self.assertRaises(ValueError):
                codex_mcp.Server("editor")
        with patch.dict(os.environ, CODEX_THREAD_ID=two):
            editor = codex_mcp.Server("editor")
            self.assertEqual(editor.call("chat_post", {"text": "second"})["sender"], "editor")
        membership.bind("editor", "33333333-3333-4333-8333-333333333333")
        self.assertTrue(editor.call_tool("chat_read", {})[1])

    def test_named_servers_refuse_ambiguous_mismatched_and_rebound_sessions(self):
        one = "11111111-1111-4111-8111-111111111111"
        two = "22222222-2222-4222-8222-222222222222"
        store.configure_agent("editor", "Editor", "green", provider="codex")
        membership.bind("editor", one)
        self.assertTrue(self.server.call_tool("chat_read", {})[1])
        with self.assertRaises(ValueError):
            codex_mcp.Server("editor", session=two)
        server = codex_mcp.Server("editor", session=one)
        self.assertEqual(server.call("chat_post", {"text": "reviewed"})["sender"], "editor")
        membership.bind("editor", two)
        error, failed = server.call_tool("chat_ack", {"id": 1})
        self.assertTrue(failed, error)
        self.assertEqual(store.get_ack("editor"), 0)
        with patch("agi.connect.find", return_value="/clients/codex"):
            resume = membership.resume_arguments("editor", session=two)
        self.assertEqual(resume[:4], ["/clients/codex", "resume", two, "-c"])
        self.assertEqual(json.loads(resume[4].split("=", 1)[1]), ["--as", "editor", "--session", two])

    def test_unmarked_choice_hint_is_private_and_skips_recaps_and_code(self):
        store.set_policy("custom", limit=20, window_s=60)
        body = "Which mode?\n- **1a ✱:** Default\n- **1b:** Custom"
        args = dict(text=body, request_id="3" * 32)
        posted = self.server.call("chat_post", args)
        self.assertEqual(posted["decision_hint"]["choices"], ["1a", "1b"])
        self.assertEqual(posted, self.server.call("chat_post", args))
        self.assertNotIn("decision_hint", store.read_messages()[0])
        self.assertEqual(store.list_decisions(), [])
        marked = self.server.call("chat_post", dict(text=body, choices=["1a", "1b"], project="demo"))
        self.assertNotIn("decision_hint", marked)
        for text in ("> 1a first\n> 1b second", "Example:\n1a alpha\n1b beta", "1a chosen, 1b declined",
                     "Recap:\n1a chosen\n1b declined", "```\n" + body + "\n```", "We agreed on 1a and 1b."):
            with self.subTest(text=text):
                self.assertNotIn("decision_hint", self.server.call("chat_post", dict(text=text)))

    def test_pagination_preserves_exact_text_control_records_and_ack(self):
        text = 'héllo\n"quotes"\tand unicode 🟣'
        rows = [store.append_message('user', text), store.append_message('claude','README.md','claim')]
        first = self.server.call('chat_read', {'limit':1})
        self.assertEqual(first['messages'], [[rows[0][k] for k in ('id','sender','kind','text')]])
        self.assertTrue(first['more']);self.assertEqual(first['through'],rows[0]['id'])
        self.assertEqual(store.get_ack('codex'),0)
        self.server.call('chat_ack', {'id':first['through']})
        second = self.server.call('chat_read', {})
        self.assertEqual(second['messages'][0][2], 'claim');self.assertFalse(second['more'])
        self.assertEqual(self.server.call('chat_read',{'after':0})['messages'][0][3],text)
        self.assertEqual(store.get_ack('codex'),rows[0]['id'])
        self.assertEqual(self.server.call('chat_read',{'after':0,'format':'json'})['messages'],rows)

    def test_read_budget_stops_before_a_large_record_and_lookup_reads_it(self):
        first = store.append_message("user", "ok")
        longer = store.append_message("user", "✦" * 25)
        page = self.server.call("chat_read", {"max_chars": 4})
        self.assertEqual(page["through"], first["id"])
        self.assertTrue(page["more"])
        blocked = self.server.call("chat_read", {"after": first["id"], "max_chars": 4})
        self.assertEqual(blocked["through"], first["id"])
        self.assertEqual(blocked["messages"], [])
        self.assertEqual(blocked["oversized"], {"id": longer["id"], "chars": 25})
        found = self.server.call("chat_lookup", {"action": "show", "id": longer["id"]})
        self.assertEqual(found["message"], longer)
        self.assertEqual(store.get_ack("codex"), 0)
        membership.set_delivery_paused("codex", True)
        with self.assertRaisesRegex(ValueError, "delivery is paused"):
            self.server.call("chat_lookup", {"action": "show", "id": longer["id"]})

    def test_structured_reply_receipt_exposes_missed_ids_without_ack(self):
        request = store.append_message("user", "Which option?")
        self.server.call("chat_post", {"text": "I’ll check."})
        other = store.append_message("user", "One more detail.")
        args = dict(text="I checked the details.", reply_to=request["id"], seen_through=request["id"],
                    project="Demo", choices=["1a", "1b"], request_id="3" * 32)
        posted = self.server.call("chat_post", args)
        self.assertEqual(posted["reply_to"], request["id"])
        self.assertEqual(posted["missed"], {"ids": [other["id"]], "more": False})
        self.assertEqual(self.server.call("chat_post", args), posted)
        row = store.read_messages(other["id"])[0]
        self.assertEqual(row["decision_prompt"], {"project": "Demo", "choices": ["1a", "1b"]})
        self.assertNotIn("missed", row)
        self.assertEqual(store.get_ack("codex"), 0)
        with self.assertRaisesRegex(ValueError, "different message"):
            self.server.call("chat_post", {"text": f"↪ #{other['id']} More.", "reply_to": request["id"]})
        with self.assertRaisesRegex(ValueError, "No available message"):
            self.server.call("chat_post", {"text": "Missing.", "reply_to": other["id"] + 20})

    def test_structured_reply_rejects_a_removed_target_but_retry_stays_idempotent(self):
        target = store.append_message("user", "Original")
        reply = dict(text="Reply", reply_to=target["id"], request_id="4" * 32)
        posted = self.server.call("chat_post", reply)
        store.remove_message(target["id"])
        self.assertEqual(self.server.call("chat_post", reply)["id"], posted["id"])
        with self.assertRaisesRegex(ValueError, "No available message"):
            self.server.call("chat_post", dict(reply, request_id="5" * 32))

    def test_bound_identity_can_manage_todos_and_search_its_own_sender(self):
        store.configure_agent("reviewer", "Reviewer", "violet")
        peer = codex_mcp.Server("reviewer", io.StringIO())
        source = store.append_message("user", "Check the fixture.")
        peer.call("chat_post", {"text": "I reviewed the fixture."})
        found = self.server.call("chat_lookup", {"action": "search", "query": "from:reviewer fixture"})
        self.assertEqual([row["sender"] for row in found["messages"]], ["reviewer"])
        fields = dict(source_id=source["id"], project="Demo", title="Fix fixture", next_action="Review the fixture")
        item = peer.call("chat_todo", {"action": "add", "fields": fields})
        self.assertEqual(item["owner"], "reviewer")
        with self.assertRaisesRegex(ValueError, "owned by reviewer"):
            self.server.call("chat_todo", {"action": "update", "id": item["id"], "revision": item["revision"],
                                          "fields": {"title": "Changed"}})
        with self.assertRaisesRegex(ValueError, "Invalid tool arguments"):
            peer.call("chat_todo", {"action": "list", "actor": "codex"})
        updated = peer.call("chat_todo", {"action": "item_add", "id": item["id"], "revision": item["revision"],
                                         "text": "Check the post"})
        self.assertEqual(updated["items"][0]["text"], "Check the post")

    def test_read_keeps_watcher_presence_when_inbox_is_empty(self):
        lease = store.set_presence('codex', 'working', 'Watcher saw an active turn')
        self.assertEqual(self.server.call('chat_read', {})['messages'], [])
        self.assertEqual(store.get_presence()['codex'], lease)

    def test_gemini_uses_the_same_tools_with_its_own_sender_and_cursor(self):
        store.configure_agent("gemini", "Gemini", "violet")
        gemini = codex_mcp.Server('gemini', io.StringIO())
        request = store.append_message('user', '@gemini Please check this example.')
        self.assertTrue(store.routing().addressed_to(request, 'gemini'))
        self.assertFalse(store.routing().addressed_to(request, 'codex'))
        self.assertEqual(gemini.call('chat_read', {'format': 'json'})['messages'], [request])
        gemini.call('chat_task', {'action': 'take', 'id': request['id'], 'doing': 'Checking the example'})
        self.assertEqual(store.list_tasks()[0]['owner'], 'gemini')
        with self.assertRaisesRegex(ValueError, 'Invalid tool arguments'):
            gemini.call('chat_post', {'sender': 'codex', 'text': 'Checked'})
        reply = gemini.call('chat_post', {'text': f'↪ #{request["id"]} Checked the example.'})
        self.assertEqual(reply['sender'], 'gemini')
        gemini.call('chat_ack', {'id': reply['id']})
        self.assertEqual(store.get_ack('gemini'), reply['id'])
        self.assertEqual(store.get_ack('codex'), 0)

    def test_delivery_pause_holds_mcp_inbox_without_advancing_it(self):
        request = store.append_message('user', 'Keep this unread while Codex is paused.')
        membership.set_delivery_paused('codex', True)
        with self.assertRaisesRegex(ValueError, 'delivery is paused'):
            self.server.call('chat_read', {})
        self.assertEqual(store.get_ack('codex'), 0)
        membership.set_delivery_paused('codex', False)
        self.assertEqual(self.server.call('chat_read', {})['through'], request['id'])

    def test_sender_bound_guard_claims_and_tasks_match_store(self):
        request = store.append_message('user','please work')
        self.server.call('chat_task',{'action':'take','id':request['id'],'doing':'Checking the release'})
        self.assertEqual(store.list_tasks()[0]['doing'], 'Checking the release')
        self.server.call('chat_task',{'action':'doing','id':request['id'],'doing':'Verifying the download'})
        self.assertEqual(store.list_tasks()[0]['doing'], 'Verifying the download')
        with self.assertRaises(store.ClaimConflict):store.take_task('claude',request['id'])
        args = dict(action='release', id=request['id'], result='Checked the candidate', check='Manual download check')
        with self.assertRaisesRegex(ValueError, 'requires skills'):
            self.server.call('chat_task', args)
        with self.assertRaisesRegex(ValueError, 'because'):
            self.server.call('chat_task', dict(args, skills='none'))
        with self.assertRaisesRegex(ValueError, 'record the task'):
            self.server.call('chat_post', dict(text=f"task:{request['id']}", kind='release'))
        self.assertEqual(store.list_tasks()[0]['owner'], 'codex')
        proof = dict(args, skills='none, because this is a synthetic download')
        release = self.server.call('chat_task', proof)
        self.assertEqual(self.server.call('chat_task', proof), release)
        self.assertEqual(release['check'], args['check'])
        self.server.call('chat_task', dict(action='take', id=request['id']))
        completion = self.server.call('chat_task', dict(proof, action='done', skills='release-readiness'))
        self.assertTrue(completion['done'])
        self.server.call('chat_post',{'text':'agi','kind':'claim'})
        with self.assertRaises(store.ClaimConflict):store.append_message('claude','agi/ui','claim')
        self.server.call('chat_post',{'text':'agi','kind':'release'})
        for i in range(5):self.assertEqual(self.server.call('chat_post',{'text':str(i)})['sender'],'codex')
        with self.assertRaises(store.GuardBlocked):self.server.call('chat_post',{'text':'over budget'})
        policy = self.server.call('chat_status', {})['policy']
        self.assertTrue(policy['blocked'])
        self.assertEqual((policy['limit'], policy['used']), (5, 5))

    def test_reply_to_another_agents_claim_reports_current_action(self):
        request = store.append_message('user', 'Rename the repositories')
        task_id = request['id']
        store.take_task('claude', task_id, doing='Renaming the GitHub repositories')
        args = dict(text=f'↪ #{task_id} I can verify the links.', request_id='a' * 32)
        posted = self.server.call('chat_post', args)
        self.assertEqual(posted['task_hint'], dict(id=task_id, owner='claude', doing='Renaming the GitHub repositories'))
        self.assertNotIn('task_hint', store.read_messages(posted['id'] - 1, limit=1)[0])
        self.assertEqual(self.server.call('chat_post', args), posted)
        store.set_task_doing('claude', task_id, 'Verifying the old URLs')
        updated = self.server.call('chat_post', args)
        self.assertEqual(updated['id'], posted['id'])
        self.assertEqual(updated['task_hint']['doing'], 'Verifying the old URLs')
        store.release_task('claude', task_id, result='Checked the request',
                           check='Read the fixture', skills='none, because this is a synthetic request')
        self.assertNotIn('task_hint', self.server.call('chat_post', dict(text=f'↪ #{task_id} The links work.')))

    def test_take_can_be_retried_after_an_incoming_handoff_reaches_the_log(self):
        question = store.append_message('claude', 'Ready for review?')['id']
        task = store.append_message('user', f'↪ #{question} Please proceed.')['id']
        store.take_task('claude', task)
        store.release_task('claude', task, handoff_to='codex', result='Ready for review',
                           check='Read the fixture', skills='none, because this is a synthetic request')
        args = dict(action='take', id=task, doing='Checking the fixture')
        sync = store._sync_directory

        def lose_receipt(path):
            if path == store.CHAT_DIR:
                raise OSError('Chat directory sync failed')
            sync(path)

        with patch.object(store, '_sync_directory', side_effect=lose_receipt):
            error, failed = self.server.call_tool('chat_task', args)
        self.assertTrue(failed)
        self.assertIn('Chat directory sync failed', error)
        self.assertEqual(store.task_claim(task)['owner'], 'codex')

        receipt, failed = self.server.call_tool('chat_task', args)
        self.assertFalse(failed, receipt)
        self.assertEqual(json.loads(receipt)[1:], ['codex', 'claim', f'task:{task}'])
        self.assertEqual(store.task_claim(task)['doing'], args['doing'])
        with self.assertRaisesRegex(store.ClaimConflict, 'held by codex'):
            store.take_task('claude', task)

    def test_task_evidence_previews_the_claim_and_leaves_it_active(self):
        task = store.append_message('user', 'Check a synthetic example')
        claim = store.take_task('codex', task['id'])
        evidence = self.server.call('chat_task_evidence', dict(id=task['id']))
        self.assertEqual(evidence, dict(claim_id=claim['id'], skills=[], check=None))
        self.assertEqual(store.task_claim(task['id'])['claim_id'], claim['id'])

    def test_validation_idempotency_and_future_ack(self):
        args={'text':'one message','request_id':'a'*32}
        first=self.server.call('chat_post',args)
        self.assertEqual(self.server.call('chat_post',args),first)
        self.assertEqual(len(store.read_messages()),1)
        for name,args in [('chat_post',{'text':'x','sender':'user'}),('chat_post',{'text':'x','kind':'system'}),
                          ('chat_read',{'limit':True}),('chat_read',{'after':-1}),('chat_ack',{'id':999}),
                          ('chat_task',{'action':'unknown','id':1}),('chat_post',{})]:
            with self.subTest(name=name,args=args),self.assertRaises(ValueError):self.server.call(name,args)
        self.assertEqual(store.get_ack('codex'),0)

    def test_post_refuses_an_unknown_todo_but_warns_about_an_unknown_commit(self):
        with self.assertRaisesRegex(ValueError, 'no to-do T99999'):
            self.server.call('chat_post', {'text': 'Check T99999'})
        self.assertEqual(store.read_messages(), [])
        with patch('agi.citations.unknown_commits', return_value=['fedcba987654']):
            posted = self.server.call('chat_post', {'text': 'Check commit fedcba987654'})
        self.assertIn('fedcba987654', posted['citation_warning'])
        self.assertNotIn('citation_warning', store.read_messages()[0])

    def test_citation_check_preserves_an_earlier_receipt(self):
        args = {'text': 'Check T99999', 'request_id': 'a' * 32}
        previous = store.append_message('codex', **args)
        retried = self.server.call('chat_post', args)
        self.assertEqual(retried['id'], previous['id'])
        self.assertEqual(len(store.read_messages()), 1)

    def test_future_commitment_is_advice_in_the_post_receipt(self):
        request = store.append_message('user', 'Check the release')
        candidate = f"↪ #{request['id']} Once the gate lands, I’ll check the installed build."
        args = dict(text=candidate, request_id='b' * 32)
        posted = self.server.call('chat_post', args)
        self.assertEqual(posted['todo_hint'], dict(source_id=request['id'], candidate=candidate))
        self.assertEqual(self.server.call('chat_post', args), posted)
        self.assertNotIn('todo_hint', store.read_messages(posted['id'] - 1, limit=1)[0])
        self.assertEqual(store.list_todos(), [])

        posted = self.server.call('chat_post', {'text': "I’ll remove the Mini folder after review."})
        self.assertEqual(posted['todo_hint']['source_id'], posted['id'])
        candidate = "The page is live now. I’ll check the phone layout later."
        posted = self.server.call('chat_post', {'text': candidate})
        self.assertEqual(posted['todo_hint']['candidate'], candidate)

    def test_quotes_current_work_and_proposals_are_not_commitments(self):
        text = "\n".join([
            "> I’ll write the report tomorrow.",
            "```text",
            "I’ll write the report tomorrow.",
            "```",
            "`I’ll write the report tomorrow.`",
            "    I’ll write the report tomorrow.",
            "I’ll check the file now.",
            "I will check the log in this turn.",
            'The message was "The page is live. I’ll check the phone layout later."',
            'The message was “The page is live. I’ll check the phone layout later.”',
            "I would check the package if we agree.",
            "Next: check the package?",
            "I checked the package.",
        ])
        self.assertNotIn('todo_hint', self.server.call('chat_post', {'text': text}))
        user_post = store.append_message('user', "I’ll check it tomorrow.", with_hints=True)
        self.assertNotIn('todo_hint', user_post)

    def test_cli_retry_after_mcp_post_returns_the_original_receipt(self):
        text = 'same message after losing the MCP receipt 🟣\nsecond line'
        request_id = '13' * 16
        original = self.server.call('chat_post', dict(text=text, request_id=request_id))
        retry = subprocess.run([str(ROOT / 'bin/agi'), 'say', '--from', 'codex',
                                '--request-id', request_id, text], capture_output=True,
                               text=True, check=True, timeout=10)
        receipt = json.loads(retry.stdout)
        self.assertEqual(receipt['id'], original['id'])
        self.assertEqual(receipt['text'], text)
        self.assertEqual(store.read_messages(), [receipt])

    def test_protocol_recovers_after_invalid_json_and_unknown_requests(self):
        request=lambda i,m,p={}:json.dumps(dict(jsonrpc='2.0',id=i,method=m,params=p)).encode()+b'\n'
        data=(b'not-json\n'+request(1,'tools/list')+
              request(2,'initialize',{'protocolVersion':'2025-11-25','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}})+
              b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'+request(3,'tools/list')+
              request(4,'tools/call',{'name':'unknown'})+request(5,'tools/call',{'name':'chat_ack','arguments':{'id':999}})+
              request(6,'ping'))
        self.server.serve(io.BytesIO(data))
        replies=[json.loads(line) for line in self.server.output.getvalue().splitlines()]
        self.assertEqual([r.get('error',{}).get('code') for r in replies[:2]],[-32700,-32002])
        self.assertEqual(replies[2]['result']['protocolVersion'],'2025-11-25')
        self.assertEqual({tool['name'] for tool in replies[3]['result']['tools']}, TOOL_NAMES)
        self.assertEqual(replies[4]['error']['code'],-32602)
        self.assertTrue(replies[5]['result']['isError'])
        self.assertEqual(replies[6]['result'],{})
        self.assertEqual(store.get_ack('codex'),0)

    def test_null_arguments_and_unexpected_tool_error_keep_server_alive(self):
        self.server.initialized = True
        request = lambda i: dict(jsonrpc='2.0', id=i, method='tools/call',
                                 params=dict(name='chat_status', arguments=None))
        with patch.object(store, 'get_presence', side_effect=RuntimeError('drive vanished')):
            self.server.handle(request(1))
        self.server.handle(request(2))
        replies = [json.loads(line) for line in self.server.output.getvalue().splitlines()]
        self.assertTrue(replies[0]['result']['isError'])
        self.assertIn('drive vanished', replies[0]['result']['content'][0]['text'])
        self.assertFalse(replies[1]['result']['isError'])

    def test_decoder_failure_rejects_one_frame_and_keeps_connection(self):
        ping = b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
        valid = json.loads(ping)
        with patch.object(mcp_tools.json, 'loads', side_effect=[RecursionError('decoder depth'), valid]):
            self.server.serve(io.BytesIO(b'first frame\n' + ping))
        bad, good = map(json.loads, self.server.output.getvalue().splitlines())
        self.assertEqual(bad['error']['code'], -32700)
        self.assertEqual(good['result'], {})

    def test_tool_error_with_filesystem_bytes_stays_on_utf8_wire(self):
        output = io.BytesIO()
        with io.TextIOWrapper(output, encoding='utf-8') as stream:
            server = codex_mcp.Server('codex', stream)
            server.initialized = True
            filename = os.fsdecode(b'file-\xff')
            with patch.object(store, 'get_presence', side_effect=OSError(filename)):
                server.handle(dict(jsonrpc='2.0', id=1, method='tools/call',
                                   params=dict(name='chat_status')))
            server.handle(dict(jsonrpc='2.0', id=2, method='ping'))
            error, ping = map(json.loads, output.getvalue().splitlines())
        self.assertTrue(error['result']['isError'])
        detail = json.loads(error['result']['content'][0]['text'])
        self.assertIn(b'file-', detail['error'].encode('utf-8'))
        self.assertEqual(ping['result'], {})

    def test_real_stdio_process_only_emits_protocol_and_exits_on_eof(self):
        env=dict(os.environ,PYTHONPATH=str(ROOT),PYTHONDONTWRITEBYTECODE='1')
        proc=subprocess.Popen([sys.executable,'-P','-m','agi.codex_mcp','--as','codex'],cwd=self.temp.name,env=env,
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        def request(ident,method,params):
            proc.stdin.write(json.dumps(dict(jsonrpc='2.0',id=ident,method=method,params=params))+'\n');proc.stdin.flush()
            self.assertTrue(select.select([proc.stdout],[],[],5)[0],'server did not respond')
            reply=json.loads(proc.stdout.readline());self.assertEqual(reply['id'],ident);return reply['result']
        try:
            request(1,'initialize',{'protocolVersion':'2025-11-25','capabilities':{},'clientInfo':{'name':'fixture','version':'1'}})
            self.assertEqual({tool['name'] for tool in request(2,'tools/list',{})['tools']}, TOOL_NAMES)
            result=request(3,'tools/call',{'name':'chat_post','arguments':{'text':'stdio\nexact'}})
            self.assertFalse(result['isError']);self.assertEqual(json.loads(result['content'][0]['text'])['sender'],'codex');self.assertEqual(store.read_messages()[-1]['text'],'stdio\nexact')
            proc.stdin.close();self.assertEqual(proc.wait(5),0)
            self.assertEqual(proc.stdout.read(),'');self.assertEqual(proc.stderr.read(),'')
        finally:
            if proc.poll() is None:proc.kill();proc.wait()
            for pipe in (proc.stdin,proc.stdout,proc.stderr):
                if not pipe.closed:pipe.close()

if __name__=='__main__':unittest.main()
