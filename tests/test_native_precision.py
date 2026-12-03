from engine_fixture import mock_client
from rasbot.precision.execution.workflow import create_workflow
from hardware_fixture import configure_queue, mock_queue_probe
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from rasbot.precision import trial_protocol as native
from rasbot.precision.benchmark import evidence as benchmark_evidence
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
        from rasbot.evolution.runner import Evolution
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            runtime = Runtime(store)
            with self.assertRaisesRegex(ValueError, '硬件'):
                runtime.create('precision', 'diagnosis', store.version({}), evolution_trial=True)
            with self.assertRaisesRegex(ValueError, '硬件'):
                Evolution(runtime, None).create([], ['diagnosis', 'holdout'], evolution_goal='Improve diagnostic coverage')
            configure_queue(store.root)
            self.probe.side_effect = ValueError("队列无可用 worker")
            with self.assertRaisesRegex(ValueError, 'worker'):
                runtime.create('precision', 'diagnosis')
            with self.assertRaisesRegex(ValueError, 'worker'):
                Evolution(runtime, None).create([], ['diagnosis', 'holdout'], evolution_goal='Improve diagnostic coverage')

    def test_tasks_follow_native_champion_at_creation(self):
        from rasbot.runtime import Runtime
        from rasbot.evolution.runner import Evolution
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            configure_queue(store.root)
            from rasbot.agents import AgentRegistry
            from rasbot.precision.agent import PrecisionAgent
            agent = PrecisionAgent(Path(tmp))
            registry = AgentRegistry([agent])
            agent.catalog = Mock()
            agent.eligible = Mock(return_value=True)
            agent.catalog.return_value = ["a", "b"]
            runtime = Runtime(store, registry=registry)
            evolution = Evolution(runtime, None)
            initial = runtime.baseline_for('precision')
            with self.assertRaisesRegex(ValueError, "绑定"):
                runtime.create("precision", "a", evolution_trial=True)
            first = runtime.create("precision", "a")
            self.assertIsNone(runtime.champion("precision"))
            self.assertEqual(runtime.adopted(), runtime.baseline_for('precision'))
            candidate = store.version({"execution_files": {}, "agent_id": "precision",
                                       "name": "candidate"}, initial)
            proposal = dict(agent_id="precision", id="evolution-task", baseline=initial,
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
            version = rt.baseline_for('precision')
            skill.write_bytes(b"another revision")
            with rt.store.connect() as c:
                body = json.loads(c.execute("select body from versions where id=?", (version,)).fetchone()[0])
            self.assertEqual(body["execution_files"], {"openskill/01_generate_test_rules.md": "working-tree revision\r\n"})
            self.assertEqual(Runtime(rt.store, repo).baseline_for('precision'), version)

    def test_shared_executor_trajectory_reads_latest_snapshot_once(self):
        from rasbot.evolution.runner import trajectory
        import json
        with tempfile.TemporaryDirectory() as tmp:
            events = []
            for n in (1, 2):
                path = Path(tmp) / str(n)
                msg = {"type":"assistant","tokens":{"output":n},"model":{"id":"pinned"},
                       "content":[{"type":"tool","name":"shell","state":{"status":"completed"}}]}
                path.write_text(json.dumps([msg] * n))
                events.append({"kind":"panel.snapshot","payload":{"artifact":str(path)}})
            trace = trajectory({"id":"task","slug":"sample","state":"task_succeeded","events":events,
                                "result":{"native_workspace":tmp}})
            self.assertEqual(trace["tool_outcomes"], {"shell:completed":2})
            self.assertEqual(len(trace["token_usage"]), 2)
            from rasbot.task_management.analysis import diagnose
            diagnosis = diagnose({"state":"task_succeeded", "events":events, "result":{"native_workspace":tmp}})
            self.assertEqual(diagnosis["context_status"], "available")

    def test_pair_keeps_fixed_inputs_and_executes_each_versions_overlay(self):
        from rasbot.precision.package import CORE, snapshot
        from rasbot.precision.execution.driver import adopted_execution_tree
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
                self.assertEqual((tree / fixed.relative_to(repo)).read_bytes(), fixed.read_bytes())
                self.assertFalse((tree / "unexpected.py").exists())
                self.assertEqual(snapshot(tree), files)
                fixed.write_text('{"max_cases": 20}')

    def test_pair_uses_shared_session_entry_and_pinned_model_after_lost_ack(self):
        from rasbot.precision.package import CORE
        from rasbot.precision.execution.workflow import PrecisionWorkflows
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
            frozen = native.freeze_trial_inputs(repo, root / "independent-inputs", "sample").parent / "sample"
            engine = Mock()
            engine.client = mock_client()
            engine.client.url = "local"
            flow = PrecisionWorkflows(SimpleNamespace(repo=repo, store=store), engine)
            model = {"id": "trial", "providerID": "test"}
            for role in ("baseline", "candidate"):
                files = dict.fromkeys(CORE, "# " + role)
                files["scripts/create_workspace.py"] = (
                    "from pathlib import Path\nimport sys\n"
                    "p=Path(sys.argv[-1])/'sample--01';p.mkdir();print(p)")
                version = store.version({"execution_files": files})
                task = create_workflow(store, "precision", "sample", version,
                                    evolution_trial=True, experiment_id="test", workflow_model=model,
                                    execution_inputs=native.PrecisionExecutionInputs(
                                        str(frozen), "assigned/" + role))
                engine.client.reset_mock()
                engine.client.open_session.return_value = "one"
                engine.client.send_prompt.side_effect = TimeoutError("lost response")
                engine.client.session_context.return_value = [{"type":"user"}]
                flow.advance_once(flow.detail(task))
                run = flow.detail(task)
                self.assertEqual(run["state"], "submission_unknown")
                self.assertEqual(Path(run["execution_directory"]).parent, Path(run["root"]))
                self.assertEqual((Path(run["execution_directory"]) / "openskill/00_prepare_task.md").read_text(),
                                 "# " + role)
                engine.client.set_model.assert_called_once_with("one", model)
                self.assertIn("tasks/sample", engine.client.send_prompt.call_args.args[1])
                self.assertNotIn("prompts/", engine.client.send_prompt.call_args.args[1])
                context = (Path(run["root"])/"task-context.md").read_text(encoding="utf8")
                self.assertIn("/assigned/" + role, context)
                self.assertNotIn("verify_precision_report", context)
                self.assertNotIn("覆盖账本", context)
                flow.advance_once(run)
                engine.client.session_context.assert_called_once_with("one")
                engine.client.send_prompt.assert_called_once()

    def test_stale_stopping_trial_never_polls_engine(self):
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            tid = create_workflow(store, "precision", "sample", store.version({}), evolution_trial=True)
            store.transition(tid, "queued", "engine_running", {})
            driver = PrecisionWorkflows(Mock(store=store), Mock())
            stale = driver.detail(tid)
            driver.stop(tid, from_evolution=True)
            with patch("rasbot.precision.execution.driver.tick") as tick:
                driver.advance_once(stale)
            tick.assert_not_called()

    def test_execution_records_extra_session_input(self):
        from rasbot.precision.execution.driver import tick
        driver = Mock()
        driver.engine.client = mock_client()
        driver.engine.client.url = "local"
        driver.store.get.return_value = {"state":"engine_running", "result":{}}
        driver.engine.client.session_context.return_value = [{"type":"user"}, {"type":"assistant"},
            {"type":"user"}, {"type":"idle", "outcome":"succeeded"}]
        run = dict(id="task", trials=[{}], state="session_running", engine_url="local", engine_id="opencode")
        run["trials"][0]["session_id"] = "session"
        with patch("rasbot.precision.execution.driver.observe", return_value={}), patch("rasbot.precision.execution.driver.queue_status"):
            tick(driver, run)
        self.assertEqual(driver.complete_native.call_args.args[1]["session_user_messages"], 2)

    def test_evaluator_excludes_completed_execution_with_extra_session_input(self):
        from rasbot.precision.execution.workflow import execution_result, PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({})
            task = create_workflow(store, "precision", "sample", version, evolution_trial=True)
            driver = PrecisionWorkflows(SimpleNamespace(store=store), None)
            self.assertFalse(execution_result(store, task).finished)
            store.transition(task, "queued", "validating", {})
            driver.complete_native(driver.detail(task), {"session_user_messages": 2}, target="task_succeeded")
            execution = execution_result(store, task)
            self.assertTrue(execution.succeeded)
            self.assertEqual(execution.evidence["harness"], version)
            self.assertNotIn("trials", execution.evidence)
            run = dict(state="native_cell", baseline=version,
                       trials=[dict(task_id=task, slug="sample", role="baseline")])
            evo = Mock(store=store)
            evo.save.side_effect = lambda result, event: result
            with patch("rasbot.precision.evaluation.poll") as poll:
                self.assertEqual(native.advance(evo, run)["state"], "inconclusive")
                poll.assert_not_called()
            self.assertIn("额外的用户消息", run["reason"])
            self.assertEqual(store.get(task)["state"], "task_succeeded")

    def test_evaluation_decodes_formal_queue_evidence_and_checks_remote_binding(self):
        import hashlib
        import json
        from rasbot.precision.execution.driver import adopted_execution_tree
        from rasbot.precision.package import CORE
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
            run = dict(fixed_inputs=str(fixed), remote_workspace="/remote/.runs/rasbot-trial", id="trial", queue_route=route, harness=store.version({"execution_files": versions}),
                       execution_directory=str(tree), workspace=str(store.root / "runs/trial/workspace/sample"))
            ws = Path(run["workspace"])
            report = {"task": {"slug": "sample"}, "verdict": {"status": "pass"},
                      "atk_observed": {"total_cases": 1, "accuracy_pass": 1, "accuracy_false": 0},
                      "evidence": {"job_ids": ["official"]}}
            suite = [{"id": 1, "aclnn_name":"aclnnsample", "inputs": [{"dtype":"fp16", "shape":[1]}]}]
            for name, value in {"03_report/analysis.json": report, "02_atk_run/atk_run_config.json": {"max_cases": 1},
                                "01_generate/submission/test_suite.json": suite,
                                "02_atk_run/atk_input/test_suite.atk.json": suite}.items():
                artifact = ws / name
                artifact.parent.mkdir(parents=True, exist_ok=True)
                artifact.write_text(json.dumps(value))
            receipt = dict(job_id="official", workspace="/remote/.runs/rasbot-trial", output_index=0,
                           status="completed", result_exit_code=0, test_suite_json="02_atk_run/atk_input/test_suite.atk.json")
            trial = dict(task_id="trial", slug="sample")
            with patch.object(benchmark_evidence, "Queue") as queue:
                queue.return_value.execute.return_value = b"queue tool fingerprint"
                queue.return_value.read_remote.side_effect = [json.dumps(receipt).encode(), b"| id_1 |\n| cpu_ref | test | True |\n"]
                result = benchmark_evidence.evaluate_trial(SimpleNamespace(store=store),run,trial)
                self.assertEqual(trial["comparisons"], {1: True})
                self.assertTrue(result["validation"]["passed"])
                self.assertIn(hashlib.sha256((ws / receipt["test_suite_json"]).read_bytes()).hexdigest().encode(),
                              queue.return_value.execute.call_args.args[1])
                failed = dict(receipt, job_id="first", status="failed", result_exit_code=1)
                report["evidence"]["job_ids"] = ["first", "official"]
                report_path = ws / "03_report/analysis.json"
                report_path.write_text(json.dumps(report))
                queue.return_value.read_remote.side_effect = [json.dumps(failed).encode(), json.dumps(receipt).encode(),
                                                               b"| id_1 |\n| cpu_ref | test | True |\n"]
                self.assertTrue(benchmark_evidence.evaluate_trial(SimpleNamespace(store=store),run,trial)["validation"]["passed"])
                self.assertTrue((store.root / "runs/trial/evaluation/receipt-first.json").is_file())
                report["evidence"]["job_ids"] = ["first"]
                report_path.write_text(json.dumps(report))
                queue.return_value.read_remote.side_effect = [json.dumps(failed).encode()]
                with self.assertRaisesRegex(ValueError, "comparisons do not agree"):
                    benchmark_evidence.evaluate_trial(SimpleNamespace(store=store),run,trial)
                report["evidence"]["job_ids"] = ["official"]
                report_path.write_text(json.dumps(report))
                receipt["workspace"] = "/remote/.runs/unrelated"
                queue.return_value.read_remote.side_effect = [json.dumps(receipt).encode()]
                with self.assertRaisesRegex(ValueError, "receipt mismatch"):
                    benchmark_evidence.evaluate_trial(SimpleNamespace(store=store),run,trial)

                # Two batches without a canonical combined ATK input.
                receipt["workspace"] = run["remote_workspace"]
                (ws / receipt["test_suite_json"]).unlink()
                # Two cases run even though the source default is one and the workspace suggests nine.
                (ws / "02_atk_run/atk_run_config.json").write_text('{"max_cases":9}')
                template = ws / "01_generate/submission/test_suite.template.json"
                template.write_text('{"private_template":true}')
                report.update(s3_analysis=dict(failure_groups=[]),
                              atk_observed=dict(total_cases=2,accuracy_pass=2,accuracy_false=0),
                              evidence=dict(job_ids=["one","two"]))
                report_path.write_text(json.dumps(report))
                rules=[dict(suite[0],id=n) for n in (1,2)]
                (ws/"01_generate/submission/test_suite.json").write_text(json.dumps(rules))
                evidence=[]
                for name, row in zip(("one","two"),rules):
                    path="02_atk_run/atk_input/"+name+".json"
                    (ws/path).write_text(json.dumps([row]))
                    evidence.extend([json.dumps(dict(receipt,job_id=name,test_suite_json=path)).encode(),
                                     f"| id_{row['id']} |\n| cpu_ref | test | True |\n".encode()])
                queue.return_value.read_remote.side_effect=evidence
                result=benchmark_evidence.evaluate_trial(SimpleNamespace(store=store),run,trial)
                self.assertEqual(json.loads(Path(result["verified_input"]).read_bytes()),rules)
                self.assertEqual(trial["suite_jobs"]["two"]["cases"],[2])
                from rasbot.precision.execution.evidence import generation_integrity
                from rasbot.precision.benchmark.scoring import measure
                self.assertEqual(generation_integrity(result)["status"],"verified")
                self.assertEqual(measure("sample",trial)["case_count"],2)
                Path(result["verified_input"]).write_bytes(b"[]")
                self.assertEqual(generation_integrity(result)["status"],"invalid")
                queue.return_value.read_remote.side_effect=evidence[:3]+[evidence[1]]
                with self.assertRaisesRegex(ValueError,"absent from this job"):
                    benchmark_evidence.evaluate_trial(SimpleNamespace(store=store),run,trial)

    def test_task_completion_never_calls_independent_evaluator(self):
        from rasbot.precision.execution.driver import tick
        driver = Mock()
        driver.engine.client = mock_client()
        driver.engine.client.url = "local"
        driver.engine.client.session_context.return_value = [{"type":"idle", "outcome":"succeeded"}]
        driver.store.get.return_value = {"state":"engine_running", "result":{}}
        run = dict(id="trial", trials=[dict(session_id="s", report_path="report.md")],
                   state="session_running", engine_url="local", engine_id="opencode", evolution_trial=True, queue_route={})
        observed = dict(all_cases_compared=True, queue_receipts=[dict(job_id="real",status="completed")])
        with patch("rasbot.precision.execution.driver.observe", return_value=observed), patch.object(
                benchmark_evidence, "evaluate_trial") as evaluate:
            tick(driver, run)
            evaluate.assert_not_called()
        result = driver.complete_native.call_args.args[1]
        self.assertEqual(driver.complete_native.call_args.kwargs["target"], "task_succeeded")
        self.assertEqual(result["session_user_messages"], 0)

    def test_all_six_cells_launch_the_requested_version_as_native_workflows(self):
        evo = Mock()
        run = dict(
            id="experiment", root=str(Path("evolution-task").resolve()), agent_id="precision", trials=[],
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
            from rasbot.agents import AgentRegistry
            from rasbot.precision.agent import PrecisionAgent
            agent = PrecisionAgent(Path(tmp))
            registry = AgentRegistry([agent])
            agent.catalog = Mock()
            agent.eligible = Mock(return_value=True)
            agent.catalog.return_value = ["a"]
            runtime = Runtime(store, registry=registry)
            version = store.version({"agent_id": "precision", "execution_files": {}})
            evo = Mock(runtime=runtime)
            run = dict(id="evolution-task", root=str(store.root / "evolution/evolution-task"), agent_id="precision", trials=[], slugs=["a"], baseline=version, model={"id":"model"})
            evo.save.side_effect = RuntimeError("parent write failed")
            with self.assertRaises(RuntimeError):
                native.enqueue(evo, dict(run, trials=[]))
            evo.save.side_effect = None
            native.enqueue(evo, run)
            with self.assertRaisesRegex(ValueError, "binding changed"):
                native.enqueue(evo, dict(run, trials=[], model={"id":"other"}))
            with self.assertRaisesRegex(ValueError, "binding changed"):
                native.enqueue(evo, dict(run, trials=[], root=str(store.root / "another-evolution-task")))
            with self.assertRaisesRegex(ValueError, "binding changed"):
                runtime.create("precision", "a", request_id=run["trials"][0]["task_id"])
            with store.connect() as c:
                import json
                rows = c.execute("SELECT task_id,body FROM task_workflows").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][0], run["trials"][0]["task_id"])
                self.assertEqual(json.loads(rows[0][1])["model"], run["model"])

    def test_inconsistent_task_state_cannot_start_evaluation(self):
        import json
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({})
            tid = create_workflow(store, "precision", "a", version, evolution_trial=True)
            with store.connect() as c:
                c.execute("UPDATE task_workflows SET body=? WHERE task_id=?",
                          (json.dumps(dict(state="task_succeeded", root=tmp, trials=[{}])), tid))
            evo = Mock(store=store)
            evo.save.side_effect = lambda run, event: run
            run = dict(state="native_cell", baseline=version, trials=[dict(task_id=tid, slug="a", role="baseline")])
            self.assertEqual(native.advance(evo, run)["state"], "inconclusive")
            self.assertIn("未完成", run["reason"])

    def test_durable_evaluation_failure_leaves_original_task_completed(self):
        import json
        import time
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            version = store.version({})
            tid = create_workflow(store, "precision", "sample", version, evolution_trial=True)
            root = store.root / "runs" / tid
            root.mkdir(parents=True)
            flow = dict(id=tid, state="task_succeeded", root=str(root), trials=[{}])
            store.transition(tid, "queued", "task_succeeded", {"session_outcome":"succeeded",
                                                          "delivery_status":"insufficient"})
            with store.connect() as c:
                c.execute("UPDATE task_workflows SET active=0,body=? WHERE task_id=?", (json.dumps(flow), tid))
            evo = Mock(store=store)
            evo.save.side_effect = lambda r, event: r
            run = dict(state="native_cell", baseline=version, trials=[dict(task_id=tid,role="baseline",slug="sample")])
            before=store.get(tid)
            self.assertEqual(native.advance(evo,run)["state"], "native_evaluation")
            with patch.object(benchmark_evidence, "evaluate_trial", side_effect=ValueError("bad evidence")) as evaluate:
                for _ in range(100):
                    native.advance(evo,run)
                    if run["state"]=="inconclusive":
                        break
                    time.sleep(.01)
                self.assertEqual(run["state"],"inconclusive")
                self.assertEqual(before,store.get(tid))
                self.assertIn("bad evidence",run["reason"])
                from rasbot.precision.evaluation import poll
                self.assertEqual(poll(evo,flow,run["trials"][0])["state"],"failed")
                evaluate.assert_called_once()

    def test_conflicting_jobs_in_either_order(self):
        samples = [{"job": "first", "passed": False}, {"job": "second", "passed": True}]
        for ordered in (samples, list(reversed(samples))):
            with self.assertRaisesRegex(ValueError, r"case 8 \(first, second\)"):
                benchmark_evidence.resolve_observations({8: ordered})
        self.assertEqual(benchmark_evidence.resolve_observations({8: samples[:1] * 2}), {8: False})

    def test_cancel_wins_during_final_collection(self):
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            tid = create_workflow(store, "precision", "a", store.version({}), evolution_trial=True)
            flow = PrecisionWorkflows(SimpleNamespace(store=store), Mock())
            store.transition(tid, "queued", "engine_running", {})
            run = flow.detail(tid)
            run["trials"][0]["report_path"] = str(Path(tmp) / "analysis.json")
            store.transition(tid, "engine_running", "cancelled", {})
            flow.complete_native(run, {"unexpected": True}, target="task_succeeded")
            self.assertEqual(store.get(tid)["state"], "cancelled")
            self.assertEqual(flow.detail(tid)["state"], "inconclusive")
            self.assertEqual(flow.detail(tid)["trials"], run["trials"])

    def test_completed_task_and_workflow_are_idempotent(self):
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            tid = create_workflow(store, "precision", "a", store.version({}), evolution_trial=True)
            flow = PrecisionWorkflows(SimpleNamespace(store=store), Mock())
            store.transition(tid, "queued", "engine_running", {})
            run = flow.detail(tid)
            stale = flow.detail(tid)
            run["trials"][0]["report_path"] = str(Path(tmp) / "analysis.json")
            store.transition(tid, "engine_running", "validating", {})
            flow.complete_native(run, {"proof": "original"}, target="task_succeeded")
            flow.complete_native(stale, {"proof": "duplicate"}, target="task_succeeded")
            self.assertEqual(flow.detail(tid)["state"], "task_succeeded")
            self.assertEqual(store.get(tid)["result"], {"proof": "original"})
