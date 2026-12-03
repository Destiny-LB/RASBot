import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from rasbot.precision.hardware.replay import replay


class ReplayTests(unittest.TestCase):
    def test_independent_receipt_and_case_verdict(self):
        for passed, image, expected in [(False, "same", "reproduced_with_reference_runner"),
                                        (True, "same", "not_reproduced"),
                                        (False, "different", "unverified")]:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                queue = Mock(cfg={"root": "/repo"})
                source = dict(job_id="original", workspace="/original", image="same",
                              server="server", benchmark_mode="single",
                              test_suite_json="02_atk_run/atk_input/test_suite.atk.json")
                fresh = dict(source, job_id="rasbot-replay-test", status="completed",
                             workspace="/repo/.runs/rasbot-replay-test", image=image,
                             output_index=0, result_exit_code=0)
                row = {"id": 42, "inputs": []}
                digest = hashlib.sha256(json.dumps([row]).encode()).hexdigest().encode()
                queue.execute.side_effect = [json.dumps([row]).encode(), b"yes", b"", b"",
                                             json.dumps(fresh).encode(), digest,
                                             f"| id_42 | accuracy |\n| gpu_ref |  | {passed} |\n".encode()]
                result = replay(queue, Path(tmp), "test", "/checkout", "abs", source, 42)
                self.assertEqual(result["status"], expected)
                self.assertFalse(result["root_cause_confirmed"])
                self.assertEqual(json.loads((Path(tmp) / "case.json").read_bytes()), [row])
