import tempfile
import unittest
from pathlib import Path
from rasbot.core import Store
from rasbot.runtime import Runtime


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.runtime = Runtime(self.store, Path(self.temp.name) / 'missing')

    def test_demo_persists_and_replay_does_not_duplicate(self):
        identity = self.runtime.create('demo', 'test')
        first = self.runtime.advance(identity)
        second = Runtime(Store(self.temp.name)).advance(identity)
        self.assertEqual(first, second)
        self.assertEqual(first['state'], 'completed')
        self.assertTrue(first['result']['synthetic'])
        self.assertEqual(len(first['events']), 3)

    def test_missing_checkout_does_not_register_placeholder(self):
        self.assertIsNone(self.runtime.baseline)
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM versions").fetchone()[0], 0)

    def test_claim_is_exclusive(self):
        identity = self.runtime.create('demo', 'test')
        self.assertTrue(self.store.transition(identity, 'queued', 'preparing', {}))
        self.assertFalse(self.store.transition(identity, 'queued', 'preparing', {}))

    def test_delete_task_cleans_only_its_records_and_workspace(self):
        version = self.store.version({"agent_id":"precision","execution_files":{}})
        task = self.store.create("precision", "sample", version, workflow=True)
        other = self.store.create("precision", "sample", version)
        path = self.store.root / "runs" / task
        path.mkdir(parents=True)
        (path / "report.html").write_text("report")
        with self.assertRaises(ValueError):
            self.store.delete_task(task)
        self.assertTrue(path.exists())
        with self.store.connect() as c:
            c.execute("UPDATE tasks SET state='completed' WHERE id=?", (task,))
            c.execute("UPDATE precision_workflows SET active=0 WHERE task_id=?", (task,))
        self.store.delete_task(task)
        self.assertFalse(path.exists())
        self.assertEqual(self.store.get(other)["version"], version)
        with self.store.connect() as c:
            for table, key in [("tasks", "id"), ("events", "task_id"), ("precision_workflows", "task_id")]:
                self.assertIsNone(c.execute(f"SELECT 1 FROM {table} WHERE {key}=?", (task,)).fetchone())

    def test_delete_task_retries_session_cleanup_before_removing_records(self):
        from unittest.mock import Mock
        task = self.runtime.create('demo', 'sample')
        client = Mock(url='http://localhost:1234')
        client.session_path.return_value = '/api/session/ses_test'
        self.store.transition(task, 'queued', 'completed', {'session_id':'ses_test','engine_url':client.url})
        client.request.side_effect = [RuntimeError('offline'), {}]
        with self.assertRaisesRegex(RuntimeError, 'offline'):
            self.store.delete_task(task, client)
        self.assertEqual(self.store.get(task)['result']['session_id'], 'ses_test')
        self.store.delete_task(task, client)
        client.request.assert_called_with('DELETE', '/api/session/ses_test')

    def test_version_lineage_does_not_mutate_baseline(self):
        parent = self.runtime.baseline_for('demo')
        child = self.store.version({'instructions': 'new'}, parent)
        identity = self.runtime.create('demo', 'test')
        self.assertEqual(self.store.get(identity)['version'], self.runtime.adopted('demo'))
        self.assertNotEqual(child, parent)
        with self.assertRaises(ValueError):
            self.store.version({}, 'missing')

    def test_unknown_task_and_path_traversal_rejected(self):
        for slug in ('../secret', 'missing'):
            with self.assertRaises(ValueError):
                self.runtime.create('precision', slug)


if __name__ == '__main__':
    unittest.main()
