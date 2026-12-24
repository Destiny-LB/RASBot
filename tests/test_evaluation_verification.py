import unittest
from unittest.mock import Mock, patch
from rasbot.precision.evaluation import protocol, verification


class PairedResultsTests(unittest.TestCase):
    def finish(self, evo, run):
        for trial in run['trials']:
            trial.setdefault('slug', 'probe')
        slugs = dict.fromkeys(t['slug'] for t in run['trials'])
        run['benchmark'] = dict(schema='test', tasks=[
            dict(slug=s, kind='independent', mandatory=False) for s in slugs])
        return protocol.finish(evo, run)

    def test_final_review_requires_independent_result_and_artifact_fingerprints(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            artifacts = root / 'runs/task/evidence'
            artifacts.mkdir(parents=True)
            shared = artifacts / 'shared-inputs.sha256'
            suite = artifacts / 'executed-suite.json'
            workspace = root / 'runs/task/workspace/sample'
            submitted = workspace / '01_generate/submission/test_suite.json'
            submitted.parent.mkdir(parents=True)
            submitted.write_text('[{"id": 1}]')
            report = artifacts / 'review-reports.json'
            config = workspace / 'config.json'
            config.write_text('{}')
            shared.write_text('shared inputs')
            suite.write_text('{"job": [{"id": 1}]}')
            report.write_text('{"verdict": {"status": "pass"}}')
            result = dict(workspace=str(workspace), native_report=str(report), verified_input=str(suite),
                          validation=dict(passed=True,
                                          atk_input_sha256=verification.digest(suite)), agent_manifest={'protected': {}})
            trial = dict(task_id='task', role='baseline', jobs=[], suite_jobs={}, report_path=str(report),
                         verified_input=str(suite), report_sha256=verification.digest(report),
                         evidence_hashes={config.name: verification.digest(config)},
                         shared_inputs_sha256=verification.digest(shared), evaluation_result=result,
                         evaluation_hashes={p.name: verification.digest(p) for p in (shared, suite, report)})
            evo = Mock()
            evo.store.root = root
            evo.store.get.return_value = dict(version='v', result=dict(result))
            verification.verify_cell(evo, {'baseline': 'v'}, trial.copy())
            submitted.write_text('modified after verification')
            verification.verify_cell(evo, {'baseline': 'v'}, trial.copy())
            submitted.unlink()
            verification.verify_cell(evo, {'baseline': 'v'}, trial.copy())
            wrong = dict(result, validation=dict(passed=True, atk_input_sha256="0" * 64))
            with self.assertRaisesRegex(ValueError, "真机提交输入指纹不符"):
                verification.verify_cell(evo, {'baseline': 'v'}, dict(trial, evaluation_result=wrong))
            operator = workspace / "01_generate/src/extra.cpp"
            operator.parent.mkdir(parents=True)
            operator.write_text("modified")
            with self.assertRaisesRegex(ValueError, "采集后"):
                verification.verify_cell(evo, {"baseline": "v"}, trial.copy())
            operator.unlink()
            for key in ('evaluation_result', 'evaluation_hashes'):
                for value in (None, {}):
                    cell = dict(trial)
                    if value is None:
                        del cell[key]
                    else:
                        cell[key] = value
                    run = dict(baseline='v', trials=[cell])
                    with self.subTest(field=key, value=value), patch('rasbot.precision.benchmark.scoring.measure') as score:
                        self.finish(evo, run)
                        score.assert_not_called()
                        self.assertEqual(run['state'], 'inconclusive')
                        self.assertIn(key, run['reason'])

    def test_one_manual_message_prevents_adoption_even_after_collection(self):
        evo = Mock()
        evo.store.get.return_value = {"version":"v", "events":[{"kind":"panel.user_message"}]}
        with self.assertRaisesRegex(ValueError, "人工"):
            verification.verify_cell(evo, {"baseline":"v"}, {"role":"baseline","task_id":"task"})

    def test_untrusted_evidence_cannot_reach_benchmark_scoring(self):
        trial = dict(role="candidate", task_id="candidate-task")
        run = dict(trials=[trial], candidate="v")
        evo = Mock()
        evo.store.get.return_value = dict(version="v", result={"workspace":"workspace"})
        with patch("rasbot.precision.benchmark.scoring.measure") as score:
            self.finish(evo, run)
        self.assertIn("缺少运行时证据指纹", run["reason"])
        self.assertEqual(run["state"], "inconclusive")
        score.assert_not_called()

    def test_changed_final_artifact_is_terminal_but_transient_io_can_retry(self):
        trial = dict(role="candidate", slug="probe", task_id="task")
        run = dict(state="native_cell", trials=[trial])
        evo = Mock()
        evo.save.side_effect = lambda r, event, **kwargs: r
        with patch.object(verification, "verify_cell", side_effect=[
                PermissionError("temporarily locked"), ValueError("证据指纹不符：report.json")]):
            self.assertEqual(self.finish(evo, run)["state"], "native_cell")
            result = self.finish(evo, run)
        self.assertEqual(result["state"], "inconclusive")
        self.assertIn("report.json", result["reason"])
        self.assertEqual(result["decision"]["evidence_failure"]["task_id"], trial["task_id"])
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
            run = dict(candidate="candidate-harness", trials=[trial])
            evo = Mock()
            evo.store.get.return_value = dict(version="candidate-harness", result={"workspace":tmp})
            evo.save.side_effect = lambda r, event, **kwargs: r
            with patch("rasbot.precision.benchmark.scoring.measure") as score:
                result = self.finish(evo, run)
            score.assert_not_called()
            self.assertEqual(result["state"], "inconclusive")
            self.assertIn("report.json", result["reason"])
            self.assertEqual(result["decision"]["evidence_failure"]["task_id"], "task")
            self.assertNotIn("adopt", evo.save.call_args.kwargs)

    def test_retains_all_verification_failures_without_measuring_invalid_arms(self):
        trials = [dict(slug='probe', role=r, task_id=r) for r in ('baseline','candidate')]
        evo = Mock()
        evo.save.side_effect = lambda run, event, **kwargs: run
        run = dict(trials=trials)
        with patch.object(verification, 'verify_cell', side_effect=[ValueError('报告指纹错误'),
                          FileNotFoundError('缺少共享输入')]), patch('rasbot.precision.benchmark.scoring.measure') as measure:
            result = self.finish(evo, run)
        measure.assert_not_called()
        issues = result['decision']['issues']
        self.assertEqual([(i['task_id'],i['reason']) for i in issues],
                         [('baseline','报告指纹错误'),('candidate','缺少共享输入')])
        self.assertEqual(result['state'],'inconclusive')
        self.assertEqual(evo.save.call_count,1)

    def test_shared_input_receipt_changed_after_collection_blocks_scoring(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shared = root / "runs" / "task" / "evidence" / "shared-inputs.sha256"
            shared.parent.mkdir(parents=True)
            shared.write_bytes(b"original")
            report = shared.parent / "review-reports.json"
            report.write_text("{}")
            trial = dict(role="baseline", task_id="task", slug="sample", report_path=str(report),
                         shared_inputs_sha256=verification.digest(shared),
                         evidence_hashes={report.relative_to(root).as_posix():verification.digest(report)})
            shared.write_bytes(b"changed")
            evo = Mock()
            evo.store.root = root
            evo.store.get.return_value = dict(version="v", result={"workspace":str(root)})
            evo.save.side_effect = lambda r, event, **kwargs: r
            run = dict(baseline="v", trials=[trial])
            with patch("rasbot.precision.benchmark.scoring.measure") as score:
                self.assertEqual(self.finish(evo, run)["state"], "inconclusive")
            score.assert_not_called()
            self.assertIn(shared.name, run["reason"])
