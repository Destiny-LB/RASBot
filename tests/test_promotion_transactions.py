import unittest
import sqlite3
import test_evolution
from rasbot.source_package import hashes
from rasbot.precision.development.sources import observe


class PromotionTests(unittest.TestCase):
    setUp = test_evolution.EvolutionTests.setUp
    deliver_candidate = test_evolution.EvolutionTests.deliver_candidate

    def test_commit_failure_rolls_back_champion_and_can_resume(self):
        r = self.deliver_candidate(self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve diagnostic coverage'))
        with self.runtime.store.connect() as c:
            c.execute("CREATE TRIGGER fail_commit BEFORE UPDATE ON evolution_runs WHEN json_extract(NEW.body, '$.state') = 'promoted' BEGIN SELECT RAISE(ABORT, 'simulated crash'); END")
        r.update(state='promoted', decision={'basis':'native-dfj-redlines'})
        with self.assertRaises(sqlite3.IntegrityError): self.evo.save(r, adopt=True)
        self.assertEqual(self.evo.get(r['id'])['state'], 'native_cell')
        self.assertNotEqual(self.runtime.adopted('precision'), r['candidate'])
        with self.runtime.store.connect() as c: c.execute('DROP TRIGGER fail_commit')
        self.assertEqual(self.evo.save(r, adopt=True)['state'], 'promoted')
        self.assertEqual(self.runtime.adopted('precision'), r['candidate'])

class EvidenceTests(unittest.TestCase):
    def test_initial_candidate_edit_is_in_full_diff(self):
        name = 'scripts/generation/helper.py'
        initial = hashes({name: 'print(2)'})
        dev = {'parent_file_hashes': hashes({name: 'print(1)'}), 'initial_file_hashes': initial}
        result = observe(dev, initial)
        self.assertEqual(result['components'], ['scripts'])
        self.assertEqual(result['development_delta']['paths'], [])
