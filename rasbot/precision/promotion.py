"""Adopt a candidate with positive net gain and no confirmed promotion red line."""
POLICY = "precision-qeg"
BASIS = "native-dfj-redlines"


def decide(scorecard):
    decision = dict(scorecard, benchmark_schema=scorecard['schema'],
                    promotion_policy=POLICY, basis=BASIS)
    if scorecard['red_lines']:
        state, reason = 'rejected', '候选命中晋升红线'
    elif scorecard['g'] is None:
        state = 'inconclusive'
        issues = scorecard['issues']
        reason = scorecard['efficiency_reason'] or '缺少完整的能力评分'
        if issues:
            primary = next((i for i in issues if i.get('source') == 'verification'), issues[0])
            decision['evidence_failure'] = primary
            reason = primary['reason']
    elif scorecard['g'] > 0:
        state, reason = 'promoted', '综合增益为正'
    else:
        state = 'rejected'
        reason = '综合增益持平' if scorecard['g'] == 0 else '综合增益为负'
    return dict(decision, state=state, reason=reason)
