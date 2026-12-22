import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from rasbot.core import Store
from rasbot.precision.execution import archive
from rasbot.precision.execution.driver import adopted_execution_tree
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
            frozen_digests = set()
            for version,files in ((base,initial),(candidate,candidate_files),(descendant,candidate_files)):
                for frozen in (None,frozen_root/'fixed/sample'):
                    target=root/(version+('-frozen' if frozen else '-live'))
                    adopted_execution_tree(repo,target,files,'sample',frozen,source_paths=store.versions.source_paths(version))
                    for name,content in files.items(): self.assertEqual((target/name).read_text(),content)
                    self.assertEqual((target/'custom/removed.yaml').exists(),version==base)
                    self.assertEqual((target/runnable).read_text(),'pass')
                    self.assertEqual((target/'reference.txt').read_text(),'fixed reference')
                    run = dict(harness=version, execution_directory=target, fixed_inputs=frozen)
                    if not frozen:
                        run['source_hashes'] = archive.input_hashes(target, 'sample', store.versions.source_paths(version))
                        self.assertEqual(set(run['source_hashes']), {runnable, 'reference.txt'})
                    reference, _ = archive.shared_inputs(store, run, 'sample')
                    if frozen:
                        frozen_digests.add(reference)
                    if version != base:
                        restored = target / 'custom/removed.yaml'
                        restored.write_text('original')
                        with self.assertRaisesRegex(ValueError, 'Deleted execution source restored'):
                            archive.shared_inputs(store, run, 'sample')
                        restored.unlink()
                    (target/'custom/changed.txt').write_text('tampered')
                    with self.assertRaisesRegex(ValueError, 'Versioned execution source changed'):
                        archive.shared_inputs(store, run, 'sample')
                    (target/'custom/changed.txt').write_text(files['custom/changed.txt'])
                    (target/'reference.txt').write_text('tampered')
                    with self.assertRaisesRegex(ValueError, 'Fixed execution source changed'):
                        archive.shared_inputs(store, run, 'sample')
                    (target/'reference.txt').write_text('fixed reference')
            self.assertEqual(len(frozen_digests), 1)
            shadowed = frozen_root/'fixed/sample/custom/changed.txt'
            shadowed.write_text('tampered original')
            with self.assertRaisesRegex(ValueError, 'Frozen reference changed'):
                archive.shared_inputs(store, run, 'sample')
            shadowed.write_text('original')
            self.assertEqual((repo/'custom/removed.yaml').read_text(),'original')
            self.assertEqual((repo/'docs/trigger_library.md').read_text(),'original library')
            frozen = frozen_root/'fixed/sample'
            (frozen/runnable).write_text('changed after freeze')
            with self.assertRaisesRegex(ValueError, 'Fixed execution source changed'):
                adopted_execution_tree(repo, root/'tampered', candidate_files, 'sample', frozen)

    def test_reject_unregistered_sources_but_allow_runtime_artifacts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            store = Store(root / "state")
            files = {"lib/util.py": "pass"}
            version = store.version({"execution_files": files})
            tree = root / "execution"
            (tree / "lib").mkdir(parents=True)
            (tree / "lib/util.py").write_text("pass")
            run = dict(harness=version, execution_directory=tree, source_hashes={})
            for name in ("scripts/__pycache__/foo.cpython-314.pyc", "scripts/run.log",
                         "tasks/sample/02_atk_run/atk_run_config.json", "outputs/results.json"):
                path = tree / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"{}")
            archive.shared_inputs(store, run, "sample")
            for name in ("scripts/common/post_start.py", "openskill/extra.md",
                         "lib/extra.yaml", "other/helper.py"):
                with self.subTest(name=name):
                    path = tree / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"pass")
                    with self.assertRaisesRegex(ValueError, "Unregistered execution source"):
                        archive.shared_inputs(store, run, "sample")
                    path.unlink()

    def test_case_only_rename_and_override_use_local_path_semantics(self):
        from rasbot.precision.package import validate_files
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            repo = root / "repo"
            (repo / "lib").mkdir(parents=True)
            (repo / "lib/HELPER.py").write_text("original")
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            store = Store(root / "state")
            base = store.version({"execution_files": {"scripts/common/MyHelper.py": "pass"}})
            files = {"scripts/common/myhelper.py": "pass", "lib/helper.py": "candidate"}
            version = store.version({"execution_files": files}, base)
            paths = store.versions.source_paths(version)
            freeze_trial_inputs(repo, root, "sample")
            for frozen in (None, root / "fixed/sample"):
                tree = root / ("frozen" if frozen else "live")
                adopted_execution_tree(repo, tree, files, "sample", frozen, source_paths=paths)
                self.assertEqual((tree / "lib/helper.py").read_text(), "candidate")
                run = dict(harness=version, execution_directory=tree, fixed_inputs=frozen,
                           source_hashes=archive.input_hashes(tree, "sample", paths))
                archive.shared_inputs(store, run, "sample")
                if Path("A") != Path("a"):
                    self.assertEqual((tree / "lib/HELPER.py").read_text(), "original")
                else:
                    self.assertEqual(run["source_hashes"], {})
                    with self.assertRaisesRegex(ValueError, "same local path"):
                        validate_files(dict(files, **{"lib/HELPER.py": "other"}))

    def test_sibling_versions_do_not_change_current_ownership(self):
        with tempfile.TemporaryDirectory() as folder:
            store=Store(Path(folder))
            base=store.version({'execution_files':{'base.py':'pass'}})
            store.version({'execution_files':{'sibling.py':'pass'}},base)
            current=store.version({'execution_files':{'current.py':'pass'}},base)
            self.assertEqual(store.versions.source_paths(current),{'base.py','current.py'})
            with self.assertRaisesRegex(ValueError,'Missing'):
                store.versions.source_paths('missing-version')
