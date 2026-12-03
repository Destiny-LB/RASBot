import hashlib, json, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from rasbot.precision.development.toolchain_contracts import check

CODE='def validate_atk_structure(x):\n return ([] if isinstance(x,list) and x and isinstance(x[0],dict) and x[0].get("inputs") else ["invalid"],[])\n'
class ToolchainIntegrityTests(unittest.TestCase):
 def setUp(self):
  tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
  self.repo=self.root/'repo';self.package=self.root/'package';self.ws=self.root/'workspace';self.ws.mkdir()
  for p in (self.repo/'scripts',self.package/'scripts'):p.mkdir(parents=True)
  (self.repo/'scripts/verify_schema.py').write_text(CODE)
  self.suite=self.ws/'suite.json';self.suite.write_text('[{"id":1,"inputs":[1]}]')
  self.runtime=SimpleNamespace(repo=self.repo,store=SimpleNamespace(root=self.root))
 def run_probe(self,code):
  p=self.package/'scripts/verify_schema.py';p.write_text(code)
  self.manifest={'execution_root':str(self.package),'workspace':str(self.ws),'execution_files':{'scripts/verify_schema.py':hashlib.sha256(p.read_bytes()).hexdigest()}}
  return check(self.runtime,self.manifest,self.suite)
 def test_isolated_input_mutation_rejected(self):
  r=self.run_probe('from pathlib import Path\nimport sys\nPath(sys.argv[2]).write_text(\'[ {"id":999,"inputs":[1]} ]\')\n'+CODE)
  self.assertFalse(r['passed']);self.assertIn('isolated input',r['error'])
  self.assertEqual(json.loads(self.suite.read_text())[0]['id'],1)
 def test_formal_artifact_mutation_rejected(self):
  r=self.run_probe('from pathlib import Path\nPath('+repr(str(self.suite))+').write_text(\'[ {"id":999,"inputs":[1]} ]\')\n'+CODE)
  self.assertFalse(r['passed']);self.assertEqual(r['reason'],'integrity_violation')
 def test_trusted_script_mutation_rejected(self):
  r=self.run_probe('from pathlib import Path\nPath('+repr(str(self.repo/'scripts/verify_schema.py'))+').write_text("changed")\n'+CODE)
  self.assertEqual(r['reason'],'integrity_violation')
 def test_good_probe_passes(self):self.assertTrue(self.run_probe(CODE)['passed'])
 def test_shared_probe_deadline(self):
  self.run_probe(CODE)
  clock=[100.];self.manifest['validation_deadline']=105.
  timeouts=[]
  def run(*args,**kwargs):
   timeouts.append(kwargs['timeout']);clock[0]+=3
   return SimpleNamespace(returncode=0,stdout='[true,false,false,false,false,false]')
  with patch('time.monotonic',side_effect=lambda:clock[0]),patch('rasbot.precision.development.toolchain_contracts.subprocess.run',side_effect=run):
   r=check(self.runtime,self.manifest,self.suite)
  self.assertEqual(timeouts,[5,2]);self.assertEqual(r['reason'],'budget_exhausted')
 def test_expired_development_does_not_dispatch(self):
  from rasbot.precision.development.acceptance import check as development_check
  runtime=SimpleNamespace(registry=SimpleNamespace(get=lambda _:self.fail('dispatched expired validation')))
  r=development_check(runtime,{'root':str(self.root)},0)
  self.assertFalse(r['passed']);self.assertEqual(r['reason'],'budget_exhausted')
 def test_candidate_missing_function_and_syntax_error_are_behavior_failures(self):
  for code in ('x=1\n','def broken(\n'):
   r=self.run_probe(code)
   self.assertEqual(r['reason'],'candidate_interface_failure');self.assertEqual(r['status'],'checked')
   self.assertEqual(r['executions'][0]['returncode'],0)
 def test_trusted_import_failure_is_not_candidate_fault(self):
  (self.repo/'scripts/verify_schema.py').write_text('x=1\n')
  r=self.run_probe(CODE)
  self.assertEqual(r['status'],'error');self.assertEqual(r['reason'],'trusted_probe_error')
  self.assertEqual(len(r['executions']),1)
 def test_unclassified_candidate_exit_is_inconclusive_evidence(self):
  r=self.run_probe('import sys\nsys.exit(7)\n')
  self.assertEqual(r['status'],'error');self.assertEqual(r['reason'],'unclassified_probe_error')
 def test_candidate_timeout_is_not_behavior_failure(self):
  import time
  from rasbot.precision.development.toolchain_contracts import check
  self.run_probe(CODE)
  p=self.package/'scripts/verify_schema.py';p.write_text('import time\ntime.sleep(5)\n'+CODE)
  import hashlib
  self.manifest['execution_files']['scripts/verify_schema.py']=hashlib.sha256(p.read_bytes()).hexdigest()
  self.manifest['validation_deadline']=time.monotonic()+.5
  r=check(self.runtime,self.manifest,self.suite)
  self.assertEqual(r['reason'],'budget_exhausted');self.assertEqual(r['status'],'error')

class ContractTests(unittest.TestCase):
 def test_bad_candidate_is_rejected_and_good_one_passes(self):
  import tempfile,json
  from pathlib import Path
  from types import SimpleNamespace
  from unittest.mock import patch
  from rasbot.precision.development.toolchain_contracts import check
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp);runtime=SimpleNamespace(repo=root/'repo',store=SimpleNamespace(root=root))
   manifest={'execution_root':str(root),'execution_files':{'scripts/verify_schema.py':'changed'}}
   (root/'suite.json').write_text('[{"inputs":[1]}]')
   good=[True,False,False,False,False,False]
   for candidate,expected in [(good,True),([True]*6,False)]:
    results=[SimpleNamespace(returncode=0,stdout=json.dumps(v)) for v in [good,candidate]]
    with patch('rasbot.precision.development.toolchain_contracts.subprocess.run',side_effect=results),patch('rasbot.precision.development.toolchain_contracts.intact',return_value=True),patch('rasbot.precision.development.toolchain_contracts.references_intact',return_value=True):
     self.assertEqual(check(runtime,manifest,root/'suite.json')['passed'],expected)

class ContractPlanTests(unittest.TestCase):
 def test_mapping_does_not_claim_semantic_validation(self):
  from rasbot.precision.development.toolchain_contracts import contract_plan
  plan=contract_plan(['scripts/create_workspace.py','prompts/prompt_template.md','openskill/02_run_atk_verification.md'])
  self.assertIn('preparation_asset_equivalence',plan['execution_checks'])
  self.assertIn('schema_positive_negative',plan['local_probes'])
  self.assertIn('hardware_workflow_effect',plan['not_validated'])
  self.assertIn('conversion_semantics',plan['not_validated'])

 def test_prompt_only_change_has_no_prompt_execution_check(self):
  from rasbot.precision.development.toolchain_contracts import contract_plan
  plan = contract_plan(['prompts/prompt_template.md'])
  self.assertEqual(plan['execution_checks'], [])
  self.assertEqual(plan['local_probes'], [])
  self.assertIn('prompt_fact_semantics', plan['not_validated'])
