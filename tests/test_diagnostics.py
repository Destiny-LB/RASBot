import tempfile
import unittest
import json
from pathlib import Path
from rasbot.precision.development.diagnostics import diagnose


class MetaTests(unittest.TestCase):
    def test_diagnostics_have_no_aggregate_score(self):
        report = diagnose({'state':'validation_failed','result':{},'events':[]})
        quality = report['quality']
        self.assertEqual(set(quality), {'metrics', 'measurement_coverage'})
        self.assertIsNone(quality['metrics']['risk_coverage'])
        self.assertEqual(quality['measurement_coverage']['risk_coverage'], 'not_measured')
        self.assertTrue(report['diagnostics'])

    def test_duplicates_are_metric_not_validity_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);p=root/'01_generate/submission';p.mkdir(parents=True)
            (p/'test_suite.json').write_text(json.dumps([{'id':i,'inputs':[{'shape':[1]}]} for i in range(4)]))
            task={'state':'validation_failed','result':{'workspace':tmp,'validation':{'passed':False}},'events':[]}
            report=diagnose(task)
            self.assertEqual(report['quality']['metrics']['diversity'],.25)
            self.assertNotEqual(report['validity']['eligible'],False)
            self.assertFalse(report['promotion_eligible'])
            self.assertEqual(task['state'],'validation_failed')

    def test_missing_suite_is_quality_failure_not_tampering(self):
        r=diagnose({'state':'validation_failed','result':{},'events':[]})
        self.assertEqual(r['quality']['metrics']['valid_rules'],0)
        self.assertIsNone(r['validity']['eligible'])

    def test_missing_trigger_library_reduces_deliverable_completeness(self):
        from rasbot.precision.development.diagnostics import GENERATION_DELIVERABLES
        missing = '01_generate/report/trigger_library.md'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in GENERATION_DELIVERABLES:
                if name != missing:
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('[]' if name.endswith('.json') else 'report')
            report = diagnose({'state': 'task_succeeded', 'result': {'workspace': tmp}})
            expected = (len(GENERATION_DELIVERABLES) - 1) / len(GENERATION_DELIVERABLES)
            self.assertEqual(report['quality']['metrics']['deliverables'], expected)
            self.assertIn({'code': 'missing_deliverable', 'path': missing}, report['diagnostics'])
