import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from rasbot.core import Store
from rasbot.precision.execution.driver import adopted_execution_tree, version_source_paths
from rasbot.precision.evaluation.protocol import freeze_trial_inputs


class VersionLoadingTests(unittest.TestCase):
    def test_add_edit_delete_survive_live_and_frozen_loading_and_descendants(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve(); repo=root/'repo'; repo.mkdir()
            runnable = 'tasks/sample/02_atk_run/atk_runnable/executor.py'
            original={'custom/removed.yaml':'original', 'custom/changed.txt':'original',
                      'docs/trigger_library.md':'original library', runnable:'pass', 'reference.txt':'fixed reference'}
            for name,content in original.items():
                path=repo/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text(content)
            subprocess.run(['git','init','-q',str(repo)],check=True)
            store=Store(root/'state')
            initial={'custom/removed.yaml':'baseline','custom/changed.txt':'baseline'}
            base=store.version({'execution_files':initial})
            candidate_files={'custom/changed.txt':'candidate', 'new/location.cfg':'added',
                             'docs/trigger_library.md':'candidate library'}
            candidate=store.version({'execution_files':candidate_files},base)
            descendant=store.version({'execution_files':candidate_files,'name':'descendant'},candidate)
            frozen_root=root/'experiment';freeze_trial_inputs(repo,frozen_root,'sample')
            # The fixed snapshot really contains the deleted file: loading must exclude it.
            self.assertTrue((frozen_root/'fixed/sample/custom/removed.yaml').is_file())
            for version,files in ((base,initial),(candidate,candidate_files),(descendant,candidate_files)):
                for frozen in (None,frozen_root/'fixed/sample'):
                    target=root/(version+('-frozen' if frozen else '-live'))
                    adopted_execution_tree(repo,target,files,'sample',frozen,source_paths=version_source_paths(store,version))
                    for name,content in files.items(): self.assertEqual((target/name).read_text(),content)
                    self.assertEqual((target/'custom/removed.yaml').exists(),version==base)
                    self.assertEqual((target/runnable).read_text(),'pass')
                    self.assertEqual((target/'reference.txt').read_text(),'fixed reference')
            self.assertEqual((repo/'custom/removed.yaml').read_text(),'original')
            self.assertEqual((repo/'docs/trigger_library.md').read_text(),'original library')
            frozen = frozen_root/'fixed/sample'
            (frozen/runnable).write_text('changed after freeze')
            with self.assertRaisesRegex(ValueError, 'Fixed execution source changed'):
                adopted_execution_tree(repo, root/'tampered', candidate_files, 'sample', frozen)

    def test_sibling_versions_do_not_change_current_ownership(self):
        with tempfile.TemporaryDirectory() as folder:
            store=Store(Path(folder))
            base=store.version({'execution_files':{'base.py':'pass'}})
            store.version({'execution_files':{'sibling.py':'pass'}},base)
            current=store.version({'execution_files':{'current.py':'pass'}},base)
            self.assertEqual(version_source_paths(store,current),{'base.py','current.py'})
            with self.assertRaisesRegex(ValueError,'Missing'):
                version_source_paths(store,'missing-version')
