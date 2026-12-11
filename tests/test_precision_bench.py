import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from rasbot.precision.benchmark.catalog import SCHEMA
from rasbot.precision.benchmark import observations as bench
from rasbot.precision.benchmark import capability, scoring
from rasbot.precision.promotion import decide
from rasbot.precision.evaluation import protocol
from rasbot.precision.evaluation.submitted_input import read_at_submission


def evaluate_evolution_task(trials, independent_slugs):
    tasks = [dict(slug=slug, kind='independent', mandatory=False, semantic_points=[dict(id='positive',sign='positive',input_name='input')]) for slug in independent_slugs]
    plan = dict(schema=SCHEMA, tasks=tasks)
    return decide(protocol.score(dict(trials=trials, benchmark=plan)))


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def trial(self, role, op, values, flags=()):
        folder = self.root / role / op
        report = folder / "03_report/analysis.json"
        suite = folder / "evaluation/executed-suite.json"
        report.parent.mkdir(parents=True)
        suite.parent.mkdir(parents=True)
        report.write_text(json.dumps({"s3_analysis":{"failure_groups":[{"case_ids":list(flags)}]}}))
        rows = [dict(id=i, aclnn_name=op, inputs=[dict(name="input", type="tensor", dtype="fp32", shape=[1],
                     range_values=[x,x])]) for i,x in enumerate(values)]
        suite.write_text(json.dumps({"job": rows}))
        submitted = folder / "01_generate/submission/test_suite.json"
        submitted.parent.mkdir(parents=True)
        submitted.write_text(json.dumps(rows))
        (suite.parent / "receipt-job.json").write_text(json.dumps({"status": "completed"}))
        self.write_log(suite, [True] * len(rows))
        return dict(jobs=["job"], slug="ops-aclnn"+op, role=role, report_path=str(report), verified_input=str(suite),
                    shared_inputs_sha256="shared")

    @staticmethod
    def write_log(suite, outcomes):
        Path(suite).with_name("log-job.txt").write_text("".join(
            f"| id_{i} |\n| cpu_ref | test | {value} |\n" for i, value in enumerate(outcomes)))

    def test_missing_verified_input_is_inconclusive_even_with_workspace_suite(self):
        base = self.trial("baseline", "Add", [1])
        candidate = self.trial("candidate", "Add", [1])
        suite = Path(candidate.pop("verified_input"))
        workspace_suite = suite.parents[1] / "02_atk_run/atk_input/test_suite.atk.json"
        workspace_suite.parent.mkdir(parents=True)
        suite.rename(workspace_suite)
        decision = evaluate_evolution_task([base, candidate], [base["slug"]])
        self.assertEqual(decision["state"], "inconclusive")
        self.assertEqual(decision["evidence_failure"]["role"], "candidate")

    def test_missing_case_or_different_shared_inputs_is_inconclusive(self):
        base = self.trial("baseline", "Add", [1, 2])
        candidate = self.trial("candidate", "Add", [1, 2])
        independent_slugs = [base["slug"]]
        self.write_log(candidate["verified_input"], [True])
        decision = evaluate_evolution_task([base, candidate], independent_slugs)
        self.assertEqual(decision["state"], "inconclusive")
        self.assertIn("missing", decision["reason"])
        self.write_log(candidate["verified_input"], [True, True])
        candidate["shared_inputs_sha256"] = "different"
        decision = evaluate_evolution_task([base, candidate], independent_slugs)
        self.assertEqual(decision["state"], "inconclusive")
        self.assertIn("共享", decision["reason"])

    def test_alert_mismatch_identifies_missed_and_spurious_cases(self):
        trial = self.trial("candidate", "Expm1", [1,1], flags=[1])
        self.write_log(trial["verified_input"], [False, True])
        score = bench.measure("Expm1",trial)
        self.assertEqual(score["agreement"],0)
        self.assertEqual(score["failed"] - score["flags"], {0})
        self.assertEqual(score["flags"] - score["failed"], {1})

    def test_retry_coverage_requires_same_case_input_order_and_comparison(self):
        trial = self.trial("candidate", "Add", [7, 8], flags=[1])
        suite = Path(trial['verified_input'])
        rows = json.loads(suite.read_bytes())['job']
        report = Path(trial['report_path'])
        data = json.loads(report.read_bytes())
        data.update(verdict=dict(status='fault'), atk_observed=dict(accuracy_unavailable=0, execution_error=0))
        report.write_text(json.dumps(data))
        trial.update(jobs=['job', 'first'], suite_jobs={j: dict(submission_verified=True) for j in ('job', 'first')})
        suite.with_name('receipt-first.json').write_text(json.dumps(dict(status='failed', finished_at='2026-01-01T01:00:00')))
        suite.with_name('receipt-job.json').write_text(json.dumps(dict(status='completed', started_at='2026-01-01T02:00:00')))
        first_log = suite.with_name('log-first.txt')
        original_log = 'case id_0: timeout\ncase id_1: execution_error\n'
        first_log.write_text(original_log)
        suite.write_text(json.dumps(dict(first=rows, job=rows)))
        self.write_log(suite, [True, False])
        def judge():
            return capability.score(bench.measure('Add', trial), dict(mandatory=False,semantic_points=[dict(id='positive',sign='positive',input_name='input')]))
        self.assertEqual(judge()['score'], 100)
        # A previous comparison or an unverified copy cannot clear a later failed job.
        for started, bound in [('2026-01-01T00:30:00', True), ('2026-01-01T02:00:00', False)]:
            suite.with_name('receipt-job.json').write_text(json.dumps(dict(status='completed', started_at=started)))
            trial['suite_jobs']['job']['submission_verified'] = bound
            pending = judge()
            self.assertIsNone(pending['score'])
            self.assertIsNone(pending['components']['completion'])
        trial['suite_jobs']['job']['submission_verified'] = True
        # Only case 1 is retried; case 0 has explicit timeout evidence.
        suite.write_text(json.dumps(dict(first=rows, job=rows[1:])))
        suite.with_name('log-job.txt').write_text('| id_1 |\n| cpu_ref | test | False |\n')
        self.assertEqual(judge()['components']['completion'], 0)
        data['atk_observed']['execution_error'] = 1
        report.write_text(json.dumps(data))
        self.assertEqual(judge()['score'], 100)
        # With no case 0 log, a failed receipt alone cannot establish a timeout.
        first_log.write_text('case id_1: execution_error\n')
        self.assertIsNone(judge()['score'])
        # Reusing ID 1 for another input does not cover the original.
        first_log.write_text(original_log)
        self.assertEqual(judge()['score'], 100)
        suite.write_text(json.dumps(dict(first=rows, job=[dict(rows[0], id=1)])))
        conflicted = judge()
        self.assertIsNone(conflicted['score'])
        self.assertIn('Conflicting ATK specifications for case 1', conflicted['pending'])
        self.assertIn('失败作业 first 用例 1 的重试顺序、输入或比较结果未核实', conflicted['pending'])

    def test_queue_input_changed_after_submission_is_unbound(self):
        suite = self.root / 'batch.json'
        suite.write_bytes(b'[1]')
        submitted = datetime.now()
        self.assertEqual(read_at_submission(self.root, suite.name, (submitted + timedelta(seconds=2)).isoformat()), b'[1]')
        self.assertEqual(read_at_submission(self.root, suite.name, (submitted - timedelta(seconds=2)).isoformat()), b'')
        self.assertEqual(read_at_submission(self.root, 'missing.json', submitted.isoformat()), b'')

    def test_independent_missed_alert_affects_score_without_critical_regression(self):
        base = self.trial('baseline', 'Add', [1, 1], flags=[0])
        candidate = self.trial('candidate', 'Add', [1, 1], flags=[])
        self.write_log(base['verified_input'], [False, True])
        self.write_log(candidate['verified_input'], [False, True])
        plan = dict(schema=SCHEMA, tasks=[dict(slug=base['slug'], mandatory=False, kind='independent', semantic_points=[dict(id='positive',sign='positive',input_name='input')])])
        def card():
            return scoring.evaluate([base, candidate], plan)
        result = card()
        base_arm, candidate_arm = (result['pairs'][0][role] for role in ('baseline', 'candidate'))
        self.assertEqual(base_arm['score'] - candidate_arm['score'], 10)
        self.assertEqual(result['red_lines'], [])
        self.write_log(candidate['verified_input'], [False])
        result = card()
        self.assertIsNone(result['pairs'][0]['candidate']['score'])
        self.assertEqual(result['red_lines'], [])
        report = Path(candidate['report_path'])
        for invalid in ['{}', '{"s3_analysis":{"failure_groups":{}}}', '{']:
            report.write_text(invalid)
            result = card()
            self.assertTrue(result['issues'])
            self.assertEqual(result['red_lines'], [])
        report.unlink()
        self.assertEqual(card()['red_lines'], [])
