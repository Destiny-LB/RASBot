import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from concurrent.futures import Future
from tempfile import TemporaryDirectory
import test_development
import test_evolution


class CandidateRecoveryTests(unittest.TestCase):
    setUp = test_development.DevelopmentTests.setUp
    ready = test_development.DevelopmentTests.ready

    def test_preparation_failure_preserves_workspace(self):
        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve')
        with patch('rasbot.precision.development.workspace.prepare', side_effect=OSError('storage unavailable')):
            run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'failed')
        self.assertTrue(Path(run['root']).is_dir())

    def test_late_prompt_result_resumes_polling_without_resending(self):
        run = self.ready()
        self.client.send_prompt.side_effect = RuntimeError('network uncertain')
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_reconnecting')
        count = self.client.send_prompt.call_count
        self.client.prompt_status.return_value = 'running'
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'developing')
        self.assertEqual(self.client.send_prompt.call_count, count)

    def test_configuration_timeout_reuses_session(self):
        run = self.ready()
        self.client.set_model.side_effect = RuntimeError('slow control response')
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_reconnecting')
        count = self.client.open_session.call_count
        self.client.set_model.side_effect = None
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_ready')
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'developing')
        self.assertEqual(self.client.open_session.call_count, count)
        self.assertEqual(run['session_id'], run['development']['session_id'])


class RecoveryBudgetTests(CandidateRecoveryTests):
    def test_late_progress_does_not_replace_delivery_or_prevent_stop(self):
        run = self.evo.tick(self.ready()['id'])
        report = '{"status":"blocked","findings":"incomplete"}'
        self.client.session_context.return_value = [
            {'type': 'user'},
            {'type': 'assistant', 'content': [{'type': 'text', 'text': report}]},
            {'type': 'idle', 'outcome': 'succeeded'},
            {'type': 'assistant', 'content': [{'type': 'text', 'text': 'late progress'}]},
        ]
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_feedback_ready')
        self.assertEqual(run['development']['last_report'], report)
        self.assertEqual(self.evo.cancel(run['id'])['state'], 'cancelled')
        self.client.interrupt_session.assert_not_called()

    def test_lost_reply_retries_close_until_confirmed(self):
        run = self.evo.tick(self.ready()['id'])
        self.client.session_context.return_value = [
            {'type': 'user'}, {'type': 'idle', 'outcome': 'unknown'}, {'type': 'assistant'}]
        self.client.prompt_status.return_value = 'unknown'
        with patch('time.time', return_value=1000):
            self.assertEqual(self.evo.tick(run['id'])['state'], 'development_reconnecting')
        with patch('time.time', return_value=1301):
            self.assertEqual(self.evo.tick(run['id'])['state'], 'cancelling')
        self.client.close_session.side_effect = [TimeoutError('unconfirmed'), None]
        waiting = self.evo.tick(run['id'])
        self.assertEqual(waiting['state'], 'cancelling')
        self.assertEqual(waiting['last_error'], 'unconfirmed')
        self.assertTrue(self.evo.get(run['id'])['development_cancel_pending'])
        self.assertEqual(self.evo.tick(run['id'])['state'], 'failed')
        self.assertEqual(self.client.close_session.call_count, 2)
        self.client.send_prompt.assert_called_once()

    def test_pending_prompt_waits_for_terminal_reply(self):
        run = self.evo.tick(self.ready()['id'])
        self.client.observe_turn.return_value = ('pending', [])
        self.assertEqual(self.evo.cancel(run['id'])['state'], 'cancelling')
        self.client.interrupt_session.assert_called_once_with(run['session_id'])
        self.client.observe_turn.return_value = ('interrupted', [])
        self.assertEqual(self.evo.tick(run['id'])['state'], 'cancelled')
        self.client.close_session.assert_not_called()

    def test_unknown_request_expires_and_unknown_idle_does_not_confirm_stop(self):
        run = self.evo.tick(self.ready()['id'])
        self.client.session_context.return_value = [{'type':'idle','outcome':'unknown'}]
        self.client.prompt_status.return_value = 'unknown'
        with patch('time.time', return_value=1000):
            run = self.evo.tick(run['id'])
        count = self.client.send_prompt.call_count
        with patch('time.time', return_value=1301):
            run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'cancelling')
        self.assertEqual(run['stop_outcome'], 'failed')
        self.assertEqual(self.client.send_prompt.call_count, count)
        self.client.session_context.return_value = [{'type':'idle','outcome':'interrupted'}]
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'failed')

    def test_recovery_backoff_does_not_resubmit(self):
        run = self.evo.tick(self.ready()['id'])
        self.client.session_context.side_effect = ConnectionError('offline')
        sends = self.client.send_prompt.call_count
        stamp = 1000
        for delay in (0, 2, 5, 10, 15, 15):
            with patch('time.time', return_value=stamp):
                run = self.evo.tick(run['id'])
            self.assertEqual(run['connection_recovery']['next_attempt'], stamp + delay)
            if delay:
                count = self.client.session_context.call_count
                with patch('time.time', return_value=stamp + delay - 1):
                    self.evo.tick(run['id'])
                self.assertEqual(self.client.session_context.call_count, count)
            stamp += delay
        self.assertEqual(self.client.send_prompt.call_count, sends)
        self.client.session_context.side_effect = None
        self.client.session_context.return_value = [{'type':'user'}]
        with patch('time.time', return_value=stamp):
            run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'developing')
        self.assertNotIn('connection_recovery', run)

    def test_model_silence_does_not_start_recovery(self):
        run = self.evo.tick(self.ready()['id'])
        self.client.session_context.return_value = [{'type':'user'}]
        with patch('time.time', return_value=9999999999):
            run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'developing')
        self.assertNotIn('connection_recovery', run)


class TransportRecoveryTests(unittest.TestCase):
    def test_control_waits_distinguish_session_setup_from_light_requests(self):
        from rasbot.engines.acp_transport import Transport
        transport = Transport.__new__(Transport)
        for method, seconds in [('initialize', 15), ('session/new', 15),
                                ('session/load', 15), ('session/resume', 15),
                                ('session/set_config_option', 5), ('session/close', 5)]:
            with self.subTest(method=method):
                future = Mock()
                transport.submit = Mock(return_value=future)
                transport.call(method, {})
                future.result.assert_called_once_with(timeout=seconds)

    def test_control_timeout_keeps_original_future(self):
        from rasbot.engines.acp_transport import Transport, RequestUnconfirmed
        transport = Transport.__new__(Transport)
        transport.session_timeout = .001
        future = Future()
        transport.submit = Mock(return_value=future)
        with self.assertRaises(RequestUnconfirmed) as raised:
            transport.call('session/new', {})
        self.assertIs(raised.exception.future, future)
        future.set_result({'sessionId':'late'})
        self.assertEqual(future.result()['sessionId'], 'late')
        transport.submit.assert_called_once()

    def test_late_session_response_is_recovered_without_new_request(self):
        from rasbot.engines.opencode import OpenCodeClient
        from rasbot.engines.acp_transport import RequestUnconfirmed
        with TemporaryDirectory() as folder:
            root = Path(folder)
            client = OpenCodeClient(root)
            transport = client.transport = Mock()
            transport.process.poll.return_value = None
            future = Future()
            transport.call.side_effect = RequestUnconfirmed('session/new', future)
            with self.assertRaises(RequestUnconfirmed): client.open_session(folder)
            future.set_result({'sessionId':'late'})
            self.assertEqual(client.recover_session(folder, []), 'late')
            transport.call.assert_called_once()
            self.assertIsNone(client.recover_session(folder, ['late']))
