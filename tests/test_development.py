import json
import unittest
from pathlib import Path
import test_evolution

class DevelopmentTests(unittest.TestCase):
    setUp = test_evolution.EvolutionTests.setUp
    def ready(self):
        run=self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve coverage')
        run.update(state='planned', evidence=[{'task_id':self.task,'slug':'sample'}])
        self.evo.save(run)
        return self.evo.tick(run['id'])
    def report(self, value):
        self.client.session_context.return_value=[{'type':'assistant','content':[{'type':'text','text':json.dumps(value)}]}, {'type':'idle','outcome':'succeeded'}]
    def test_no_old_role_limits_or_placeholder_proposal(self):
        run=self.ready()
        self.assertNotIn('proposal_retries',run['policy'])
        self.assertNotIn('no_progress_limit',run['policy'])
        self.assertNotIn('proposal',run)
        self.assertNotIn('file_evolution',run)
        self.assertNotIn('developer_session_id',run['development'])
        frozen=Path(run['root'])/'evaluator-snapshot/evolution'
        self.assertTrue((frozen/'engine_development.py').is_file())
        self.assertTrue((frozen/'development_workspace.py').is_file())
    def test_blocked_delivery_resumes_same_engine(self):
        run=self.evo.tick(self.ready()['id'])
        self.report({'status':'blocked','findings':'native delegation unavailable'})
        run=self.evo.tick(run['id'])
        self.assertEqual(run['state'],'development_feedback_ready')
        count=self.client.open_session.call_count
        self.evo.tick(run['id'])
        self.assertEqual(self.client.open_session.call_count,count)
        self.assertIn('native delegation unavailable',self.client.send_prompt.call_args.args[1])
    def test_protected_assets_block_delivery(self):
        run=self.evo.tick(self.ready()['id'])
        Path(run['development']['baseline_sources']).write_text('changed')
        self.report({'status':'completed'})
        result=self.evo.tick(run['id'])
        self.assertEqual(result['state'],'development_feedback_ready')
        self.assertNotIn('candidate',result)
    def test_invalid_candidate_cannot_freeze(self):
        run=self.evo.tick(self.ready()['id'])
        (Path(run['development']['package'])/'scripts/generation/helper.py').write_text('def broken(')
        self.report({'status':'completed'})
        self.assertEqual(self.evo.tick(run['id'])['state'],'development_feedback_ready')
    def test_goal_validation(self):
        for goal in ('','  ',None,{},'x'*4001):
            with self.assertRaises(ValueError):
                self.evo.create([self.task],['holdout'],self.model,evolution_goal=goal)

    def test_direct_proposal_switch_removed(self):
        with self.assertRaises(TypeError):
            self.evo.create([self.task],['holdout'],self.model,development=False,evolution_goal='coverage')
