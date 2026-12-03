import tempfile,unittest
from pathlib import Path
from rasbot.core import Store
from rasbot.runtime import Runtime
from rasbot.precision.package import CORE,SCOPE,snapshot,editable,apply_changes,materialize,materialize_references,intact,references_intact
from rasbot.precision.development.sources import collect
from rasbot.precision.development.toolchain import prepare as prepare_workspace

PREP='''import argparse,shutil
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--source-dir');p.add_argument('--workspace-root');a=p.parse_args()
w=Path(a.workspace_root)/'workspace';shutil.copytree(a.source_dir,w);print(w.resolve())
'''
class ScopeTests(unittest.TestCase):
 def setUp(self):
  tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name);self.repo=self.root/'repo'
  for name in CORE:
   p=self.repo/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('pass\n' if name.endswith('.py') else 'original '+name,encoding='utf8')
  (self.repo/'scripts/create_workspace.py').write_text(PREP)
  (self.repo/'prompts/generate_prompt__repo_version_DS_aclnnName.py').write_text("from pathlib import Path\nprint('VERSIONED GUIDANCE '+(Path(__file__).parent/'prompt_template.md').read_text())\n")
  task=self.repo/'tasks/sample'
  for name,value in {'01_generate/src/kernel.cpp':'source','01_generate/interfaces/schema.md':'fixed schema','01_generate/submission/test_suite.template.json':'[]','02_atk_run/atk_runnable/run.py':'pass','02_atk_run/atk_run_config.json':'{"max_cases":1000}'}.items():
   p=task/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text(value)
  (self.repo/'prompts/sample.md').write_text('FIXED TASK FACTS')
  self.runtime=Runtime(Store(self.root/'state'),self.repo)
 def version(self,changes=None):
  files=apply_changes(snapshot(self.repo),changes or {})
  return self.runtime.store.version({'agent_id':'precision','execution_scope':SCOPE,'execution_files':files})
 def test_scope_is_13_and_excludes_infrastructure(self):
  self.assertEqual(len(CORE),13);self.assertEqual(set(snapshot(self.repo)),CORE)
  for name in ('atk_queue/core.py','tasks/a/config.json','ops/run.sh','offline/image.tar','scripts/verify_precision_report.py','openskill/04_validate_ground_truth.md','scripts/new_root.py'):
   self.assertFalse(editable(name))
   with self.assertRaises(ValueError):apply_changes({}, {name:'pass'})
 def test_auxiliary_delete_and_core_protection(self):
  files=snapshot(self.repo);files=apply_changes(files,{'scripts/common/__init__.py':'','scripts/common/helper.py':'x=1','prompts/fragments/notes.md':'notes'})
  package=self.root/'package';materialize(package,files)
  (package/'scripts/common/helper.py').unlink()
  self.assertNotIn('scripts/common/helper.py',collect(package,list(files),{}))
  with self.assertRaises(ValueError):apply_changes(files,{'openskill/02_run_atk_verification.md':None})
 def test_candidate_docs_are_not_fixed_references(self):
  files=apply_changes(snapshot(self.repo),{'docs/trigger_library.md':'candidate risk knowledge'})
  package=self.root/'package';expected=materialize(package,files);refs=materialize_references(package,self.repo,'sample')
  self.assertNotIn('docs/trigger_library.md',refs);self.assertTrue(intact(package,expected,refs));self.assertTrue(references_intact(package,refs))
  (package/'docs/trigger_library.md').write_text('edited')
  self.assertFalse(intact(package,expected,refs));self.assertEqual((self.repo/'docs/trigger_library.md').read_text(),'original docs/trigger_library.md')
 def test_preparation_can_choose_private_workspace_case_count(self):
  code=PREP+"(w/'02_atk_run/atk_run_config.json').write_text('{\"max_cases\":1}')\n"
  files=apply_changes(snapshot(self.repo),{'scripts/create_workspace.py':code})
  workspace, _ = prepare_workspace(self.runtime, 'sample', self.root / 'preparation', files)
  self.assertEqual((Path(workspace)/'02_atk_run/atk_run_config.json').read_text(), '{"max_cases":1}')
 def test_development_exposes_prompt_assets_without_choosing_one(self):
  import json
  from rasbot.precision.development.workspace import prepare
  source={'slug':'sample','version':self.version()}
  version=self.version({'scripts/create_workspace.py':PREP+"(w/'origin').write_text('proposed')\n",
                        'prompts/prompt_template.md':'PROPOSED TEMPLATE'})
  with self.runtime.store.connect() as db:
   body=json.loads(db.execute('SELECT body FROM versions WHERE id=?',(version,)).fetchone()[0])
  dev=prepare(self.runtime.registry.get('precision'),self.runtime,source,self.root/'dev',body)
  self.assertEqual((Path(dev['workspace'])/'origin').read_text(),'proposed')
  package=Path(dev['package'])
  self.assertEqual((package/'prompts/prompt_template.md').read_text(),'PROPOSED TEMPLATE')
  self.assertEqual((package/'prompts/sample.md').read_text(),'FIXED TASK FACTS')
  self.assertNotIn('task_facts',dev)
  (package/'prompts/sample.md').write_text('changed')
  self.assertFalse(references_intact(package,dev['reference_files']))
  self.assertFalse((Path(dev['reference'])/'docs/trigger_library.md').exists())
