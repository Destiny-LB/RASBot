import unittest
import sqlite3
import json
from pathlib import Path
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

    def test_scorecard_survives_champion_change_and_reaches_next_development(self):
        from rasbot.evolution import evaluation
        from rasbot.precision.promotion import decide

        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve coverage')
        run['candidate'] = 'trial-version'
        with self.runtime.store.connect() as c:
            c.execute('INSERT INTO champions VALUES(?, ?)', ('precision', 'other-version'))
        scorecard = dict(schema='precision-benchmark', pairs=[dict(slug='holdout', semantic_points=['boundary'])],
                         breakdown={}, q={'baseline': 70, 'candidate': 80}, e=100, g=8,
                         efficiency_reason=None, issues=[], red_lines=[])
        result = evaluation.finish(self.evo, run, verify=None, score=lambda _: scorecard, decide=decide)
        card = Path(run['root']) / 'benchmark-scorecard.json'
        self.assertEqual(result['state'], 'inconclusive')
        self.assertEqual(self.runtime.adopted('precision'), 'other-version')
        archived = json.loads(card.read_text(encoding='utf8'))
        self.assertEqual(archived, self.evo.get(run['id'])['decision'])
        self.assertEqual({key: archived[key] for key in scorecard}, scorecard)
        self.assertEqual((archived['state'], archived['reason']), (result['state'], result['reason']))
        with self.runtime.store.connect() as c:
            c.execute('DELETE FROM champions WHERE domain=?', ('precision',))
        next_run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Review independent coverage')
        development = self.evo.tick(next_run['id'])['development']
        entry, = json.loads(Path(development['history_index']).read_text(encoding='utf8'))
        self.assertEqual((entry['run_id'], entry['scorecard_path']), (run['id'], str(card)))

class EvidenceTests(unittest.TestCase):
    def test_initial_candidate_edit_is_in_full_diff(self):
        name = 'scripts/generation/helper.py'
        initial = hashes({name: 'print(2)'})
        dev = {'parent_file_hashes': hashes({name: 'print(1)'}), 'initial_file_hashes': initial}
        result = observe(dev, initial)
        self.assertEqual(result['components'], ['scripts'])
        self.assertEqual(result['development_delta']['paths'], [])
