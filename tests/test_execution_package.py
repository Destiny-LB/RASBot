from pathlib import Path
import unittest

from rasbot.precision.package import validate_files, materialize, intact


class PackageTests(unittest.TestCase):
    def test_invalid_paths_and_python_rejected(self):
        for name, code in [('scripts/../escape.py', 'x=1'), ('scripts\\escape.py', 'x=1'),
                           ('C:/escape.py', 'x=1'), ('.git/config', 'x=1'),
                           ('tasks/a.py', 'x=1'), ('scripts/a.py', 'def broken('),
                           ('../escape.md', 'changed')]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_files({name: code})

    def test_materialization_and_tamper_detection(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / 'package'
            expected = materialize(target, {'scripts/generation/helper.py': 'print(1)\n'})
            self.assertTrue(intact(target, expected))
            (target / 'scripts/generation/helper.py').write_text('print(2)')
            self.assertFalse(intact(target, expected))
