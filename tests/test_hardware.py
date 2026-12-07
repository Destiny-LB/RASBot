import unittest
from unittest.mock import patch
from rasbot.precision.hardware.atk_queue import case_results


class HardwareTests(unittest.TestCase):
    def test_incomplete_and_duplicate_reports_do_not_count(self):
        row = "| id_7 | accuracy |\n| gpu_ref |  | True |\n"
        self.assertEqual(case_results(row, [7, 8]), {7: True, 8: "missing"})
        self.assertEqual(case_results(row + row, [7]), {7: "ambiguous"})
        self.assertEqual(case_results(row.replace("True", "-"), [7]), {7: "ambiguous"})
        self.assertEqual(case_results(row, [8]), {8: "missing"})

    def test_receipt_timeout_retries_only_the_same_read(self):
        from rasbot.precision.hardware.atk_queue import Queue
        q=Queue(dict(root='/work',bridge='bridge',queue_role='jump'))
        command='cat .atk_queue/completed/job.json'
        with patch.object(q,'execute',side_effect=[TimeoutError(),EOFError(),ConnectionError(),b'receipt']) as execute, patch('rasbot.precision.hardware.atk_queue.time.sleep'):
            self.assertEqual(q.read_remote(command),b'receipt')
            self.assertEqual([call.args for call in execute.call_args_list],[(command,)]*4)
        with patch.object(q,'execute',side_effect=TimeoutError) as execute, patch('rasbot.precision.hardware.atk_queue.time.sleep'):
            with self.assertRaises(TimeoutError):
                q.read_remote(command)
            self.assertEqual(execute.call_count, 4)
        with patch.object(q,'execute',side_effect=[b'',b'receipt']) as execute, patch('rasbot.precision.hardware.atk_queue.time.sleep'):
            self.assertEqual(q.read_remote(command, require_output=True), b'receipt')
            self.assertEqual([call.args for call in execute.call_args_list], [(command,)]*2)
