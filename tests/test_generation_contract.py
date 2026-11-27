import unittest
from unittest.mock import patch
import test_agent_runtime
import json,subprocess
from pathlib import Path

class DevelopmentPolicyTests(unittest.TestCase):
 def test_only_measured_quality_warnings_are_nonblocking(self):
  from rasbot.precision_warnings import classify
  warnings=classify("WARNING: duplicate case signature 1\nWARNING: coverage mismatch\nWARNING: canonical sha256 changed\nWARNING: unknown condition")
  self.assertEqual([w['blocking'] for w in warnings],[False,False,True,True])
  self.assertTrue(classify('WARNING: TRIGGER-x canonical sha256 changed')[0]['blocking'])


class DevelopmentMaterializationTests(unittest.TestCase):
 setUp=test_agent_runtime.AgentTests.setUp
 def test_duplicates_continue_to_independent_materialization(self):
  from rasbot.agent_runtime import validate,protected_digest
  atk=self.ws/'02_atk_run';atk.mkdir();(atk/'atk_run_config.json').write_text('{"max_cases":2}')
  folder=self.ws/'01_generate/submission';folder.mkdir()
  (folder/'test_suite.json').write_text(json.dumps([{'id':i,'inputs':[{'shape':[1]}]} for i in range(2)]))
  report=self.ws/'01_generate/report';report.mkdir()
  for name in ('constraints.md','test_rule_design.md','trigger_coverage.json','trigger_library.md'):(report/name).write_text('present')
  manifest={'workspace':str(self.ws),'attempt':str(self.ws),'protected':protected_digest(self.ws)}
  for count,warning,expected in [(2,'WARNING: duplicate case signature',True),(1,'',False),(2,'WARNING: unknown',False)]:
   def materialize(args,**kwargs):
    Path(args[args.index('-o')+1]).write_text(json.dumps([{}]*count))
    return subprocess.CompletedProcess(args,0,stdout=warning,stderr='')
   with patch('rasbot.agent_runtime.subprocess.run',side_effect=materialize) as process:
    result=validate(self.runtime,manifest)
   self.assertEqual(result['duplicate_count'],1);self.assertTrue(process.called);self.assertEqual(result['passed'],expected)
