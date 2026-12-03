import unittest
from rasbot.precision.development.risk_profile import evaluate,consistency,diversity

class RiskTests(unittest.TestCase):
 def case(self,values,**extra):
  return dict(id=1,inputs=[dict(name='x',type='tensor',shape=[33],dtype='fp32',range_values=values)],**extra)
 def test_claims_and_wide_ranges_do_not_establish_near_zero(self):
  a=evaluate('ops-aclnnExpm1',[self.case([-100,100],generate_intent='near zero fully covered')])
  self.assertFalse(next(x for x in a['checks'] if x['id']=='near_zero')['hit'])
  b=evaluate('ops-aclnnExpm1',[self.case([-1e-7,1e-7])])
  self.assertTrue(next(x for x in b['checks'] if x['id']=='near_zero')['hit'])
 def test_special_values_are_valid_distinct_specs(self):
  a=self.case({'name':'constant','value':float('inf')});b=self.case({'name':'constant','value':float('-inf')})
  self.assertEqual(diversity([a,a,b]),2/3)
  n=self.case({'name':'constant','value':float('nan')});self.assertEqual(diversity([n,n]),.5)
 def test_constant_and_shape_probes(self):
  r=evaluate('ops-aclnnExpm1',[self.case({'name':'constant','value':1e-7})])
  self.assertTrue(next(x for x in r['checks'] if x['id']=='near_zero')['hit'])
 def test_unsupported_is_not_zero(self):
  self.assertIsNone(evaluate('other',[])['score'])
 def test_invalid_domain_and_unknown_distribution_no_credit(self):
  for v in ([-2,-1],{'name':'nd','mean':-.999,'std':.0001}):
   r=evaluate('ops-aclnnLog1p',[self.case(v)])
   self.assertFalse(next(x for x in r['checks'] if x['id']=='above_minus_one')['hit'])
 def test_consistency_partial_and_duplicate_ids(self):
  a=dict(id=1,generate_intent='test',trigger_library_ref=['CODE-x: reason'])
  b=dict(id=2,generate_intent='',trigger_library_ref=[])
  ledger={'triggers':[],'code_triggers':{'x':{}}}
  self.assertEqual(consistency([a,b],ledger),.5)
  self.assertEqual(consistency([a,a],ledger),0)
 def test_unknown_distribution_has_explicit_uncertainty(self):
  case={'inputs':[{'type':'tensor','shape':[33],'dtype':'float32','range_values':{'name':'nd','mean':0,'std':1}}]}
  risk=evaluate('ops-aclnnExpm1',[case])
  self.assertEqual(risk['status'],'partially_measured')
  self.assertTrue(next(c for c in risk['checks'] if c['id']=='fp32')['hit'])
  self.assertEqual(next(c for c in risk['checks'] if c['id']=='near_zero')['status'],'not_measured')
  self.assertGreater(risk['possible_range'][1],risk['score'])
 def test_constant_list_is_equivalent(self):
  a={'inputs':[{'type':'tensor','shape':[33],'dtype':'float16','range_values':[{'name':'constant','value':1e-7}]}]}
  r=evaluate('ops-aclnnExpm1',[a]);self.assertTrue(next(c for c in r['checks'] if c['id']=='near_zero')['hit'])
