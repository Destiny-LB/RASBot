from engine_fixture import mock_client
import tempfile
import unittest
from pathlib import Path
from agent_fixture import StubAgent
from rasbot.agents import AgentRegistry
from rasbot.core import Store
from rasbot.runtime import Runtime
from rasbot.evolution.runner import Evolution
from rasbot.evolution.selection import Selection
from rasbot.task_management.sessions import Service


class FixtureAgent(StubAgent):
    id = 'fixture'
    name = 'Test-only reliability adapter'
    execution = True
    evolution = True
    harness_id = 'fixture-harness'
    evaluator_id = 'fixture-evaluator'
    evolution_goal = 'Test registry isolation'
    file_evolution = True
    def initial_version(self, runtime):
        return runtime.store.version({'agent_id':self.id, 'execution_files':{'skill.md':'fixture'}})
    def validate_execution(self, files):
        from rasbot.source_package import validate_files
        return validate_files(files)
    def catalog(self): return ['recovery-a', 'recovery-b']
    def eligible(self, key): return key in self.catalog()
    def assets(self, keys): return []
    def policy(self):
        return {'version': self.evaluator_id}
    def decide(self, trials, slugs, policy):
        valid=all(t['comparable'] for t in trials)
        baseline=sum(t['passed'] for t in trials if t['role']=='baseline')
        candidate=sum(t['passed'] for t in trials if t['role']=='candidate')
        return {'state':('succeeded' if candidate==len(slugs) and candidate>baseline else 'not_qualified') if valid else 'inconclusive','reason':'Explicit fixture-domain evaluator'}
    def evaluate(self, task):
        return {'passed': task['result'].get('fixture_pass', False), 'comparable': task['state'] == 'task_succeeded'}


class AgentTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(root.name)
        self.runtime = Runtime(self.store, Path(root.name) / 'no-precision-repo')
        self.runtime.registry.register(FixtureAgent())

    def test_run_cancellation_checks_domain_and_evolution_task_ownership(self):
        from rasbot.task_management.lifecycle import TaskRunLifecycle

        class FixtureLifecycle(TaskRunLifecycle):
            domain = 'fixture'

        driver = FixtureLifecycle(self.runtime, None)
        def create(domain, trial=False):
            return self.store.create(domain, 'sample', self.store.version({'agent_id': domain}),
                                     workflow_record=lambda identity: {'id': identity, 'evolution_trial': trial})

        other = create('precision')
        with self.assertRaises(ValueError):
            driver.stop(other)
        self.assertEqual(self.store.get(other)['state'], 'queued')
        self.assertEqual(driver.stop(create('fixture'))['state'], 'cancelled')
        trial = create('fixture', True)
        with self.assertRaisesRegex(ValueError, '演进任务'):
            driver.stop(trial)
        self.assertEqual(driver.stop(trial, from_evolution=True)['state'], 'cancelled')

    def test_non_precision_preparation_without_repo_layout(self):
        task = self.runtime.create('fixture', 'recovery-a')
        result = self.runtime.advance(task)
        self.assertEqual(result['state'], 'task_succeeded')
        self.assertEqual(self.runtime.describe(result)['agent_name'], FixtureAgent.name)

    def test_unconnected_agents_rejected_and_cross_agent_version_blocked(self):
        for identity in ('sdc', 'resilience', 'unknown'):
            with self.assertRaises(ValueError): self.runtime.create(identity, 'task')
        with self.assertRaises(ValueError):
            self.runtime.create('fixture', 'recovery-a', self.store.version({'agent_id': 'other'}))
        self.assertNotEqual(self.runtime.adopted('fixture'), self.runtime.adopted('precision'))

    def test_selection_and_evolution_use_adapter_contract(self):
        source = self.runtime.create('fixture', 'recovery-a')
        self.store.transition(source, 'queued', 'task_succeeded', {'session_id': 'fixture-session'})
        selection = Selection(self.runtime, 'fixture').recommend()
        self.assertEqual(selection['source_ids'], [source])
        self.assertEqual(selection['slugs'], ['recovery-a', 'recovery-b'])
        self.assertEqual(selection['agent_id'], 'fixture')
        self.assertEqual(Selection(self.runtime, 'precision').recommend()['source_ids'], [])
        evolution = Evolution(self.runtime, Service(self.runtime, mock_client()))
        run = evolution.create([source], selection['slugs'], {'id': 'test', 'providerID': 'test'}, agent_id='fixture', evolution_goal='Improve diagnostic coverage')
        self.assertEqual(run['agent_id'], 'fixture')
        self.assertEqual(run['harness_id'], 'fixture-harness')
        self.assertEqual(run['policy']['version'], 'fixture-evaluator')
        self.assertFalse(any('no-precision-repo' in p for p in run['assets']))
        snapshot = Path(run['root']) / 'evaluator-snapshot'
        self.assertTrue((snapshot / 'engines/models.py').is_file())
        self.assertFalse((snapshot / 'precision/evaluation/verification.py').exists())

    def test_custom_evaluator_and_adoption_are_not_precision_scoped(self):
        source = self.runtime.create('fixture', 'recovery-a')
        self.store.transition(source, 'queued', 'task_succeeded', {'session_id': 'fixture'})
        evolution = Evolution(self.runtime, Service(self.runtime, mock_client()))
        run = evolution.create([source], ['recovery-a', 'recovery-b'], {'id': 'test', 'providerID': 'test'}, agent_id='fixture', evolution_goal='Improve diagnostic coverage')
        candidate = self.store.version({'agent_id': 'fixture', 'execution_files': {'policy.json': '{}'}}, run['baseline'])
        run.update(candidate=candidate, state='evaluating')
        evolution.save(run)
        run = evolution.tick(run['id'])
        self.assertEqual(len(run['trials']), 4)
        for trial in run['trials']:
            self.store.transition(trial['task_id'], 'queued', 'task_succeeded',
                                  {'fixture_pass': trial['role'] == 'candidate'})
        for _ in range(5): run = evolution.tick(run['id'])
        self.assertEqual(run['state'], 'succeeded')
        self.assertEqual(self.runtime.adopted('fixture'), run['baseline'])
        from rasbot.version_management.adoption import adopt
        adopt(self.runtime, 'fixture', candidate, run['baseline'], run['id'])
        self.assertEqual(self.runtime.adopted('fixture'), candidate)
        self.assertEqual(self.runtime.adopted('precision'), self.runtime.baseline_for('precision'))
        from rasbot.version_management.adoption import rollback
        rollback(self.store, 'fixture', candidate, 1)
        self.assertEqual(self.runtime.adopted('fixture'), run['baseline'])

    def test_invalid_registry_identity_rejected(self):
        agent = FixtureAgent()
        agent.id = '../bad'
        with self.assertRaises(ValueError): AgentRegistry([agent])

    def test_public_evolution_scope_is_an_independent_copy(self):
        agent = self.runtime.registry.get('fixture')
        agent.public_evolution_scope = {'core_files': ['skill.md'], 'auxiliary': {'scripts': ['run.py']}}
        def scope(registry):
            return next(item['evolution_scope'] for item in registry.public() if item['id'] == agent.id)

        result = scope(self.runtime.registry)
        result['core_files'].clear()
        result['auxiliary']['scripts'].append('display-only.py')
        expected = {'core_files': ['skill.md'], 'auxiliary': {'scripts': ['run.py']}}
        self.assertEqual(scope(self.runtime.registry), expected)
        self.assertEqual(scope(AgentRegistry([agent])), expected)
