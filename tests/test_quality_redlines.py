"""Per-round capability checks for Precision promotion."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from rasbot.precision import promotion
from rasbot.precision.evaluation import protocol


def scorecard(before, after):
    return dict(q=dict(baseline=before, candidate=after), g=0.8 * (after - before) + 15,
                red_lines=[], issues=[], efficiency_reason=None)


class QualityRedLines(unittest.TestCase):
    def finish(self, card, limit=5):
        run = dict(agent_id='precision', policy=dict(max_q_drop=limit), trials=[], benchmark={})

        def save(run, event, adopt):
            self.assertEqual(adopt, run['state'] == 'promoted')
            return run['decision']

        # No history store is needed to evaluate a round.
        with patch.object(protocol, 'score', return_value=card):
            return protocol.finish(SimpleNamespace(save=save), run)

    def test_each_round_uses_its_own_baseline(self):
        for before, after in [(90, 86), (86, 82), (82, 77)]:
            with self.subTest(before=before, after=after):
                result = self.finish(scorecard(before, after))
                self.assertEqual(result['state'], 'promoted')
                self.assertEqual(result['red_lines'], [])

    def test_positive_gain_cannot_override_a_single_round_drop(self):
        result = self.finish(scorecard(86, 80))
        self.assertGreater(result['g'], 0)
        self.assertEqual(result['state'], 'rejected')
        self.assertEqual(result['red_lines'], [
            dict(rule='baseline_q_drop', reference_q=86, candidate_q=80, drop=6, limit=5)
        ])

    def test_policy_threshold_and_roundoff(self):
        for value in ('nan', 'inf', '-1', '101', 'bad'):
            with patch.dict(os.environ, RASBOT_PRECISION_MAX_Q_DROP=value), self.assertRaises(ValueError):
                promotion.configured_max_q_drop()
        with patch.dict(os.environ, RASBOT_PRECISION_MAX_Q_DROP='3.5'):
            self.assertEqual(promotion.configured_max_q_drop(), 3.5)
            self.assertEqual(self.finish(scorecard(90, 86), limit=5)['state'], 'promoted')
        self.assertEqual(self.finish(scorecard(90, 85 - 1e-14))['state'], 'promoted')
        self.assertEqual(self.finish(scorecard(90, 85 - 1e-8))['state'], 'rejected')
        self.assertEqual(self.finish(scorecard(90, 90), limit=0)['state'], 'promoted')
        self.assertEqual(self.finish(scorecard(90, 89), limit=0)['state'], 'rejected')
