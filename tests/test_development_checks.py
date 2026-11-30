import json
import unittest
from pathlib import Path
from unittest.mock import patch
import test_development
from rasbot.development_checks import check


class GateTests(unittest.TestCase):
    setUp = test_development.DevelopmentTests.setUp
    ready = test_development.DevelopmentTests.ready
    idle = test_development.DevelopmentTests.idle

    def test_targeted_check_can_freeze_without_generation_artifacts(self):
        run = self.evo.tick(self.ready()['id'])
        dev = run['development']
        (Path(dev['package'])/'scripts/generation/helper.py').write_text('print(2)')
        self.idle()
        with patch.object(self.runtime.registry.get('precision'), 'validate') as validate:
            run = self.evo.tick(run['id'])
        validate.assert_not_called()
        self.assertEqual(run['state'], 'native_cell')
        self.assertIn('candidate', run)
        self.assertFalse(run['development']['check']['generation_requested'])
        self.assertTrue(run['development']['check']['passed'])
        self.assertTrue(Path(run['development']['episodes'][-1]['context_artifact']).is_file())

    def test_requested_generation_check_requires_artifacts(self):
        run = self.evo.tick(self.ready()['id'])
        self.idle()
        (Path(run['development']['root'])/'check-generation').touch()
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_ready')
        self.assertNotIn('candidate', run)
        result = run['development']['check']
        self.assertTrue(result['generation_requested'])
        self.assertIn('missing', result['validation']['reason'])
        self.assertFalse(json.loads(Path(result['artifact']).read_text(encoding='utf8'))['passed'])

    def test_checker_failure_is_not_success(self):
        run = self.ready()
        (Path(run['development']['root'])/'check-generation').touch()
        with patch.object(self.runtime.registry.get('precision'), 'validate', side_effect=TimeoutError('test timeout')):
            result = check(self.runtime, 'precision', run['development'], 10)
        self.assertFalse(result['passed'])
        self.assertIn('TimeoutError', result['error'])

    def test_reference_does_not_expose_all_task_paths(self):
        run = self.evo.tick(self.ready()['id'])
        root = Path(run['development']['reference'])
        self.assertFalse((root / 'tasks').exists())
        prompt = (Path(run['development']['root']) / 'instructions.md').read_text(encoding='utf-8')
        self.assertIn('REPO_ROOT=' + str(root), prompt)
        self.assertNotIn('Execute Step 1', prompt)
