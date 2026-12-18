"""ScatterAdd report formats share one device-backed anomaly judge."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from rasbot.precision.benchmark import capability
from rasbot.precision.benchmark.observations import measure
from rasbot.precision.execution import archive, reports
from rasbot.precision.evaluation.verification import bind_archive
from rasbot.precision.evaluation.verification import verify_cell


class ScatterReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store_root = Path(tmp.name).resolve()
        self.root = self.store_root / 'runs/trial/workspace' / reports.SLUG
        self.folder = self.root / '03_report'
        self.folder.mkdir(parents=True)
        self.row = dict(id=911,aclnn_name='ScatterAdd',inputs=[
            dict(name='self',dtype='fp32',shape=[97],range_values=[2**24,2**24]),
            dict(name='dim',range_values=-1),dict(name='index',dtype='int32',shape=[95],range_values=[95,95]),
            dict(name='src',dtype='fp32',shape=[95],range_values=[1,1])])
        self.outputs = {'911': {'0': dict(count=97, min=2**24, max=2**24)}}
        self.text = '任务状态：FAULT\n精度超阈用例：911 均方根误差比例为95，超过阈值1.2'
        self.md = self.folder / 'precision_fault_report.md'

    def test_native_collection_scores_frozen_markdown_without_json(self):
        slug = reports.SLUG
        fixed = self.root / 'frozen' / slug
        fixed.mkdir(parents=True)
        (fixed.parent / (slug+'.json')).write_text('{}')
        native = '02_atk_run/atk_input/test_suite.atk.json'
        for name, value in [('02_atk_run/atk_run_config.json',{}), (native,[self.row]),
                            ('01_generate/submission/test_suite.json',[dict(self.row, id=111)])]:
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(value))
        self.md.write_text(self.text, encoding='utf8')
        store = MagicMock(root=self.store_root)
        store.versions.load.return_value = dict(execution_files={})
        run = dict(workspace=str(self.root), execution_directory=str(fixed), fixed_inputs=str(fixed), harness='v',
                   jobs=['formal'], queue_route={}, remote_workspace='/work')
        trial = dict(slug=slug, task_id='trial')
        receipt = dict(job_id='formal', workspace='/work', status='completed', result_exit_code=0,
                       test_suite_json=native, output_index=0, submitted_at='2026-01-01T12:00:00')
        with patch('rasbot.precision.package.snapshot', return_value={}), patch('rasbot.precision.execution.archive.Queue') as queue:
            queue.return_value.execute.side_effect = [b'queue',json.dumps([self.row]).encode(),b'',json.dumps(self.outputs).encode(),json.dumps({'911':[dict(metric='均方根误差比例',value=95,threshold=1.2)]}).encode()]
            queue.return_value.read_remote.return_value = b'{"invalid":[],"failed":[]}\n| id_911 |\n| cpu_ref | test | False |\n'
            folder = archive.evidence_directory(store, 'trial')
            folder.mkdir()
            (folder / 'receipt-formal.json').write_text(json.dumps(receipt))
            record = dict(trial)
            archive.collect_files(store, run, record, folder)
            record['files'] = {p.name: archive.digest(p) for p in folder.iterdir()}
            result = bind_archive(folder, self.root, record, trial)
        trial['evaluation_result'] = result
        self.md.write_text('changed after collection')
        self.assertIn(reports.ARCHIVE, trial['evaluation_hashes'])
        trial.update(shared_inputs_sha256=trial['evaluation_hashes']['shared-inputs.sha256'], role='candidate')
        store.get.return_value = dict(result=result, version='v')
        verify_cell(SimpleNamespace(store=store), dict(candidate='v'), trial)
        trial['review'] = dict(state='failed', error='评审不可用')
        obs = measure('scatteradd',trial)
        self.assertEqual(obs['review_error'], '评审不可用')
        self.assertNotIn('reading', obs)
        self.assertEqual(capability.score(obs,dict(kind='known_defect',mandatory=True))['discovery'], 25)
        Path(trial['report_path']).write_text('{}')
        with self.assertRaisesRegex(ValueError, '指纹'):
            verify_cell(SimpleNamespace(store=store), dict(candidate='v'), trial)
