"""Effective task duration and credited efficiency gain."""
from datetime import datetime, timedelta
from math import copysign, expm1, log, nextafter


EFFICIENCY_DEADBAND = 3
EFFICIENCY_HALF_GAIN = 20  # Effective change in E that earns half of the available gain.
GAIN_SCALE = 100


def timestamp(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('缺少时间戳时区')
    return stamp


def task_duration(jobs, task_timing=None, observed_job_ids=()):
    missing_receipts = set(observed_job_ids).difference(job.get('job_id') for job in jobs)
    issue = None if jobs else '缺少作业回执'
    if missing_receipts:
        issue = '本任务记录的作业缺少对应队列回执'
    unfinished = any(job.get('status') not in ('completed', 'failed') for job in jobs)
    if unfinished or any((job.get('timing') or {}).get('failure_origin') == 'external' for job in jobs):
        issue = '作业未结束或受外部故障影响'
    result = dict(job_issue=issue, elapsed_seconds=None, deducted_queue_seconds=None, effective_seconds=None)
    if unfinished:
        result['unfinished_jobs'] = True
    if isinstance(task_timing, dict) and task_timing.get('interrupted'):
        return result
    try:
        begin = timestamp(task_timing['preparation_started_at'])
        end = timestamp(task_timing['delivery_checked_at'])
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return result
    if end <= begin:
        return result
    result['elapsed_seconds'] = (end - begin).total_seconds()

    def within_task(value):
        try:
            stamp = timestamp(value)
            return stamp if begin <= stamp <= end else None
        except (AttributeError, TypeError, ValueError, OverflowError):
            return None

    events = []
    # An unlocated job can overlap any wait. Charge elapsed time in that case.
    for job in (() if missing_receipts else jobs):
        timing = job.get('timing') or {}
        queued, start, finish = (within_task(timing.get(key)) for key in
                                 ('submitted_at', 'started_at', 'finished_at'))
        if (not timing.get('retry_count') and start
                and (queued or begin) <= start <= (finish or end)):
            if queued:
                events.extend(((queued, 1, 0), (start, -1, 0)))
            events.extend(((start, 0, 1), (finish or end, 0, -1)))
        else:
            # A retry may have run before the surviving start timestamp.
            # Do not deduct this job's uncertain wait or any other wait overlapping it.
            left, right = queued or begin, finish or end
            if left > right or (start and not left <= start <= right):
                left, right = begin, end
            events.extend(((left, 0, 1), (right, 0, -1)))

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


def task_efficiency(pair):
    baseline, candidate = pair['baseline'], pair['candidate']
    result = dict(e=None, efficiency_reason=None, efficiency_status='measured')
    if baseline.get('shared_inputs_sha256') != candidate.get('shared_inputs_sha256'):
        result.update(efficiency_status='different_inputs', efficiency_reason='共享执行资产不同')
        return result
    if not all(arm.get('case_count') for arm in (baseline, candidate)):
        result.update(efficiency_status='missing_comparison', efficiency_reason='算子任务缺少有效比较')
        return result

    for arm in (baseline, candidate):
        if arm.get('unfinished_jobs') or (arm.get('job_issue') and not arm.get('effective_seconds')):
            result.update(efficiency_status='unusable_jobs', efficiency_reason=arm['job_issue'])
            return result
    if not all(arm.get('effective_seconds') for arm in (baseline, candidate)):
        result.update(efficiency_status='missing_timing', efficiency_reason='任务有效耗时不完整')
        return result
    result['e'] = 100 * baseline['effective_seconds'] / candidate['effective_seconds']
    return result


def credited_gain(delta):
    """Map the change outside the deadband to a signed percentage score."""
    # Remove roundoff at the inclusive boundary of the duration ratios.
    excess = round(abs(delta) - EFFICIENCY_DEADBAND, 12)
    if excess <= 0:
        return 0.0
    # 1 - 2**(-x / half_gain), without cancellation just outside the deadband.
    fraction = -expm1(-log(2) * excess / EFFICIENCY_HALF_GAIN)
    # Even if the exponential underflows, keep finite gains below the asymptote.
    gain = min(GAIN_SCALE * fraction, nextafter(GAIN_SCALE, 0))
    return copysign(gain, delta)
