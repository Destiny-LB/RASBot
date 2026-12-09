import tempfile
import unittest
from pathlib import Path
from rasbot import source_package as generic
from rasbot.precision import package as precision


class GenericPackageTests(unittest.TestCase):
    def test_non_precision_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/'package'
            files = {'policies/recovery.yaml': 'retry: 2', 'agents/controller.txt': 'execute recovery'}
            source_hashes = generic.materialize(root, files)
            self.assertEqual(source_hashes, generic.hashes(files))
            for name, content in files.items():
                self.assertEqual((root / name).read_text(encoding='utf8'), content)
            self.assertEqual(precision.validate_files(files), files)

    def test_generic_layer_does_not_rewrite_domain_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/'package'
            content = '$REPO_ROOT/scripts/tool interfaces/constraints.md'
            generic.materialize(root, {'instruction.txt': content})
            self.assertEqual((root/'instruction.txt').read_text(), content)

    def test_path_escape_rejected(self):
        for name in ('.', '../outside', '/absolute', 'C:/absolute', 'a/../b'):
            with self.assertRaises(ValueError): generic.validate_files({name: 'data'})
