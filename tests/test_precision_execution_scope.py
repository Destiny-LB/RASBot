import subprocess
import tempfile,unittest
import os
from pathlib import Path
from rasbot.core import Store
from rasbot.runtime import Runtime
from rasbot.precision.package import CORE,SCOPE,initial_snapshot,is_initial_source,validate_files,materialize
from rasbot.precision.development.sources import collect
from rasbot.precision.execution.driver import prepare_workspace

PREP='''import argparse,shutil
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--source-dir');p.add_argument('--workspace-root');a=p.parse_args()
w=Path(a.workspace_root)/'workspace';shutil.copytree(a.source_dir,w);print(w.resolve())
'''
class ScopeTests(unittest.TestCase):
 @unittest.skipUnless(os.name == 'nt', 'Git for Windows registration')
 def test_registered_git_used_when_service_path_has_no_git(self):
  from unittest.mock import patch, MagicMock
  from rasbot.precision.package import git_executable
  with tempfile.TemporaryDirectory() as tmp:
   git = Path(tmp) / 'Git' / 'cmd' / 'git.exe'
   git.parent.mkdir(parents=True)
   git.touch()
   with patch('shutil.which', return_value=None), patch('winreg.OpenKey', return_value=MagicMock()), \
        patch('winreg.QueryValueEx', return_value=(str(git.parent.parent), 1)):
    self.assertEqual(git_executable(), str(git))
    git.unlink()
    with self.assertRaisesRegex(ValueError, '找不到 Git'):
     git_executable()

 def setUp(self):
  tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name);self.repo=self.root/'repo'
  subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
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
  files=validate_files({**initial_snapshot(self.repo), **(changes or {})})
  return self.runtime.store.version({'agent_id':'precision','execution_scope':SCOPE,'execution_files':files})
 def test_scope_is_13_and_excludes_infrastructure(self):
  self.assertEqual(len(CORE),13);self.assertEqual(set(initial_snapshot(self.repo)),CORE)
  for name in ('atk_queue/core.py','tasks/a/config.json','ops/run.sh','offline/image.tar','scripts/verify_precision_report.py','openskill/04_validate_ground_truth.md','scripts/new_root.py'):
   self.assertFalse(is_initial_source(name))
   if name.startswith(('tasks/', 'atk_queue/')):
    with self.assertRaises(ValueError):validate_files({name:'pass'})
   else:self.assertEqual(validate_files({name:'pass'}),{name:'pass'})
 def test_auxiliary_delete_and_core_protection(self):
  files=initial_snapshot(self.repo);files=validate_files({**files,'scripts/common/__init__.py':'','scripts/common/helper.py':'x=1','prompts/fragments/notes.md':'notes'})
  package=self.root/'package';materialize(package,files)
  (package/'scripts/common/helper.py').unlink()
  self.assertNotIn('scripts/common/helper.py',collect(package,list(files)))
  (package/'openskill/02_run_atk_verification.md').unlink()
  with self.assertRaises(ValueError):collect(package,list(files))
 def test_execution_prepares_workspace_with_task_config(self):
  from unittest.mock import patch
  run = {'root': str(self.runtime.store.root/'runs'/'trial'), 'trials': [{'slug': 'sample'}]}
  with patch('rasbot.precision.execution.driver.subprocess.run', wraps=subprocess.run) as command:
   workspace = prepare_workspace(self.repo, run)
  command.assert_called_once()
  self.assertIn(str(self.repo/'scripts/create_workspace.py'), command.call_args.args[0])
  self.assertEqual((workspace/'02_atk_run/atk_run_config.json').read_text(), '{"max_cases":1000}')
 def test_development_exposes_prompt_assets_without_choosing_one(self):
  import json
  version=self.version({'scripts/create_workspace.py':PREP+"(w/'origin').write_text('proposed')\n",
                        'prompts/prompt_template.md':'PROPOSED TEMPLATE'})
  body=self.runtime.store.versions.load(version)
  agent = self.runtime.registry.get('precision')
  dev = agent.prepare_development(self.runtime, {}, self.root/'dev', body)
  self.assertNotIn('workspace',dev)
  self.assertNotIn('training_slug',dev)
  package=Path(dev['package'])
  self.assertEqual((package/'prompts/prompt_template.md').read_text(),'PROPOSED TEMPLATE')
  self.assertFalse((package/'tasks').exists())
  self.assertFalse((package/'prompts/sample.md').exists())
  self.assertTrue(Path(dev['scratch']).is_dir())
  self.assertTrue(Path(dev['version_tool']).is_file())
