"""Internal safeguards for local commands; no user configuration required."""
PREPARATION_TIMEOUT = 15
PROBE_TIMEOUT = 5
DIAGNOSTIC_TIMEOUT = 10


class BudgetExhausted(TimeoutError):
    pass


def remaining(deadline, cap):
    """One monotonic deadline shared by sequential local acceptance steps."""
    import time
    value=cap if deadline is None else min(cap,deadline-time.monotonic())
    if value<=0:raise BudgetExhausted('budget_exhausted')
    return value
