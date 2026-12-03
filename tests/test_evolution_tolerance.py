import unittest
import test_evolution


class ToleranceTests(unittest.TestCase):
    setUp = test_evolution.EvolutionTests.setUp
    create = test_evolution.EvolutionTests.create

    def test_two_operators_allocate_four_trials(self):
        r = self.evo.create([], ['sample', 'holdout'], self.model, development=True, evolution_goal='Improve diagnostic coverage')
        self.assertEqual(r['policy']['max_trials'], 4)

    def test_format_repairs_are_bounded_and_keep_original_clock(self):
        r = self.evo.tick(self.create()['id'])
        started = r['started']
        self.client.session_context.return_value = [
            {'type':'assistant','content':[{'type':'text','text':'invalid JSON'}]},
            {'type':'idle','outcome':'succeeded'}]
        for i in range(3):
            r = self.evo.tick(r['id'])
            self.assertEqual(r['started'], started)
            self.assertEqual(r['state'], 'proposing' if i < 2 else 'proposal_paused')
        self.assertEqual(len(r['proposal_errors']), 3)
        self.assertEqual(r['trials'], [])
        resumed = self.evo.resume(r['id'])
        self.assertEqual(resumed['state'], 'proposing')
        self.assertEqual(len(resumed['proposal_error_history']), 3)

    def test_uncertain_repair_request_is_not_replayed(self):
        r = self.evo.tick(self.create()['id'])
        self.client.session_context.return_value = [
            {'type':'assistant','content':[{'type':'text','text':'bad'}]}, {'type':'idle','outcome':'succeeded'}]
        self.client.send_prompt.side_effect = RuntimeError('uncertain')
        with self.assertRaises(RuntimeError): self.evo.tick(r['id'])
        self.assertEqual(self.evo.tick(r['id'])['state'], 'proposal_unknown')
