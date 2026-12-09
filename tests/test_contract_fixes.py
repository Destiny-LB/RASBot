import tempfile
import unittest
from pathlib import Path
from rasbot.precision.package import asset_changes, materialize
from rasbot.precision.development.sources import collect
from rasbot.evolution.runner import trajectory


class ContractFixTests(unittest.TestCase):
    def test_unedited_skill_round_trips_through_candidate_development(self):
        from rasbot.precision.agent import PrecisionAgent
        files = {'openskill/01_generate_test_rules.md':
                 '$GENERATE_DIR/interfaces/constraints.md\r\n$REPO_ROOT/scripts/example.py\r\n'}
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / 'package'
            written = materialize(package, files)
            self.assertEqual(collect(package, list(files)), files)
            dev = {}
            PrecisionAgent(Path(tmp)).bind_development_parent(dev, files)
            self.assertEqual(dev['parent_file_hashes'], written)

    def test_asset_diff_survives_trajectory(self):
        changes = asset_changes({'modified': 'a', 'deleted': 'b'}, {'modified': 'c', 'added': 'd'})
        self.assertEqual(changes, {'added': ['added'], 'modified': ['modified'], 'deleted': ['deleted']})
        task = {'id': 'x', 'slug': 'sample', 'state': 'validation_failed', 'events': [],
                'result': {'validation': {'passed': False, 'asset_changes': changes}}}
        self.assertEqual(trajectory(task)['validation']['asset_changes'], changes)
