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

    def test_preparation_timeout_can_retry_in_new_directory(self):
        attempts = []
        def prepare(runtime, slug, target, files, **kwargs):
            attempts.append((target, kwargs))
            if len(attempts) == 1:
                raise subprocess.TimeoutExpired('prepare', kwargs['timeout'])
            workspace = target/'workspace'
            (workspace/'01_generate/src').mkdir(parents=True)
            (workspace/'01_generate/src/kernel.cpp').write_text('protected')
            return str(workspace), {}
        run = self.evo.create([], ['sample','holdout'], self.model, development=True, evolution_goal='Improve diagnostic coverage')
        with patch('rasbot.precision.development.toolchain.prepare', side_effect=prepare):
            run = test_evolution.EvolutionTests.proposal(self, run)
            self.assertEqual(run['state'], 'development_preparation_paused')
            previous = Path(run['development']['root'])
            self.evo.resume(run['id'])
            run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_ready')
        self.assertTrue(previous.exists())
        self.assertNotEqual(run['development']['root'], str(previous))
        self.assertTrue(all(kwargs['timeout']==15 for _,kwargs in attempts))

    def test_late_prompt_result_resumes_polling_without_resending(self):
        run = self.ready()
        self.client.send_prompt.side_effect = RuntimeError('network uncertain')
        with self.assertRaises(RuntimeError): self.evo.tick(run['id'])
        count = self.client.send_prompt.call_count
        self.client.prompt_status.return_value = 'running'
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'developing')
        self.assertEqual(self.client.send_prompt.call_count, count)

    def test_configuration_timeout_reuses_session(self):
        run = self.ready()
        self.client.set_model.side_effect = RuntimeError('slow control response')
        with self.assertRaises(RuntimeError): self.evo.tick(run['id'])
        count = self.client.open_session.call_count
        self.client.set_model.side_effect = None
        self.evo.tick(run['id'])
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'developing')
        self.assertEqual(self.client.open_session.call_count, count)
        self.assertEqual(len(run['development']['episodes']), 1)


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
