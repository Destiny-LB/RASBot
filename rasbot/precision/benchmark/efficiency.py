"""Effective task duration, resource usage and credited efficiency gain."""
from datetime import datetime, timedelta
from math import copysign


EFFICIENCY_DEADBAND = 3
EFFICIENCY_GAIN_CAP = 20


def timestamp(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('缺少时间戳时区')
    return stamp


def task_duration(jobs, task_timing, job_issue):
    result = dict(elapsed_seconds=None, deducted_queue_seconds=None, effective_seconds=None)
    try:
        begin = timestamp(task_timing['preparation_started_at'])
        end = timestamp(task_timing['delivery_checked_at'])
        if end <= begin:
            return result
        result['elapsed_seconds'] = (end - begin).total_seconds()
        if job_issue:
            return result
        events = []
        for job in jobs:
            timing = job['timing']
            if timing.get('retry_count'):
                return result  # ATK overwrites the previous attempt's start.
            queued, start, finish = (timestamp(timing[key]) for key in
                                     ('submitted_at', 'started_at', 'finished_at'))
            if not begin <= queued <= start <= finish <= end:
                return result
            events.extend(((queued, 1, 0), (start, -1, 1), (finish, 0, -1)))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return result

    # Between two consecutive transitions the number waiting/running is constant.
    waiting = running = 0
    deducted = timedelta()
    previous = begin
    for instant, wait_change, run_change in sorted(events):
        if waiting > 0 and running == 0:
            deducted += instant - previous
        waiting += wait_change
        running += run_change
        previous = instant
    effective = (end - begin - deducted).total_seconds()
    result.update(deducted_queue_seconds=deducted.total_seconds(),
                  effective_seconds=effective if effective > 0 else None)
    return result


def usage(jobs, task_timing=None, observed_job_ids=()):
    hours = 0.0
    retries = 0
    cards_known = bool(jobs)
    job_issue = None if jobs else '缺少作业回执'
    if set(observed_job_ids).difference(job.get('job_id') for job in jobs):
        job_issue = '本任务记录的作业缺少对应队列回执'
    retry_known = bool(jobs)
    for job in jobs:
        timing = job.get('timing') or {}
        if job.get('status') not in ('completed', 'failed') or timing.get('failure_origin') == 'external':
            job_issue = '作业未结束或受外部故障影响'
        try:
            start = datetime.fromisoformat(timing['started_at'])
            end = datetime.fromisoformat(timing['finished_at'])
            seconds = (end - start).total_seconds()
            cards = timing.get('device_ids')
            if cards is None and timing.get('device_id') is not None:
                cards = [timing['device_id']]
            if (seconds <= 0
                    or not isinstance(cards, list) or not cards
                    or any(type(i) is not int or i < 0 for i in cards)
                    or len(cards) != len(set(cards)) or timing.get('retry_count')):
                cards_known = False
            else:
                hours += seconds * len(cards) / 3600
        except (ValueError, TypeError, KeyError):
            cards_known = False
        count = timing.get('harness_retry_count')
        if type(count) is int and count >= 0:
            retries += count
        else:
            retry_known = False
    return dict(card_hours=hours if cards_known and not job_issue and hours > 0 else None, job_issue=job_issue,
                retries=retries if retry_known else None, **task_duration(jobs, task_timing, job_issue))


def task_efficiency(pair):
    baseline, candidate = pair['baseline'], pair['candidate']
    limits = []
    result = dict(e=None, efficiency_delta=None, efficiency_limits=limits, efficiency_reason=None,
                  efficiency_status='measured')
    if any(arm['score'] is None or not arm.get('valid_comparisons') for arm in (baseline, candidate)):
        result.update(efficiency_status='missing_comparison', efficiency_reason='固定验证算子缺少完整有效的比较')
        return result

    missing = set(baseline['verified_points']).difference(candidate['verified_points'])
    if missing:
        limits.append('候选未覆盖基线已验证的设计方向：' + '、'.join(sorted(missing)))
    if pair['kind'] == 'known_defect':
        previous, current = set(baseline['discoveries']), set(candidate['discoveries'])
        if previous - current:
            details = baseline.get('known_defects', {})
            limits.append('候选未检出基线已检出的已知缺陷：' + '、'.join(
                details.get(key, {}).get('name', key) for key in sorted(previous - current)))
        elif not current:
            limits.append('两版均未检出已知缺陷')

    for arm in (baseline, candidate):
        if arm.get('job_issue'):
            result.update(efficiency_status='unusable_jobs', efficiency_reason=arm['job_issue'])
            return result
    if not all(arm.get('effective_seconds') for arm in (baseline, candidate)):
        result.update(efficiency_status='missing_timing', efficiency_reason='任务有效耗时不完整')
        return result
    ratio = 100 * baseline['effective_seconds'] / candidate['effective_seconds']
    delta = ratio - 100
    result.update(e=ratio, efficiency_delta=min(0, delta) if limits else delta)
    return result


def credited_gain(delta):
    """Deduct the deadband once from the mean delta, then cap its magnitude."""
    # Remove roundoff at the inclusive boundary of the duration ratios.
    excess = round(abs(delta) - EFFICIENCY_DEADBAND, 12)
    if excess <= 0:
        return 0.0
    return copysign(min(EFFICIENCY_GAIN_CAP, excess), delta)
