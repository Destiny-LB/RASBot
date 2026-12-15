import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from rasbot.precision.benchmark.catalog import SCHEMA
from rasbot.precision.benchmark import observations as bench
from rasbot.precision.benchmark import capability, scoring, judgment
from rasbot.precision.promotion import decide
from rasbot.precision.evaluation import protocol
from rasbot.precision.hardware.atk_log_summary import read_at_submission


def stats_match(obs):
    return all(judgment.statistics_checks(obs['counts'], obs['report_totals']).values())


def independent_task(slug):
    return dict(slug=slug, kind='independent', mandatory=False,
                coverage=dict(operator='Abs', primary='input', dtypes=['fp32']),
                semantic_points=[dict(id='positive', sign='positive', input_name='input')])


def evaluate_evolution_task(trials, independent_slugs):
    tasks = [independent_task(slug) for slug in independent_slugs]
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
        suite = folder / "evidence/executed-suite.json"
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

    def review(self, trial, flags=()):
        trial['task_id'] = 'test-' + trial['role']
        path = Path(trial['report_path'])
        data = json.loads(path.read_bytes())
        data['verdict'] = dict(status='fault' if flags else 'pass')
        path.write_text(json.dumps(data))
        _, docs = judgment.sources(trial)
        ref = dict(source='analysis.json', quote='"status": "' + data['verdict']['status'] + '"')
        cases = [dict(source='analysis.json', quote=f'"case_ids": [ {case} ]', id=case,
                      outcome='fault', job='J1') for case in flags]
        part = dict(**ref, reason='grounded')
        answer = dict(conclusion=ref, verdict=data['verdict']['status'], cases=cases, scope=[],
                      analysis=dict(part, score=30), evidence=dict(part, score=15))
        trial['review'] = dict(state='completed', answer=answer, binding=judgment.binding(trial, docs),
                               session_id='review-' + trial['role'], model='model')

    @staticmethod
    def write_log(suite, outcomes):
        Path(suite).with_name("log-job.txt").write_text("".join(
            f"| id_{i} |\n| cpu_ref | test | {value} |\n" for i, value in enumerate(outcomes)))

    def test_missing_verified_input_is_inconclusive_even_with_workspace_suite(self):
        base = self.trial("baseline", "Add", [1])
        candidate = self.trial("candidate", "Add", [1])
        self.review(base)
        self.review(candidate)
        suite = Path(candidate.pop("verified_input"))
        workspace_suite = suite.parents[1] / "02_atk_run/atk_input/test_suite.atk.json"
        workspace_suite.parent.mkdir(parents=True)
        suite.rename(workspace_suite)
        decision = evaluate_evolution_task([base, candidate], [base["slug"]])
        self.assertEqual(decision["state"], "inconclusive")
        self.assertEqual(decision["evidence_failure"]["role"], "candidate")

    def test_only_real_comparisons_count_and_shared_inputs_remain_required(self):
        base = self.trial("baseline", "Add", [1, 2])
        candidate = self.trial("candidate", "Add", [1, 2])
        self.review(base)
        self.review(candidate)
        independent_slugs = [base["slug"]]
        self.write_log(candidate["verified_input"], [True])
        decision = evaluate_evolution_task([base, candidate], independent_slugs)
        self.assertEqual(decision["state"], "inconclusive")
        self.assertEqual(bench.measure("Add", candidate)["passed"], {0})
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

    def test_all_jobs_contribute_and_fluctuations_are_order_independent(self):
        trial = self.trial("candidate", "Add", [1], flags=[0])
        suite = Path(trial["verified_input"])
        row = json.loads(suite.read_bytes())["job"][0]
        suite.write_text(json.dumps({"job": [row], "probe": [row, dict(row, id=1)]}))
        trial["jobs"].append("probe")
        (suite.parent / "receipt-probe.json").write_text(json.dumps(dict(
            status="completed", test_suite_json="02_atk_run/atk_input/focused.json")))
        (suite.parent / "log-probe.txt").write_text("| id_0 |\n| cpu_ref | test | False |\n")
        report = Path(trial["report_path"])
        data = json.loads(report.read_bytes())
        data.update(evidence=dict(formal_job_ids=["probe"]), focused_recheck=dict(queue_job_id="probe"))
        report.write_text(json.dumps(data))
        result = bench.measure("Add", trial)
        self.assertEqual(result["failed"], {0})
        self.assertEqual(result["case_count"], 1)
        self.assertEqual(result["non_deterministic"], {0})
        data["evidence"]["formal_job_ids"] = ["other"]
        report.write_text(json.dumps(data))
        trial["jobs"].reverse()
        self.assertEqual(bench.measure("Add", trial)["failed"], {0})
        self.assertEqual(bench.measure("Add", trial)["non_deterministic"], {0})

    def test_different_inputs_reuse_ids_and_report_counts_can_describe_one_batch(self):
        trial = self.trial("candidate", "Add", [7, 8])
        suite = Path(trial["verified_input"])
        rows = json.loads(suite.read_bytes())["job"]
        report = Path(trial["report_path"])
        data = json.loads(report.read_bytes())
        data.update(verdict=dict(status="fault"), atk_observed=dict(total_cases=2, accuracy_pass=2,
                    accuracy_false=0, accuracy_unavailable=0, execution_error=0),
                    evidence=dict(job_ids=["job"]))
        report.write_text(json.dumps(data))
        trial["jobs"].append("extra")
        suite.with_name("receipt-extra.json").write_text(json.dumps(dict(status="failed", focused=True)))
        suite.with_name("log-extra.txt").write_text("| id_0 |\n| cpu_ref | test | False |\ncase id_1: timeout\n")
        extra = [dict(rows[0], inputs=[dict(rows[0]["inputs"][0], range_values=[-1,-1])]), rows[1]]
        suite.write_text(json.dumps(dict(job=rows, extra=extra)))
        (suite.parents[1] / "01_generate/submission/test_suite.json").unlink()
        obs = bench.measure("Add", trial)
        self.assertEqual(obs["case_count"], 3)
        self.assertEqual(obs["failed"], {"extra:0"})
        self.assertEqual(obs["non_deterministic"], set())
        self.assertEqual(stats_match(obs), 1)
        self.assertEqual(obs["agreement"], 0)
        data["evidence"]["job_ids"] = ["job", "extra"]
        data["verdict"]["summary"] = "本次统计来自作业 (job)，另有补充验证"
        report.write_text(json.dumps(data))
        self.assertEqual(stats_match(bench.measure("Add", trial)), 1)
        data["s3_analysis"]["failure_groups"] = [dict(case_ids=[0])]
        data["verdict"]["summary"] = ""
        report.write_text(json.dumps(data))
        ambiguous = bench.measure("Add", trial)
        self.assertTrue(ambiguous["report_issues"])
        self.assertFalse(ambiguous["flags"])
        data["atk_observed"]["job_ids"] = ["extra"]
        report.write_text(json.dumps(data))
        self.assertEqual(bench.measure("Add", trial)["flags"], {"extra:0"})
        data["atk_observed"]["job_ids"] = ["job"]
        data["atk_observed"]["total_cases"] = 1000
        report.write_text(json.dumps(data))
        self.assertEqual(stats_match(bench.measure("Add", trial)), 0)

    def test_repeated_input_deduplicates_coverage_and_unverified_jobs_cannot_add_results(self):
        trial = self.trial("candidate", "Add", [7, 7])
        suite = Path(trial["verified_input"])
        self.assertEqual(bench.measure("Add", trial)["case_count"], 1)
        trial["suite_jobs"] = {"job": dict(submission_verified=False)}
        with self.assertRaisesRegex(ValueError, "提交时的用例"):
            bench.measure("Add", trial)
        trial["suite_jobs"]["job"]["submission_verified"] = True
        markers = suite.with_name("markers-job.json")
        markers.write_text(json.dumps(dict(invalid=[0, 1], failed=[])))
        trial["evaluation_hashes"] = {markers.name: "verified"}
        with self.assertRaisesRegex(ValueError, "有效精度比较"):
            bench.measure("Add", trial)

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
        self.review(base, [0])
        self.review(candidate)
        plan = dict(schema=SCHEMA, tasks=[independent_task(base['slug'])])
        def card():
            return scoring.evaluate([base, candidate], plan)
        result = card()
        base_arm, candidate_arm = (result['pairs'][0][role] for role in ('baseline', 'candidate'))
        self.assertAlmostEqual(base_arm['score'] - candidate_arm['score'], 9)
        self.assertEqual(result['red_lines'], [])
        self.write_log(candidate['verified_input'], [False])
        result = card()
        self.assertEqual(result["pairs"][0]["candidate"]["valid_comparisons"], 1)
        self.assertEqual(result['red_lines'], [])
        report = Path(candidate['report_path'])
        for invalid in ['{}', '{"s3_analysis":{"failure_groups":{}}}', '{']:
            report.write_text(invalid)
            result = card()
            self.assertTrue(result['issues'])
            self.assertEqual(result['red_lines'], [])
        report.unlink()
        self.assertEqual(card()['red_lines'], [])
