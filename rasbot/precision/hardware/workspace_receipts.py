"""Read ATK queue records for one platform-assigned workspace (also runs remotely)."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys


def workspace_receipts(root, workspace):
    jobs = {}
    for state in ("jobs", "running", "completed", "failed"):
        folder = root / state
        for path in folder.iterdir():
            if path.suffix != ".json":
                continue
            try:
                raw = path.read_bytes()
                receipt = json.loads(raw)
            except FileNotFoundError:
                continue  # A queue transition can move the record into the next directory.
            if receipt["workspace"] != workspace:
                continue
            job = receipt["job_id"]
            if job != path.stem:
                raise ValueError("ATK receipt filename and job ID differ")
            # ATK writes local wall-clock timestamps. Resolve offsets on the queue
            # host (including historical DST) before comparing to platform UTC.
            timing = {k: receipt.get(k) for k in ('retry_count', 'device_id', 'device_ids',
                                                  'harness_retry_count', 'failure_origin')}
            for key in ('submitted_at', 'started_at', 'finished_at'):
                try:
                    stamp = datetime.fromisoformat(receipt[key].replace('Z', '+00:00'))
                    timing[key] = stamp.astimezone(timezone.utc).isoformat()
                except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
                    timing[key] = None
            jobs[job] = dict(job_id=job, status=receipt["status"], receipt=path.as_posix(),
                             timing=timing, raw=raw.decode("utf8"))
    return [jobs[key] for key in sorted(jobs)]


if __name__ == "__main__":
    print(json.dumps(workspace_receipts(Path(".atk_queue"), sys.argv[1])))
