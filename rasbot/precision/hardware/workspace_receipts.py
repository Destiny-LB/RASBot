"""Read ATK queue records for one platform-assigned workspace (also runs remotely)."""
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
                receipt = json.loads(path.read_bytes())
            except FileNotFoundError:
                continue  # A queue transition can move the record into the next directory.
            if receipt["workspace"] != workspace:
                continue
            job = receipt["job_id"]
            if job != path.stem:
                raise ValueError("ATK receipt filename and job ID differ")
            jobs[job] = dict(job_id=job, status=receipt["status"], receipt=path.as_posix(),
                             timing={k: receipt.get(k) for k in ('started_at', 'finished_at', 'retry_count', 'device_id', 'device_ids', 'submitted_at', 'harness_retry_count', 'failure_origin')})
    return [jobs[key] for key in sorted(jobs)]


if __name__ == "__main__":
    print(json.dumps(workspace_receipts(Path(".atk_queue"), sys.argv[1])))
