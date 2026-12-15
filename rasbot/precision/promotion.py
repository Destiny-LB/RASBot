"""Adopt a candidate with positive net gain and no confirmed promotion red line."""
POLICY = "precision-qeg"
BASIS = "native-dfj-redlines"


def canonical_gain(value):
    # Only remove cancellation noise at zero. Keep all other gains unrounded.
    return 0.0 if abs(value) < 5e-14 else value


def gain_limits(scorecard):
    g = scorecard.get('g')
    if g is not None:
        return canonical_gain(g), canonical_gain(g)
    bounds = scorecard.get('g_bounds') or {}
    lower, upper = bounds.get('lower'), bounds.get('upper')
    if lower is not None and upper is not None and lower <= upper:
        return canonical_gain(lower), canonical_gain(upper)
    return None, None


def decide(scorecard):
    decision = dict(scorecard, promotion_policy=POLICY, basis=BASIS)
    lower, upper = gain_limits(scorecard)
    if scorecard.get('g') is not None:
        decision['g'] = lower
    elif lower is not None:
        decision['g_bounds'] = dict(lower=lower, upper=upper)
    if scorecard['red_lines']:
        state, reason = 'rejected', '候选命中晋升红线'
    elif lower is not None and lower > 0:
        state = 'promoted'
        reason = '综合增益为正' if scorecard['g'] is not None else '任务有效耗时不完整，综合增益下界仍为正'
    elif upper is not None and upper <= 0:
        state = 'rejected'
        if scorecard['g'] is None:
            reason = '任务有效耗时不完整，综合增益上界仍不大于零'
        else:
            reason = '综合增益持平' if upper == 0 else '综合增益为负'
    elif lower is not None:
        state, reason = 'inconclusive', '任务有效耗时不完整，综合增益范围同时包含正值和非正值'
    else:
        state = 'inconclusive'
        issues = scorecard['issues']
        reason = scorecard['efficiency_reason'] or '缺少完整的能力评分'
        if issues:
            primary = next((i for i in issues if i.get('source') == 'verification'), issues[0])
            decision['evidence_failure'] = primary
            reason = primary['reason']
    return dict(decision, state=state, reason=reason)
