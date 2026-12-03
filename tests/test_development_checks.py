import json
import unittest
from pathlib import Path
from unittest.mock import patch
import test_development
from rasbot.precision.development.acceptance import check


class GateTests(unittest.TestCase):
    setUp = test_development.DevelopmentTests.setUp
    ready = test_development.DevelopmentTests.ready
    idle = test_development.DevelopmentTests.idle

    def test_targeted_check_can_freeze_without_generation_artifacts(self):
        run = self.evo.tick(self.ready()['id'])
        dev = run['development']
        (Path(dev['package'])/'scripts/generation/helper.py').write_text('print(2)')
        self.idle()
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_ready')
        run = self.evo.tick(run['id'])
        self.client.session_context.return_value = [
            {'type':'assistant','content':[
                {'type':'tool','name':'shell','state':{'status':'completed'}},
                {'type':'text','text':json.dumps({'passed':True,'findings':'已检查接口与边界'})}]},
            {'type':'idle','outcome':'succeeded'}]
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'native_cell')
        self.assertIn('candidate', run)
        self.assertTrue(run['development']['check']['passed'])
        self.assertTrue(Path(run['development']['episodes'][-1]['context_artifact']).is_file())

    def test_missing_local_resource_is_blocked_not_candidate_defect(self):
        run = self.ready()
        with patch('rasbot.precision.development.acceptance.collect', side_effect=OSError('dependency unavailable')):
            result = check(self.runtime, run['development'], None)
        self.assertFalse(result['passed'])
        self.assertEqual(result['reason'], 'toolchain_evidence_unavailable')

    def test_checker_failure_is_not_success(self):
        run = self.ready()
        with patch('rasbot.precision.development.acceptance.collect', side_effect=ValueError('invalid candidate source')):
            result = check(self.runtime, run['development'], 10)
        self.assertFalse(result['passed'])
        self.assertIn('invalid candidate source', result['error'])
        self.assertFalse(json.loads(Path(result['artifact']).read_text(encoding='utf8'))['passed'])

    def test_reference_does_not_expose_all_task_paths(self):
        run = self.evo.tick(self.ready()['id'])
        root = Path(run['development']['reference'])
        self.assertFalse((root / 'tasks').exists())
        prompt = (Path(run['development']['root']) / 'instructions.md').read_text(encoding='utf-8')
        self.assertIn('REPO_ROOT=' + str(root), prompt)
        self.assertNotIn('Execute Step 1', prompt)
