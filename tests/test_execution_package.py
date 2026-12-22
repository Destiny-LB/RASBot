import unittest

from rasbot.precision.package import validate_files


class PackageTests(unittest.TestCase):
    def test_invalid_paths_and_python_rejected(self):
        for name, code in [('scripts/../escape.py', 'x=1'), ('scripts\\escape.py', 'x=1'),
                           ('C:/escape.py', 'x=1'), ('.git/config', 'x=1'),
                           ('tasks/a.py', 'x=1'), ('scripts/a.py', 'def broken('),
                           ('atk_queue/worker.py', 'pass'), ('.atk_queue/jobs/test.json', '{}'),
                           ('TASKS/a.py', 'pass'), ('ATK_QUEUE/worker.py', 'pass'),
                           ('../escape.md', 'changed')]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_files({name: code})
