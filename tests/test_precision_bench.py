import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from rasbot import precision_bench as bench
from rasbot import full_cycle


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
        rows = [dict(id=i, aclnn_name=op, inputs=[dict(type="tensor", dtype="fp32", shape=[1],
                     range_values=[x,x])]) for i,x in enumerate(values)]
        suite.write_text(json.dumps(rows))
        return dict(case_limit=100, slug="ops-aclnn"+op, role=role, report_path=str(report), verified_input=str(suite),
                    comparisons={i:True for i in range(len(rows))}, comparable=True,
                    meta_evaluation={"validity":{"eligible":True},
                                     "quality":{"metrics":{"valid_rules":1,"deliverables":1}}})

    def test_known_suite_improvement_and_aa(self):
        for op in ("ReduceSum", "Add"):
            a = self.trial("baseline", op, [1])
            b = self.trial("candidate", op, [1, 2])
            suite = Path(b["verified_input"])
            rows = json.loads(suite.read_bytes())
            rows[1]["inputs"][0]["shape"] = [2, 1]
            suite.write_text(json.dumps(rows))
            slugs = ["diagnosis", a["slug"]]
            aa = bench.decide([a, dict(a,role="candidate")], slugs)
            self.assertEqual(aa["state"], "rejected")
            run = dict(slugs=slugs, trials=[a,b])
            evo = Mock()
            with patch.object(full_cycle,"verify_cell"):
                full_cycle.finish(evo,run)
            self.assertTrue(evo.save.call_args.kwargs["adopt"])
            self.assertEqual(len(run["decision"]["pairs"][0]["gained"]), 1)

    def test_missing_verified_input_is_inconclusive_even_with_workspace_suite(self):
        base = self.trial("baseline", "Add", [1])
        candidate = self.trial("candidate", "Add", [1])
        suite = Path(candidate.pop("verified_input"))
        workspace_suite = suite.parents[1] / "02_atk_run/atk_input/test_suite.atk.json"
        workspace_suite.parent.mkdir(parents=True)
        suite.rename(workspace_suite)
        decision = bench.decide([base, candidate], ["diagnosis", base["slug"]])
        self.assertEqual(decision["state"], "inconclusive")
        self.assertEqual(decision["evidence_failure"]["role"], "candidate")

    def test_retains_known_failing_specification(self):
        a = self.trial("baseline", "ReduceSum", [1], flags=[0])
        a["comparisons"][0] = False
        b = self.trial("candidate", "ReduceSum", [1])
        pair = bench.decide([a,b], ["diagnosis",a["slug"]])
        self.assertEqual(pair["state"], "rejected")
        self.assertFalse(pair["pairs"][0]["retained_failures"])

    def test_report_improvement_with_identical_execution(self):
        a = self.trial("baseline", "Add", [1])
        b = self.trial("candidate", "Add", [1], flags=[0])
        for arm in (a,b):
            arm["comparisons"][0] = False
        self.assertEqual(bench.decide([a,b], ["diag",a["slug"]])["state"], "promoted")

    def test_alert_mismatch_and_missing_pairs(self):
        trial = self.trial("candidate", "Expm1", [1,1], flags=[1])
        trial["comparisons"][0] = False
        score = bench.measure("Expm1",trial)
        self.assertEqual(score["score"],0)
        self.assertEqual(score["missed_alerts"],[0])
        self.assertEqual(score["false_alerts"],[1])
        self.assertEqual(bench.decide([],["diagnosis","other"])["state"],"inconclusive")

    def test_smaller_suite_under_a_shared_limit(self):
        base = self.trial("baseline", "Expm1", [1e-5, 7] * 50)
        candidate = self.trial("candidate", "Expm1", [1e-5, 7] * 10)
        trials, slugs = [base, candidate], ["diagnosis", base["slug"]]
        decision = bench.decide(trials, slugs)
        self.assertEqual(decision["state"], "promoted")
        self.assertTrue(decision["efficiency_win"])
        self.assertEqual(decision["pairs"][0]["cases_saved"], 80)
        for limit in (19, 101):
            candidate["case_limit"] = limit
            self.assertEqual(bench.decide(trials, slugs)["state"], "inconclusive")

    def test_efficiency_cannot_hide_regression(self):
        base = self.trial("baseline", "Expm1", [7, 7])
        lost = self.trial("candidate", "Expm1", [1e-5])
        decision = bench.decide([base, lost], ["diagnosis", base["slug"]])
        self.assertEqual(decision["state"], "rejected")
        self.assertFalse(decision["pairs"][0]["retained_specs"])
        base = self.trial("baseline", "Log1p", [1e-5, 1e-5])
        inaccurate = self.trial("candidate", "Log1p", [1e-5], flags=[0])
        self.assertEqual(bench.decide([base, inaccurate], ["diagnosis", base["slug"]])["state"], "rejected")

    def test_frozen_config_only_allows_the_workspace_count_to_change(self):
        from rasbot.native_precision import verify_task_config
        frozen = {"max_cases": 100, "mode": "original"}
        smaller = dict(frozen, max_cases=20)
        self.assertEqual(verify_task_config(frozen, smaller, True), 100)
        with self.assertRaises(ValueError):
            verify_task_config(frozen, smaller, False)
        for invalid in [dict(smaller, mode="modified"), dict(smaller, max_cases=0),
                        dict(smaller, max_cases=True), dict(smaller, max_cases=101)]:
            with self.assertRaises(ValueError):
                verify_task_config(frozen, invalid, True)

    def test_efficiency_checked_for_each_independent_operator(self):
        a = self.trial("baseline", "Log1p", [1e-5] * 10)
        b = self.trial("candidate", "Log1p", [1e-5])
        c = self.trial("baseline", "Expm1", [7])
        d = self.trial("candidate", "Expm1", [7,7])
        result = bench.decide([a,b,c,d], ["diagnosis", a["slug"], c["slug"]])
        self.assertEqual(result["mean_gains"], [0])
        self.assertEqual(result["state"], "rejected")
