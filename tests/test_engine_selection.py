"""Regressions for selecting engines and keeping session history bound to its owner."""
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from rasbot.engines.catalog import ENGINES, EngineSpec
import unittest
from unittest.mock import Mock, patch

from rasbot.core import Store
from rasbot.engines.opencode import OpenCodeClient
from rasbot.engines.dsh import DshClient
from rasbot.precision.hardware.environment import Environment
from rasbot.task_management.sessions import Service
from rasbot.settings import Settings


class EngineSelectionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        discover = patch('rasbot.settings.installed',return_value=['opencode','dsh'])
        self.detect = discover.start()
        self.addCleanup(discover.stop)
        self.settings = Settings(self.store)
        self.engine = SimpleNamespace(client=None)

        self.clients = {}
        for key in ENGINES:
            client = Mock(engine_id=key)
            client.info.return_value = {'version':'1'}
            client.models.return_value = [{'id':'chat', 'providerID':key, 'name':'Chat'}]
            self.clients[key] = client
            self.settings.backends[key] = Mock(start=Mock(return_value=client))
        self.settings.start(self.engine)

    def test_detect_default_only_and_unavailable(self):
        for available, chosen in [([],''),(['dsh'],'dsh'),(['opencode'],'opencode'),(list(ENGINES),'dsh'), (['claude'],'claude'), (['codex'],'codex')]:
            with self.subTest(available=available):
                self.detect.return_value = available
                self.settings.choice_path.unlink(missing_ok=True)
                fresh = Settings(self.store)
                fresh.backends.update(self.settings.backends)
                if chosen:
                    fresh.start(self.engine)
                else:
                    with self.assertRaisesRegex(ValueError, '无可用'):
                        fresh.start(self.engine)
                self.assertEqual(fresh.selected, chosen)
                self.assertEqual({e['id']:e['available'] for e in fresh.public()['engines']},
                                 {key:key in available for key in ENGINES})

    def test_failed_switch_preserves_previous_binding(self):
        self.settings.select(self.engine, 'opencode')
        previous = self.engine.client
        self.clients['dsh'].models.side_effect = RuntimeError('offline')
        with self.assertRaisesRegex(ValueError,'不可用'):
            self.settings.select(self.engine,'dsh')
        self.assertIs(self.engine.client, previous)
        self.assertEqual(self.settings.choice_path.read_text(), 'opencode')
        self.assertNotIn('dsh', self.settings.catalogs)
        self.clients['dsh'].models.reset_mock(side_effect=True)
        with self.assertRaisesRegex(ValueError,'不可用'):
            self.settings.select(self.engine,'dsh')
        self.clients['dsh'].models.assert_not_called()
        self.settings.public(refresh=True)
        self.assertTrue(self.settings.select(self.engine,'dsh')['connected'])

    def test_start_probes_models_and_falls_back_only_when_idle(self):
        self.settings.select(self.engine, 'opencode')
        self.settings.start(self.engine)
        self.assertEqual(self.settings.selected, 'opencode')
        self.clients['opencode'].models.return_value = []
        self.settings.start(self.engine)
        self.assertEqual(self.settings.selected, 'dsh')
        engines = self.settings.public()['engines']
        self.assertEqual([(e['id'], e['available']) for e in engines],
                         [('dsh', True), ('opencode', False), ('claude', False), ('codex', False)])
        self.store.create('demo','running',self.store.version({'name':'test'}))
        self.clients['opencode'].models.return_value = [{'id':'chat'}]
        self.clients['dsh'].info.side_effect = RuntimeError('offline')
        with self.assertRaisesRegex(ValueError,'当前任务'):
            self.settings.start(self.engine)
        self.assertEqual(self.settings.selected, 'dsh')

    def test_active_evolution_task_blocks_switch_between_tasks(self):
        with self.store.connect() as c:
            c.execute('CREATE TABLE evolution_runs(id TEXT PRIMARY KEY, body TEXT, created TEXT)')
            c.execute('INSERT INTO evolution_runs VALUES(?,?,?)',
                      ('evolution-task', json.dumps({'agent_id':'precision','state':'planned'}), 'now'))
        with self.assertRaisesRegex(ValueError,'evolution-task'):
            self.settings.select(self.engine,'opencode')
        self.assertEqual(self.settings.selected,'dsh')

    def test_environment_blocks_manual_switch_and_startup_fallback_until_idle(self):
        runtime = SimpleNamespace(store=self.store)
        environment = Environment(runtime, self.engine)
        environment.update(state='configuring')
        # Reconstruct the service as on platform startup, before engine selection.
        environment = Environment(runtime, self.engine)
        settings = Settings(self.store, environment_blockers=[environment.engine_switch_blocker])
        settings.backends.update(self.settings.backends)
        settings.start(self.engine)
        self.assertEqual(settings.selected, 'dsh')
        self.assertIn('正在配置', settings.public()['blocked'])
        for state in ('configuring', 'cancelling', 'smoke'):
            with self.subTest(state=state):
                environment.update(state=state)
                reason = settings.public()['blocked']
                self.assertIn('精度测试环境', reason)
                with self.assertRaisesRegex(ValueError, reason):
                    settings.select(self.engine, 'opencode')
        self.detect.return_value = ['opencode']
        with self.assertRaisesRegex(ValueError, '执行引擎不可用'):
            settings.start(self.engine)
        self.assertEqual(settings.choice_path.read_text(), 'dsh')
        environment.update(state='ready')
        self.assertFalse(settings.public()['blocked'])
        settings.start(self.engine)
        self.assertEqual(settings.selected, 'opencode')

    def test_queued_task_blocks_switch(self):
        self.store.create('demo','test',self.store.version({'name':'test'}))
        with self.assertRaisesRegex(ValueError,'任务'):
            self.settings.select(self.engine,'opencode')

    def test_dsh_automatically_answers_only_owned_open_sessions(self):
        client = DshClient(self.store.root)
        transport = Mock()
        transport.call.return_value = {'sessionId':'owned'}
        with patch.object(client, 'require_connection'):
            client.transport = transport
            client.open_session(self.store.root)
        both = [{'optionId':'deny','kind':'reject_once'},
                {'optionId':'permanent','kind':'allow_always'}, {'optionId':'yes','kind':'allow_once'}]
        for sid, options, expected in [
                ('owned', both, {'outcome':'selected', 'optionId':'yes'}),
                ('owned', both[:2], {'outcome':'selected', 'optionId':'permanent'}),
                ('owned', both[:1], {'outcome':'cancelled'}),
                ('foreign', both, {'outcome':'cancelled'})]:
            client.notification(transport, {'id':0,'method':'session/request_permission',
                                           'params':{'sessionId':sid,'options':options}})
            transport.write.assert_called_with({'id':0,'result':{'outcome':expected}})
        with patch.object(client, 'require_connection'):
            client.close_session('owned')
        client.notification(transport, {'id':1,'method':'session/request_permission',
                                       'params':{'sessionId':'owned','options':both}})
        transport.write.assert_called_with({'id':1,'result':{'outcome':{'outcome':'cancelled'}}})

    def test_cross_engine_panel_reads_journal_without_contacting_engine(self):
        task = self.store.create('demo','test',self.store.version({'name':'test'}))
        dsh = DshClient(self.store.root)
        dsh.journal('sid','user',{'text':'start'})
        dsh.journal('sid','update',{'sessionUpdate':'tool_call','toolCallId':'x','title':'shell','status':'in_progress'})
        dsh.journal('sid','update',{'sessionUpdate':'tool_call_update','toolCallId':'x','status':'completed'})
        dsh.journal('sid','idle',{'outcome':'succeeded'})
        self.store.transition(task,'queued','task_succeeded',{'engine_id':'dsh','engine_url':dsh.url,'session_id':'sid'})
        service=Service(SimpleNamespace(store=self.store),SimpleNamespace(url='opencode:test',engine_id='opencode'))
        panel=service.panel_view(task)
        self.assertFalse(panel['can_send'])
        self.assertFalse(panel['can_interrupt'])
        self.assertEqual(panel['engine_id'],'dsh')
        self.assertEqual(panel['messages'][1]['content'][0]['state']['status'],'completed')
        with self.assertRaises(ValueError):
            service.panel_send(task,'unexpected')

    def test_cross_engine_opencode_journal(self):
        task = self.store.create('demo','test',self.store.version({'name':'test'}))
        client = OpenCodeClient(self.store.root)
        client.journal('sid', 'user', {'text':'hello'})
        self.store.transition(task, 'queued', 'task_succeeded',
                              {'engine_id':'opencode','engine_url':client.url,'session_id':'sid'})
        service=Service(SimpleNamespace(store=self.store),SimpleNamespace(url='dsh:test',engine_id='dsh'))
        self.assertEqual(service.panel_view(task)['messages'][0]['text'],'hello')

    def test_new_backend_uses_registration_for_selection_and_shared_instance_address(self):
        client = SimpleNamespace(engine_id='example', url='opencode:test',
                                 info=lambda: {'version':'1'}, models=lambda:[{'id':'test'}])
        backend = SimpleNamespace(start=lambda:client, client=lambda:client, stop=lambda:None)
        spec = EngineSpec('Example',lambda:True,lambda root:backend,
                          (), 'preferences-example.json', lambda root, sid: [])
        with patch.dict(ENGINES, example=spec):
            self.detect.return_value = ['opencode','example']
            self.settings.public(refresh=True)
            selected = self.settings.select(self.engine,'example')
            self.assertTrue(selected['connected'])
            self.assertEqual(self.settings.label,'Example')
            self.assertIs(self.settings.client_for_session(client.url,'example'),client)
            self.settings.start(self.engine)
            self.assertEqual(self.settings.selected,'example')
            task = self.store.create('demo','test',self.store.version({'name':'test'}))
            self.store.transition(task,'queued','task_succeeded',
                                  {'engine_id':'example','engine_url':client.url,'session_id':'s'})
            other = SimpleNamespace(engine_id='opencode',url=client.url)
            view = Service(SimpleNamespace(store=self.store),other).panel_view(task)
            self.assertFalse(view['can_send'])
            self.assertEqual(view['engine_label'],'Example')
