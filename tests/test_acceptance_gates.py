import unittest


class DeliverableTests(unittest.TestCase):
 def test_missing_trigger_library_is_required_by_both_layers(self):
  import tempfile,json
  from pathlib import Path
  from types import SimpleNamespace
  from rasbot.execution_package import GENERATION_DELIVERABLES
  from rasbot.meta_evaluation import evaluate
  from rasbot.agent_runtime import validate,protected_digest
  with tempfile.TemporaryDirectory() as temp:
   root=Path(temp)
   for name in GENERATION_DELIVERABLES:
    if name.endswith('trigger_library.md'):continue
    p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('[]' if name.endswith('.json') else 'report')
   (root/GENERATION_DELIVERABLES[0]).write_text('[{"id":1,"inputs":[1]}]')
   (root/'02_atk_run/atk_run_config.json').write_text('{"max_cases":1}')
   verdict=validate(SimpleNamespace(repo=root),{'workspace':str(root),'protected':protected_digest(root),'attempt':str(root)})
   self.assertFalse(verdict['passed']);self.assertIn('01_generate/report/trigger_library.md',verdict['missing'])
   report=evaluate({'slug':'sample','state':'validation_failed','events':[],'result':{'workspace':str(root),'validation':verdict}})
   self.assertLess(report['quality']['metrics']['deliverables'],1)
