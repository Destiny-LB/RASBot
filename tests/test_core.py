from agent_fixture import StubAgent
from engine_fixture import mock_client
from rasbot.precision.execution.workflow import PrecisionWorkflows
from rasbot.precision.execution.workflow import create_workflow
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from rasbot.core import Store
from rasbot.runtime import Runtime
from rasbot.task_management.states import public_run


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.runtime = Runtime(self.store, Path(self.temp.name) / 'missing')
        self.runtime.registry.register(StubAgent())

    def test_task_persists_and_replay_does_not_duplicate(self):
        identity = self.runtime.create(StubAgent.id, 'test')
        first = self.runtime.advance(identity)
        second = Runtime(Store(self.temp.name), registry=self.runtime.registry).advance(identity)
        self.assertEqual(first, second)
        self.assertEqual(first['state'], 'task_succeeded')
        self.assertEqual(first['result']['slug'], 'test')
        self.assertEqual(len(first['events']), 3)

    def test_precision_driver_cannot_read_or_stop_another_agents_workflow(self):
        version = self.store.version({"agent_id": "other"})
        task = self.store.create("other", "test", version, workflow_record=lambda tid: {"id": tid})
        driver = PrecisionWorkflows(self.runtime, None)
        self.assertIsNone(driver.detail(task))
        with self.assertRaises(ValueError):
            driver.stop(task)
        with self.store.connect() as db:
            active = db.execute("SELECT active FROM task_workflows WHERE task_id=?", (task,)).fetchone()[0]
        self.assertEqual(active, 1)

    def test_preparation_failure_is_terminal_and_has_public_failed_state(self):
        from unittest.mock import patch
        identity = self.runtime.create(StubAgent.id, 'test')
        agent = self.runtime.registry.get(StubAgent.id)
        with patch.object(agent, 'prepare', side_effect=ValueError('workspace unavailable')):
            task = self.runtime.advance(identity)
        self.assertEqual(task['state'], 'preparation_failed')
        self.assertEqual(task['result']['error'], 'workspace unavailable')
        self.assertEqual(task['events'][-1]['kind'], 'state.preparation_failed')
        public = self.runtime.describe(task)
        self.assertEqual(public['state'], 'failed')
        self.assertEqual(public['events'][-1]['kind'], 'state.failed')
        self.assertEqual(self.store.delete_task(identity)['deleted'], identity)

    def test_unregistered_task_state_cannot_enter_storage_or_timeline(self):
        identity = self.runtime.create(StubAgent.id, 'test')
        with self.assertRaisesRegex(ValueError, 'Unregistered task state'):
            self.store.transition(identity, 'queued', 'agent_specific_phase', {})
        task = self.store.get(identity)
        self.assertEqual(task['state'], 'queued')
        self.assertEqual([e['kind'] for e in task['events']], ['task.created'])

    def test_public_run_maps_referenced_tasks_and_preserves_evaluation_evidence(self):
        trajectory = {'state': 'validation_failed', 'transitions': [{'kind': 'state.engine_running'}]}
        trial = {'terminal_state': 'validation_failed', 'trajectory': trajectory, 'evaluation': {'state': 'completed'}}
        run = {'state': 'inconclusive', 'trials': [trial], 'evidence': [trajectory]}
        public = public_run(run)
        self.assertEqual(public['state'], 'inconclusive')
        self.assertEqual(public['trials'][0]['evaluation']['state'], 'completed')
        self.assertEqual(public['trials'][0]['terminal_state'], 'failed')
        self.assertEqual(public['trials'][0]['trajectory'], public['evidence'][0])
        self.assertEqual(public['evidence'][0], {'state': 'failed', 'transitions': [{'kind': 'state.running'}]})
        self.assertEqual(trial['terminal_state'], 'validation_failed')
        self.assertEqual(trajectory['transitions'][0]['kind'], 'state.engine_running')

    def test_missing_checkout_does_not_register_placeholder(self):
        self.assertIsNone(self.runtime.baseline_for('precision'))
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM versions").fetchone()[0], 0)

    def test_claim_is_exclusive(self):
        identity = self.runtime.create(StubAgent.id, 'test')
        self.assertTrue(self.store.transition(identity, 'queued', 'preparing', {}))
        self.assertFalse(self.store.transition(identity, 'queued', 'preparing', {}))

    def test_delete_task_cleans_only_its_records_and_workspace(self):
        version = self.store.version({"agent_id":"precision","execution_files":{}})
        task = create_workflow(self.store, "precision", "sample", version)
        other = self.store.create("precision", "sample", version)
        path = self.store.root / "runs" / task
        path.mkdir(parents=True)
        (path / "report.html").write_text("report")
        with self.assertRaises(ValueError):
            self.store.delete_task(task)
        self.assertTrue(path.exists())
        with self.store.connect() as c:
            c.execute("UPDATE tasks SET state='task_succeeded' WHERE id=?", (task,))
            c.execute("UPDATE task_workflows SET active=0 WHERE task_id=?", (task,))
        self.store.delete_task(task)
        self.assertFalse(path.exists())
        self.assertEqual(self.store.get(other)["version"], version)
        with self.store.connect() as c:
            for table, key in [("tasks", "id"), ("events", "task_id"), ("task_workflows", "task_id")]:
                self.assertIsNone(c.execute(f"SELECT 1 FROM {table} WHERE {key}=?", (task,)).fetchone())

    def finished_task_with_report(self):
        task = self.runtime.create(StubAgent.id, 'sample')
        self.store.transition(task, 'queued', 'task_succeeded', {})
        directory = self.store.root / 'runs' / task
        directory.mkdir(parents=True, exist_ok=True)
        report = directory / 'report.md'
        report.write_text('original report')
        return task, report

    def test_failed_rename_preserves_report_and_task(self):
        task, report = self.finished_task_with_report()
        with patch.object(Path, 'rename', side_effect=PermissionError('in use')):
            with self.assertRaisesRegex(ValueError, 'in use'):
                self.store.delete_task(task)
        self.assertEqual(self.store.get(task)['state'], 'task_succeeded')
        self.assertEqual(report.read_text(), 'original report')

    def test_failed_commit_restores_directory(self):
        task, report = self.finished_task_with_report()
        with self.store.connect() as db:
            db.execute('CREATE TABLE refs(id TEXT REFERENCES tasks(id) DEFERRABLE INITIALLY DEFERRED)')
            db.execute('INSERT INTO refs VALUES(?)', (task,))
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.delete_task(task)
        self.assertEqual(self.store.get(task)['state'], 'task_succeeded')
        self.assertEqual(report.read_text(), 'original report')
        self.assertFalse(list(report.parent.parent.glob('.deleting-*')))

    def test_committed_delete_retries_cleanup_after_restart(self):
        task, report = self.finished_task_with_report()
        with patch('rasbot.core.shutil.rmtree', side_effect=PermissionError('locked')), self.assertLogs('rasbot.core'):
            self.assertEqual(self.store.delete_task(task)['deleted'], task)
        with self.assertRaises(ValueError):
            self.store.get(task)
        pending, = report.parent.parent.glob('.deleting-*')
        self.assertFalse(report.parent.exists())
        self.assertEqual((pending / report.name).read_text(), 'original report')
        Store(self.store.root)
        self.assertFalse(pending.exists())
        with self.store.connect() as db:
            self.assertFalse(db.execute('SELECT name FROM deleted_workspaces').fetchall())

    def test_restart_recovers_uncommitted_workspace(self):
        task, report = self.finished_task_with_report()
        staged = report.parent.with_name(f'.deleting-{task}-' + 'a' * 32)
        report.parent.rename(staged)
        reopened = Store(self.store.root)
        self.assertEqual(reopened.get(task)['state'], 'task_succeeded')
        self.assertEqual(report.read_text(), 'original report')

    @unittest.skipUnless(os.name == 'nt', 'Windows working directory locks')
    def test_delete_releases_only_the_closed_tasks_codex_helpers(self):
        from unittest.mock import Mock, patch
        import psutil
        from rasbot.engines.codex import CodexClient

        task = self.runtime.create(StubAgent.id, 'sample')
        directory = self.store.root / 'runs' / task / 'execution'
        directory.mkdir(parents=True)
        sibling = self.store.root / 'runs' / 'other'
        sibling.mkdir()
        def start_helper(workspace):
            proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], cwd=workspace)
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
            return proc
        owned = start_helper(directory)
        other = start_helper(sibling)
        client = CodexClient(self.store.root)
        client.transport = Mock()
        client.transport.process.pid = os.getpid()
        client.transport.process.poll.return_value = None
        self.store.transition(task, 'queued', 'task_succeeded', {
            'session_id': 'test', 'engine_url': client.url, 'engine_id': 'codex'})
        with self.assertRaises(PermissionError):
            directory.rmdir()
        def executable(process):
            return r'C:\runtime\cua_node\node_repl.exe' if process.pid in {owned.pid, other.pid} else 'unrelated.exe'
        with patch.object(client, 'close_session') as close, patch.object(psutil.Process, 'exe', executable):
            self.store.delete_task(task, client)
        close.assert_called_once_with('test')
        self.assertIsNotNone(owned.poll())
        self.assertIsNone(other.poll())
        self.assertFalse(directory.parent.exists())

    def test_delete_task_retries_session_cleanup_before_removing_records(self):
        from unittest.mock import Mock
        task = self.runtime.create(StubAgent.id, 'sample')
        client = mock_client()
        self.store.transition(task, 'queued', 'task_succeeded', {'session_id':'ses_test','engine_url':client.url,'engine_id':client.engine_id})
        other = mock_client(client.url)
        other.engine_id = 'dsh'
        with self.assertRaises(ValueError):
            self.store.delete_task(task, other)
        other.close_session.assert_not_called()
        client.close_session.side_effect = [RuntimeError('offline'), {}]
        with self.assertRaisesRegex(RuntimeError, 'offline'):
            self.store.delete_task(task, client)
        self.assertEqual(self.store.get(task)['result']['session_id'], 'ses_test')
        self.store.delete_task(task, client)
        client.close_session.assert_called_with('ses_test')

    def test_version_lineage_does_not_mutate_baseline(self):
        parent = self.runtime.baseline_for(StubAgent.id)
        child = self.store.version({'instructions': 'new'}, parent)
        identity = self.runtime.create(StubAgent.id, 'test')
        self.assertEqual(self.store.get(identity)['version'], self.runtime.adopted(StubAgent.id))
        self.assertNotEqual(child, parent)
        with self.assertRaises(ValueError):
            self.store.version({}, 'missing')

    def test_unknown_task_and_path_traversal_rejected(self):
        for slug in ('../secret', 'missing'):
            with self.assertRaises(ValueError):
                self.runtime.create('precision', slug)


if __name__ == '__main__':
    unittest.main()
