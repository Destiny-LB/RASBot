import unittest
from unittest.mock import patch
import test_evolution


class ReconciliationTests(unittest.TestCase):
    setUp = test_evolution.EvolutionTests.setUp
    create = test_evolution.EvolutionTests.create
    deliver_candidate = test_evolution.EvolutionTests.deliver_candidate

    def test_closed_evolution_task_collects_success_stops_active_and_cancels_queued(self):
        run = self.deliver_candidate(self.create())
        from rasbot.precision.evaluation.protocol import enqueue
        for _ in range(3):
            enqueue(self.evo, run)
        ids = [t['task_id'] for t in run['trials']]
        for identity in ids[:2]:
            self.runtime.store.transition(identity, 'queued', 'engine_running', {})
        run['state'] = 'inconclusive'
        self.evo.save(run)
        self.runtime.store.transition(ids[0], 'engine_running', 'task_succeeded', {})
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        flows = PrecisionWorkflows(self.runtime,self.evo.engine)
        result = self.evo.tick(run['id'])
        self.assertEqual(self.runtime.store.get(ids[1])['state'], 'stopping')
        with patch('rasbot.precision.execution.driver.stop_execution', return_value=True) as stop:
            flows.advance_once(flows.detail(ids[1]))
            stop.assert_called_once()
        result = self.evo.tick(run['id'])
        self.assertEqual(result['state'], 'inconclusive')
        self.assertEqual([self.runtime.store.get(i)['state'] for i in ids], ['task_succeeded', 'cancelled', 'cancelled', 'cancelled'])
