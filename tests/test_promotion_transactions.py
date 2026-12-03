import unittest
import sqlite3
import tempfile
from pathlib import Path
import test_evolution
from rasbot.source_package import hashes
from rasbot.precision.development.sources import observe


class PromotionTests(unittest.TestCase):
    setUp = test_evolution.EvolutionTests.setUp
    proposal = test_evolution.EvolutionTests.proposal

    def test_commit_failure_rolls_back_champion_and_can_resume(self):
        r = self.proposal(self.evo.create([], ['sample','holdout'], self.model, evolution_goal='Improve diagnostic coverage'))
        with self.runtime.store.connect() as c:
            c.execute("CREATE TRIGGER fail_commit BEFORE UPDATE ON evolution_runs WHEN json_extract(NEW.body, '$.state') = 'promoted' BEGIN SELECT RAISE(ABORT, 'simulated crash'); END")
        r.update(state='promoted', decision={'basis':'paired_native_suite'})
        with self.assertRaises(sqlite3.IntegrityError): self.evo.save(r, adopt=True)
        self.assertEqual(self.evo.get(r['id'])['state'], 'native_cell')
        self.assertNotEqual(self.runtime.adopted('precision'), r['candidate'])
        with self.runtime.store.connect() as c: c.execute('DROP TRIGGER fail_commit')
        self.assertEqual(self.evo.save(r, adopt=True)['state'], 'promoted')
        self.assertEqual(self.runtime.adopted('precision'), r['candidate'])

class EvidenceTests(unittest.TestCase):
    def test_proposal_only_edit_is_in_full_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'scripts/generation';p.mkdir(parents=True);(p/'helper.py').write_text('print(2)')
            result=observe({'package':tmp, 'parent_file_hashes':hashes({'scripts/generation/helper.py':'print(1)'}),
                            'initial_file_hashes':hashes({'scripts/generation/helper.py':'print(2)'})})
            self.assertEqual(result['components'], ['scripts'])
            self.assertEqual(result['development_delta']['paths'], [])
