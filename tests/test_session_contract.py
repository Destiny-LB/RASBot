"""Shared ACP session behavior and adapter-specific session configuration."""
from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from rasbot.engines.claude import ClaudeClient
from rasbot.engines.codex import CodexClient


class SessionContractTests(unittest.TestCase):
    def test_resume_marks_only_an_unanswered_prompt_as_unknown(self):
        with TemporaryDirectory() as directory:
            client = CodexClient(Path(directory))
            transport = client.transport = Mock()
            transport.process.poll.return_value = None
            transport.call.return_value = {'sessionId': 's'}
            sid = client.open_session(directory)
            client.journal(sid, 'user', {'text': 'first'})
            client.journal(sid, 'idle', {'outcome': 'succeeded'})
            client.journal(sid, 'user', {'text': 'second'})
            for _ in range(2):
                client.active.clear()
                client.resume(sid)
            messages = client.context(sid)
            self.assertEqual([m['type'] for m in messages], ['user', 'idle', 'user', 'gap', 'idle'])
            self.assertEqual(messages[-1]['outcome'], 'unknown')
            transport.submit.assert_not_called()

    def test_transcript_and_turn_outcome(self):
        for reason, outcome in [('end_turn', 'succeeded'), ('cancelled', 'interrupted'),
                                ('max_tokens', 'failed')]:
            with self.subTest(reason=reason), TemporaryDirectory() as directory:
                root = Path(directory)
                self.check_turn(CodexClient(root), root, reason, outcome)

    def test_claude_sets_and_confirms_mode_on_create_and_resume(self):
        with TemporaryDirectory() as directory:
            client = ClaudeClient(Path(directory))
            t = client.transport = Mock()
            t.process.poll.return_value = None
            default = {'configOptions':[{'id':'mode','currentValue':'default'}]}
            t.call.side_effect = [{'sessionId':'s'}, default, {}, default]
            self.assertEqual(client.open_session(directory), 's')
            client.active.clear()
            client.resume('s')
            expected = {'sessionId':'s','configId':'mode','value':'default'}
            for index in (1,3):
                self.assertEqual(t.call.call_args_list[index].args, ('session/set_config_option',expected))
            self.assertEqual(client.context('s'), [])

    def test_claude_closes_unconfirmed_session_before_sending(self):
        with TemporaryDirectory() as directory:
            client = ClaudeClient(Path(directory))
            t = client.transport = Mock()
            t.process.poll.return_value = None
            t.call.side_effect = [{'sessionId':'s'}, {'configOptions':[]}, {}]
            with self.assertRaisesRegex(RuntimeError,'未确认'):
                client.open_session(directory)
            t.call.assert_called_with('session/close', {'sessionId':'s'})
            self.assertTrue(client.session('s')[1])
            t.submit.assert_not_called()

    def check_turn(self, acp, root, reason, outcome):
        transport = Mock()
        acp.transport = transport
        transport.process.poll.return_value = None
        transport.call.return_value = {'sessionId':'sid', 'configOptions':[{'id':'mode','currentValue':'default'}]}
        turn = Future()
        transport.submit.return_value = turn
        sid = acp.open_session(root)
        acp.send_prompt(sid, 'inspect')
        updates = [
            {'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'res'}},
            {'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'ult'}},
            {'sessionUpdate':'tool_call','toolCallId':'1','title':'shell','status':'in_progress'},
            {'sessionUpdate':'tool_call_update','toolCallId':'1','status':'completed'},
        ]
        for update in updates:
            acp.notification(transport, {'method':'session/update',
                             'params':{'sessionId':sid, 'update':update}})
        acp.notification(transport, {'method':'session/request_permission', 'id':7,
            'params':{'sessionId':sid, 'toolCall':{'toolCallId':'1'},
                      'options':[{'kind':'allow_once','optionId':'yes'}]}})
        with self.subTest(engine=acp.engine_id, phase='running'):
            context = acp.session_context(sid)
            self.assertEqual([m['type'] for m in context], ['user','assistant'])
            self.assertEqual(context[0]['text'], 'inspect')
            self.assertEqual(context[0]['metadata']['sessionMode'], 'default')
            text, tool = context[1]['content']
            self.assertEqual(tool['state']['permissions'], [
                {'toolCallId':'1','requestId':7,'outcome':'selected','optionId':'yes'}])
            self.assertEqual((text['type'], text['text']), ('text', 'result'))
            self.assertEqual((tool['type'], tool['name'], tool['state']['status']),
                             ('tool','shell','completed'))

        turn.set_result({'stopReason':reason, 'usage':{'totalTokens':12}})
        with self.subTest(engine=acp.engine_id, phase='finished'):
            context = acp.session_context(sid)
            self.assertEqual(context[-2]['tokens'], {'totalTokens':12})
            last = context[-1]
            self.assertEqual((last['type'], last['outcome']), ('idle', outcome))


class ReadOnlyPolicyTests(unittest.TestCase):
    def test_policy_survives_restart_and_rejects_write_or_unknown_paths(self):
        from rasbot.engines.acp_client import AcpClient
        class Client(AcpClient):
            engine_id = 'test-readonly'
        with TemporaryDirectory() as folder:
            root = Path(folder)
            client = Client(root, root)
            client.set_tool_policy('restricted-session', {'mode':'read_only','roots':[str(root)]})
            restarted = Client(root, root)
            read = {'kind':'read','locations':[{'path':str(root/'evidence.json')}]}
            self.assertTrue(restarted.tool_permitted('restricted-session', read))
            self.assertFalse(restarted.tool_permitted('restricted-session', dict(read, kind='execute')))
            self.assertFalse(restarted.tool_permitted('restricted-session', {'kind':'read'}))
            self.assertFalse(restarted.tool_permitted('restricted-session', {'kind':'read','locations':[{'path':str(root.parent/'secret')}]}))
            self.assertTrue(restarted.tool_permitted('ordinary-task', {'kind':'execute'}))
            restarted.set_tool_policy('restricted-session', None)
            self.assertTrue(Client(root, root).tool_permitted('restricted-session', {'kind':'execute'}))
