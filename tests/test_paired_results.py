import unittest
from unittest.mock import Mock, patch
from rasbot.precision import paired_results


class PairedResultsTests(unittest.TestCase):
    def test_final_review_requires_independent_result_and_artifact_fingerprints(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifacts = root / 'runs/task/evaluation'
            artifacts.mkdir(parents=True)
            shared = artifacts / 'shared-inputs.sha256'
            suite = artifacts / 'executed-suite.json'
            report = root / 'report.json'
            for path in (shared, suite, report):
                path.write_text('{}')
            result = dict(workspace=tmp, native_report=str(report), verified_input=str(suite),
                          validation=dict(passed=True, suite_sha256=paired_results.digest(report),
                                          atk_input_sha256=paired_results.digest(suite)), agent_manifest={'protected': {}})
            trial = dict(task_id='task', role='baseline', jobs=[], suite_jobs={}, report_path=str(report),
                         verified_input=str(suite), evidence_hashes={report.name: paired_results.digest(report)},
                         shared_inputs_sha256=paired_results.digest(shared), evaluation_result=result,
                         evaluation_hashes={p.name: paired_results.digest(p) for p in (shared, suite)})
            evo = Mock()
            evo.store.root = root
            evo.store.get.return_value = dict(version='v', result=dict(result))
            evo.runtime.registry.get.return_value.evaluate.return_value = {'passed': True}
            paired_results.verify_cell(evo, {'baseline': 'v'}, trial.copy())
            operator = root / "01_generate/src/extra.cpp"
            operator.parent.mkdir(parents=True)
            operator.write_text("modified")
            with self.assertRaisesRegex(ValueError, "采集后"):
                paired_results.verify_cell(evo, {"baseline": "v"}, trial.copy())
            operator.unlink()
            for key in ('evaluation_result', 'evaluation_hashes'):
                for value in (None, {}):
                    cell = dict(trial)
                    if value is None:
                        del cell[key]
                    else:
                        cell[key] = value
                    run = dict(baseline='v', trials=[cell])
                    with self.subTest(field=key, value=value), patch('rasbot.precision.benchmark.scoring.score_pairs') as score:
                        paired_results.finish(evo, run)
                        score.assert_not_called()
                        self.assertEqual(run['state'], 'inconclusive')
                        self.assertIn(key, run['reason'])

    def test_one_manual_message_prevents_adoption_even_after_collection(self):
        evo = Mock()
        evo.store.get.return_value = {"version":"v", "events":[{"kind":"panel.user_message"}]}
        with self.assertRaisesRegex(ValueError, "人工"):
            paired_results.verify_cell(evo, {"baseline":"v"}, {"role":"baseline","task_id":"task"})

    def test_untrusted_evidence_cannot_reach_benchmark_scoring(self):
        trial = dict(role="candidate", comparable=False, meta_evaluation={})
        run = dict(trials=[trial])
        with patch.object(paired_results, "verify_cell"), patch("rasbot.precision.benchmark.scoring.score_pairs") as score:
            paired_results.finish(Mock(), run)
        self.assertEqual(run["state"], "inconclusive")
        score.assert_not_called()

    def test_changed_final_artifact_is_terminal_but_transient_io_can_retry(self):
        trial = dict(role="candidate", slug="probe", task_id="task")
        run = dict(state="native_cell", trials=[trial])
        evo = Mock()
        evo.save.side_effect = lambda r, event: r
        with patch.object(paired_results, "verify_cell", side_effect=[
                PermissionError("temporarily locked"), ValueError("证据指纹不符：report.json")]):
            self.assertEqual(paired_results.finish(evo, run)["state"], "native_cell")
            result = paired_results.finish(evo, run)
        self.assertEqual(result["state"], "inconclusive")
        self.assertIn("report.json", result["reason"])
        self.assertEqual(result["decision"]["evidence_failure"], trial)
        self.assertTrue(result["finished"])
        self.assertNotIn("adopt", evo.save.call_args.kwargs)

    def test_final_tampered_file_stops_before_scoring_or_adoption(self):
        import hashlib
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / "report.json"
            report.write_bytes(b"original")
            trial = dict(role="candidate", slug="probe", task_id="task",
                         evidence_hashes={report.name: hashlib.sha256(report.read_bytes()).hexdigest()})
            report.write_bytes(b"changed")
            run = dict(candidate="candidate-harness", trials=[trial], policy={"hardware":{"protocol":"native-cycle"}})
            evo = Mock()
            evo.store.get.return_value = dict(version="candidate-harness", result={"workspace":tmp})
            evo.save.side_effect = lambda r, event: r
            with patch("rasbot.precision.benchmark.scoring.score_pairs") as score:
                result = paired_results.finish(evo, run)
            score.assert_not_called()
            self.assertEqual(result["state"], "inconclusive")
            self.assertIn("report.json", result["reason"])
            self.assertEqual(result["decision"]["evidence_failure"]["task_id"], "task")
            self.assertNotIn("adopt", evo.save.call_args.kwargs)

    def test_shared_input_receipt_changed_after_collection_blocks_scoring(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "runs" / "task" / "evaluation" / "shared-inputs.sha256"
            shared.parent.mkdir(parents=True)
            shared.write_bytes(b"original")
            report = root / "report.json"
            report.write_text("{}")
            trial = dict(role="baseline", task_id="task", slug="sample",
                         shared_inputs_sha256=paired_results.digest(shared),
                         evidence_hashes={report.name:paired_results.digest(report)})
            shared.write_bytes(b"changed")
            evo = Mock()
            evo.store.root = root
            evo.store.get.return_value = dict(version="v", result={"workspace":tmp})
            evo.save.side_effect = lambda r, event: r
            run = dict(baseline="v", trials=[trial], policy={"hardware":{"protocol":"native-cycle"}})
            with patch("rasbot.precision.benchmark.scoring.score_pairs") as score:
                self.assertEqual(paired_results.finish(evo, run)["state"], "inconclusive")
            score.assert_not_called()
            self.assertIn(shared.name, run["reason"])
