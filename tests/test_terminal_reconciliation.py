import unittest
from unittest.mock import patch
import test_evolution


class ReconciliationTests(unittest.TestCase):
    setUp = test_evolution.EvolutionTests.setUp
    create = test_evolution.EvolutionTests.create
    proposal = test_evolution.EvolutionTests.proposal

    def test_closed_round_collects_success_stops_active_and_cancels_queued(self):
        run = self.proposal(self.create())
        for role, slug in [('candidate','sample'), ('baseline','holdout'), ('candidate','holdout')]:
            run['trials'].append(dict(role=role, slug=slug, task_id=self.runtime.create('precision', slug, run[role], evolution_trial=True, experiment_id=run["id"], workflow_model=run["model"])))
        ids = [t['task_id'] for t in run['trials']]
        for identity in ids[:2]:
            self.runtime.store.transition(identity, 'queued', 'engine_running', {})
        run['state'] = 'inconclusive'
        self.evo.save(run)
        self.runtime.store.transition(ids[0], 'engine_running', 'task_succeeded', {})
        from rasbot.precision_workflow import PrecisionWorkflows
        flows = PrecisionWorkflows(self.runtime,self.evo.engine)
        result = self.evo.tick(run['id'])
        self.assertEqual(self.runtime.store.get(ids[1])['state'], 'stopping')
        with patch('rasbot.ordinary_precision.stop_execution', return_value=True) as stop:
            flows.advance_once(flows.detail(ids[1]))
            stop.assert_called_once()
        result = self.evo.tick(run['id'])
        self.assertEqual(result['state'], 'inconclusive')
        self.assertEqual([self.runtime.store.get(i)['state'] for i in ids], ['task_succeeded', 'cancelled', 'cancelled', 'cancelled'])
