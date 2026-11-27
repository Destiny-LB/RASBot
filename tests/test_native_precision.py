from hardware_fixture import configure_queue, mock_queue_probe
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from rasbot import native_precision as native
from rasbot.core import Store


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.probe = mock_queue_probe(self)

    def test_precision_root_preserves_existing_task_versions(self):
        from rasbot.runtime import Runtime
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            snapshot = store.version(dict(name="baseline", agent_id="precision", execution_files={}))
            task = store.create("precision", "a", snapshot)
            self.assertEqual(Runtime(store).adopted(), snapshot)
            self.assertEqual(store.get(task)["version"], snapshot)
            with store.connect() as c:
                self.assertEqual([tuple(row) for row in c.execute("SELECT id,parent FROM versions")],
                                 [(snapshot, None)])

    def test_precision_requires_hardware_even_for_an_explicit_version(self):
        from rasbot.runtime import Runtime
        from rasbot.evolution import Evolution
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            runtime = Runtime(store, registry=Mock())
            with self.assertRaisesRegex(ValueError, '硬件'):
                runtime.create('precision', 'diagnosis', store.version({}), evolution_trial=True)
            with self.assertRaisesRegex(ValueError, '硬件'):
                Evolution(runtime, None).create([], ['diagnosis', 'holdout'])
            configure_queue(store.root)
            from rasbot.campaigns import Campaigns
            self.probe.side_effect = ValueError("队列无可用 worker")
            with self.assertRaisesRegex(ValueError, 'worker'):
                runtime.create('precision', 'diagnosis')
            with self.assertRaisesRegex(ValueError, 'worker'):
                Evolution(runtime, None).create([], ['diagnosis', 'holdout'])
            with self.assertRaisesRegex(ValueError, 'worker'):
                Campaigns(Evolution(runtime, None)).create('提高精度覆盖')
            with self.assertRaisesRegex(ValueError, '端到端'):
                runtime.create('precision', 'diagnosis', workflow=False)

    def test_tasks_follow_native_champion_at_creation(self):
        from rasbot.runtime import Runtime
        from rasbot.evolution import Evolution
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            configure_queue(store.root)
            registry = Mock()
            registry.get.return_value.catalog.return_value = ["a", "b"]
            runtime = Runtime(store, registry=registry)
            evolution = Evolution(runtime, None)
            registry.get.return_value.execution_scope = "precision-test"
            initial = runtime.baseline
            with self.assertRaisesRegex(ValueError, "绑定"):
                runtime.create("precision", "a", evolution_trial=True)
            first = runtime.create("precision", "a")
            self.assertIsNone(runtime.champion("precision"))
            self.assertEqual(runtime.adopted(), runtime.baseline)
            candidate = store.version({"execution_files": {}, "agent_id": "precision",
                                       "agent_instructions": "updated"}, initial)
            proposal = dict(agent_id="precision", id="round", baseline=initial, baseline_source=initial,
                            candidate=candidate, state="promoted")
            evolution.save(proposal.copy(), adopt=True)
            self.assertIsNone(runtime.champion("precision"))
            proposal.update(policy={"promotion_policy": "precision-suite"},
                            decision={"basis": "paired_native_suite"})
            with store.connect() as c:
                store.event(c, first, "panel.user_message", {})
            raced = evolution.save(dict(proposal, trials=[{"task_id":first}]), adopt=True)
            self.assertEqual(raced["state"], "inconclusive")
            self.assertIsNone(runtime.champion("precision"))
            evolution.save(proposal, adopt=True)
            second = runtime.create("precision", "b")
            self.assertEqual(store.get(first)["version"], initial)
            self.assertEqual(store.get(second)["version"], candidate)
            self.assertEqual(runtime.adopted(), candidate)

    def test_snapshot_uses_actual_worktree_and_pinned_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "openskill").mkdir()
            skill = repo / "openskill/01_generate_test_rules.md"
            skill.write_bytes(b"first\r\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            skill.write_bytes(b"working-tree revision\r\n")
            (repo / "helper.py").write_bytes(b"print(123)\n")
            from rasbot.runtime import Runtime
            import json
            rt = Runtime(Store(root / "store"), repo)
            version = rt.baseline
            skill.write_bytes(b"another revision")
            with rt.store.connect() as c:
                body = json.loads(c.execute("select body from versions where id=?", (version,)).fetchone()[0])
            self.assertEqual(body["execution_files"], {"openskill/01_generate_test_rules.md": "working-tree revision\n"})
            self.assertEqual(Runtime(rt.store, repo).baseline, version)

    def test_shared_executor_trajectory_reads_latest_snapshot_once(self):
        from rasbot.evolution import trajectory
        import json
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            for n in (1, 2):
                path = Path(tmp) / str(n)
                msg = {"type":"assistant","tokens":{"output":n},"model":{"id":"pinned"},
                       "content":[{"type":"tool","name":"shell","state":{"status":"completed"}}]}
                path.write_text(json.dumps([msg] * n))
                events.append({"kind":"panel.snapshot","payload":{"artifact":str(path)}})
            trace = trajectory({"id":"task","slug":"sample","state":"completed","events":events,
                                "result":{"native_workspace":tmp}})
            self.assertEqual(trace["tool_outcomes"], {"shell:completed":2})
            self.assertEqual(len(trace["token_usage"]), 2)
            from rasbot.analysis import diagnose
            diagnosis = diagnose({"state":"completed", "events":events, "result":{"native_workspace":tmp}})
            self.assertEqual(diagnosis["context_status"], "available")

    def test_pair_keeps_fixed_inputs_and_executes_each_versions_overlay(self):
        from rasbot.precision_package import CORE, snapshot
        from rasbot.ordinary_precision import adopted_execution_tree
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            fixed = repo / "tasks/sample/02_atk_run/atk_run_config.json"
            fixed.parent.mkdir(parents=True)
            fixed.write_text('{"max_cases": 10}')
            frozen = native.freeze_trial_inputs(repo, root, "sample").parent / "sample"
            (frozen / "unexpected.py").touch()
            baseline = dict.fromkeys(CORE, "# baseline")
            baseline["scripts/common/old.py"] = "# old"
            candidate = dict.fromkeys(CORE, "# candidate")
            candidate["scripts/common/new.py"] = "# new"
            for role, files in [("baseline", baseline), ("candidate", candidate)]:
                tree = adopted_execution_tree(repo, root / role, files, "sample", frozen)
                self.assertEqual((tree / fixed.relative_to(repo)).read_text(), '{"max_cases": 10}')
                self.assertFalse((tree / "unexpected.py").exists())
                self.assertEqual(snapshot(tree), files)
                fixed.write_text('{"max_cases": 20}')

    def test_pair_uses_shared_session_entry_and_pinned_model_after_lost_ack(self):
        from rasbot.precision_package import CORE
        from rasbot.precision_workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            for name in ["prompts/sample.md", "tasks/sample/input"]:
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture")
            store = Store(root / "data")
            configure_queue(store.root)
            native.freeze_trial_inputs(repo, store.root / "evolution/test", "sample")
            engine = Mock()
            engine.client.url = "local"
            engine.client.session_path.return_value = "/session/one"
            flow = PrecisionWorkflows(SimpleNamespace(repo=repo, store=store), engine)
            model = {"id": "trial", "providerID": "test"}
            for role in ("baseline", "candidate"):
                files = dict.fromkeys(CORE, "# " + role)
                files["scripts/create_workspace.py"] = (
                    "from pathlib import Path\nimport sys\n"
                    "p=Path(sys.argv[-1])/'sample--01';p.mkdir();print(p)")
                version = store.version({"execution_files": files})
                task = store.create("precision", "sample", version, workflow=True,
                                    evolution_trial=True, experiment_id="test", workflow_model=model)
                engine.client.request.reset_mock()
                engine.client.request.side_effect = [
                    {"data": {"id": "one"}}, {}, TimeoutError("lost response"),
                    {"data": [{"type": "user"}]}]
                flow.advance_once(flow.detail(task))
                run = flow.detail(task)
                self.assertEqual(run["state"], "submission_unknown")
                self.assertEqual(Path(run["execution_directory"]).parent, Path(run["root"]))
                self.assertEqual((Path(run["execution_directory"]) / "openskill/00_prepare_task.md").read_text(),
                                 "# " + role)
                self.assertEqual(engine.client.request.call_args_list[1].args[2], {"model": model})
                self.assertIn("tasks/sample", engine.client.request.call_args.args[2]["text"])
                self.assertIn("/.runs/rasbot-" + task, (Path(run["root"])/"task-context.md").read_text(encoding="utf8"))
                flow.advance_once(run)
                self.assertEqual(engine.client.request.call_args.args[0], "GET")

    def test_stale_stopping_trial_never_polls_opencode(self):
        from rasbot.precision_workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            tid = store.create("precision", "sample", store.version({}), workflow=True, evolution_trial=True)
            store.transition(tid, "queued", "engine_running", {})
            driver = PrecisionWorkflows(Mock(store=store), Mock())
            stale = driver.detail(tid)
            driver.stop(tid, from_evolution=True)
            with patch("rasbot.ordinary_precision.tick") as tick:
                driver.advance_once(stale)
            tick.assert_not_called()

    def test_direct_opencode_followup_excludes_trial(self):
        from rasbot.ordinary_precision import tick
        driver = Mock()
        driver.engine.client.url = "local"
        driver.engine.client.session_path.return_value = "/session/one"
        driver.store.get.return_value = {"state":"engine_running", "result":{}}
        driver.engine.client.request.return_value = {"data":[{"type":"user"}, {"type":"assistant"},
            {"type":"user"}, {"type":"idle", "outcome":"succeeded"}]}
        run = dict(id="task", trials=[{}], state="session_running", engine_url="local", evolution_trial=True)
        run["trials"][0]["session_id"] = "session"
        with patch("rasbot.ordinary_precision.observe", return_value={}), patch("rasbot.ordinary_precision.queue_status"), patch("rasbot.native_precision.evaluate_trial") as evaluate:
            tick(driver, run)
        evaluate.assert_not_called()
        self.assertIn("evaluation_error", driver.complete_native.call_args.args[1])

    def test_evaluation_decodes_formal_queue_evidence_and_checks_remote_binding(self):
        import hashlib
        import json
        from rasbot.ordinary_precision import adopted_execution_tree
        from rasbot.precision_package import CORE
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            config = repo / "tasks/sample/02_atk_run/atk_run_config.json"
            config.parent.mkdir(parents=True)
            config.write_text('{"max_cases":1}')
            verifier = repo / "scripts/verify_precision_report.py"
            verifier.parent.mkdir()
            verifier.write_text("import sys; assert '--task-dir' in sys.argv")
            store = Store(root / "data")
            route = configure_queue(store.root)
            (store.root / "hardware.json").unlink()
            fixed = native.freeze_trial_inputs(repo, store.root / "evolution/pair", "sample").parent / "sample"
            versions = dict.fromkeys(CORE, "# baseline")
            tree = adopted_execution_tree(repo, root / "execution", versions, "sample", fixed)
            run = dict(experiment_id="pair", id="trial", queue_route=route, harness=store.version({"execution_files": versions}),
                       root=str(root), execution_directory=str(tree), workspace=str(root / "workspace"))
            ws = Path(run["workspace"])
            report = {"task": {"slug": "sample"}, "verdict": {"status": "pass"},
                      "atk_observed": {"total_cases": 1, "accuracy_pass": 1, "accuracy_false": 0},
                      "evidence": {"job_ids": ["official"]}}
            suite = [{"id": 1, "inputs": {"x": {"dtype": "fp16"}}}]
            for name, value in {"03_report/analysis.json": report, "02_atk_run/atk_run_config.json": {"max_cases": 1},
                                "01_generate/submission/test_suite.json": suite,
                                "02_atk_run/atk_input/test_suite.atk.json": suite}.items():
                artifact = ws / name
                artifact.parent.mkdir(parents=True, exist_ok=True)
                artifact.write_text(json.dumps(value))
            receipt = dict(job_id="official", workspace="/remote/.runs/rasbot-trial", output_index=0,
                           status="completed", result_exit_code=0, test_suite_json="02_atk_run/atk_input/test_suite.atk.json")
            trial = dict(task_id="trial", slug="sample")
            with patch.object(native, "Queue") as queue:
                queue.return_value.execute.return_value = b"queue tool fingerprint"
                queue.return_value.read_remote.side_effect = [json.dumps(receipt).encode(), b"| id_1 |\n| cpu_ref | test | True |\n"]
                result = native.evaluate_trial(SimpleNamespace(store=store),run,trial)
                self.assertEqual(trial["comparisons"], {1: True})
                self.assertTrue(result["validation"]["passed"])
                self.assertIn(hashlib.sha256((ws / receipt["test_suite_json"]).read_bytes()).hexdigest().encode(),
                              queue.return_value.execute.call_args.args[1])
                receipt["workspace"] = "/remote/.runs/unrelated"
                queue.return_value.read_remote.side_effect = [json.dumps(receipt).encode()]
                with self.assertRaisesRegex(ValueError, "receipt mismatch"):
                    native.evaluate_trial(SimpleNamespace(store=store),run,trial)

    def test_all_six_cells_launch_the_requested_version_as_native_workflows(self):
        evo = Mock()
        run = dict(
            id="experiment", trials=[],
            slugs=["diag", "holdout", "other"],
            baseline="baseline-harness",
            candidate="candidate-harness",
            model={},
        )
        for _ in range(6):
            native.enqueue(evo, run)
        calls = evo.runtime.create.call_args_list
        self.assertEqual([c.args[1:] for c in calls],
                         [(s, v) for s in run["slugs"] for v in ("baseline-harness", "candidate-harness")])
        self.assertEqual([c.kwargs["flexible_cases"] for c in calls], [False, False, True, True, True, True])
        self.assertTrue(all(c.kwargs["evolution_trial"] for c in calls))
        self.assertEqual(len({c.kwargs["request_id"] for c in calls}), 6)
        run["trials"] = []
        native.enqueue(evo, run)
        self.assertEqual(evo.runtime.create.call_args, calls[0])

    def test_parent_crash_reuses_one_model_bound_workflow(self):
        from rasbot.runtime import Runtime
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            configure_queue(store.root)
            registry = Mock()
            registry.get.return_value.catalog.return_value = ["a"]
            runtime = Runtime(store, registry=registry)
            version = store.version({"agent_id": "precision", "execution_files": {}})
            evo = Mock(runtime=runtime)
            run = dict(id="round", trials=[], slugs=["a"], baseline=version, model={"id":"model"})
            evo.save.side_effect = RuntimeError("parent write failed")
            with self.assertRaises(RuntimeError):
                native.enqueue(evo, dict(run, trials=[]))
            evo.save.side_effect = None
            native.enqueue(evo, run)
            with self.assertRaisesRegex(ValueError, "binding changed"):
                native.enqueue(evo, dict(run, trials=[], model={"id":"other"}))
            with self.assertRaisesRegex(ValueError, "binding changed"):
                runtime.create("precision", "a", request_id=run["trials"][0]["task_id"])
            with store.connect() as c:
                import json
                rows = c.execute("SELECT task_id,body FROM precision_workflows").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][0], run["trials"][0]["task_id"])
                self.assertEqual(json.loads(rows[0][1])["model"], run["model"])

    def test_missing_shared_fingerprint_ends_round(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({})
            tid = store.create("precision", "a", version, workflow=True, evolution_trial=True)
            with store.connect() as c:
                c.execute("UPDATE precision_workflows SET body=? WHERE task_id=?",
                          (json.dumps(dict(state="completed", root=tmp, trials=[{}])), tid))
            evo = Mock(store=store)
            evo.save.side_effect = lambda run, event: run
            run = dict(state="native_cell", baseline=version, trials=[dict(task_id=tid, slug="a", role="baseline")])
            self.assertEqual(native.cycle(evo, run)["state"], "inconclusive")
            self.assertIn("shared-inputs.sha256", run["reason"])

    def test_conflicting_jobs_in_either_order(self):
        samples = [{"job": "first", "passed": False}, {"job": "second", "passed": True}]
        for ordered in (samples, list(reversed(samples))):
            with self.assertRaisesRegex(ValueError, r"case 8 \(first, second\)"):
                native.resolve_observations({8: ordered})
        self.assertEqual(native.resolve_observations({8: samples[:1] * 2}), {8: False})

    def test_cancel_wins_during_final_collection(self):
        from rasbot.precision_workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            tid = store.create("precision", "a", store.version({}), workflow=True, evolution_trial=True)
            flow = PrecisionWorkflows(SimpleNamespace(store=store), Mock())
            store.transition(tid, "queued", "engine_running", {})
            run = flow.detail(tid)
            run["trials"][0]["report_path"] = str(Path(tmp) / "analysis.json")
            store.transition(tid, "engine_running", "cancelled", {})
            flow.complete_native(run, {"unexpected": True})
            self.assertEqual(store.get(tid)["state"], "cancelled")
            self.assertEqual(flow.detail(tid)["state"], "inconclusive")
            self.assertEqual(flow.detail(tid)["trials"], run["trials"])

    def test_completed_task_and_workflow_are_idempotent(self):
        from rasbot.precision_workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            tid = store.create("precision", "a", store.version({}), workflow=True, evolution_trial=True)
            flow = PrecisionWorkflows(SimpleNamespace(store=store), Mock())
            store.transition(tid, "queued", "engine_running", {})
            run = flow.detail(tid)
            stale = flow.detail(tid)
            run["trials"][0]["report_path"] = str(Path(tmp) / "analysis.json")
            flow.complete_native(run, {"proof": "original"})
            flow.complete_native(stale, {"proof": "duplicate"})
            self.assertEqual(flow.detail(tid)["state"], "completed")
            self.assertEqual(store.get(tid)["result"], {"proof": "original"})
