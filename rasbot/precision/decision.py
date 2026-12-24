"""Evaluate net gain and red lines independently of version adoption."""
import math
import os

POLICY = "precision-qeg"
BASIS = "native-dfj-redlines"
DEFAULT_MAX_Q_DROP = 5.0


def configured_max_q_drop():
    value = os.environ.get("RASBOT_PRECISION_MAX_Q_DROP", str(DEFAULT_MAX_Q_DROP))
    try:
        limit = float(value)
    except ValueError:
        limit = math.nan
    if not 0 <= limit <= 100:
        raise ValueError("RASBOT_PRECISION_MAX_Q_DROP 必须是 0 到 100 之间的数值")
    return limit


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


def decide(scorecard, *, max_drop=DEFAULT_MAX_Q_DROP):
    decision = dict(scorecard, decision_policy=POLICY, basis=BASIS,
                    max_q_drop=max_drop, red_lines=list(scorecard['red_lines']))
    q = scorecard.get('q') or {}
    baseline, candidate = q.get('baseline'), q.get('candidate')
    if baseline is not None and candidate is not None:
        drop = baseline - candidate
        if canonical_gain(drop - max_drop) > 0:
            decision['red_lines'].append(dict(rule='baseline_q_drop', reference_q=baseline,
                                              candidate_q=candidate, drop=drop, limit=max_drop))
    lower, upper = gain_limits(scorecard)
    if scorecard.get('g') is not None:
        decision['g'] = lower
    elif lower is not None:
        decision['g_bounds'] = dict(lower=lower, upper=upper)
    if decision['red_lines']:
        state, reason = 'not_qualified', '候选命中评测红线'
    elif lower is not None and lower > 0:
        state = 'succeeded'
        reason = '综合增益为正' if scorecard['g'] is not None else '任务有效耗时不完整，综合增益下界仍为正'
    elif upper is not None and upper <= 0:
        state = 'not_qualified'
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


def paired_evidence_issue(run):
    decision = run.get('decision') or {}
    if decision.get('decision_policy') == POLICY and run.get('state') == 'succeeded':
        lower, _ = gain_limits(decision)
        if lower is None or lower <= 0 or decision.get('red_lines'):
            return '演进成功记录缺少有效综合增益或命中评测红线'
    return None
