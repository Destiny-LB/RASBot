"""Explicit execution inputs for a versioned Precision task."""
from dataclasses import dataclass
from pathlib import Path
from rasbot.source_package import safe_path


@dataclass(frozen=True)
class PrecisionExecutionInputs:
    fixed_inputs: str
    remote_workspace_suffix: str

    def __post_init__(self):
        if not Path(self.fixed_inputs).is_absolute() or not safe_path(self.remote_workspace_suffix):
            raise ValueError("Invalid precision execution paths")


def remote_workspace(run):
    suffix = run.get("remote_workspace_suffix")
    return run["queue_route"]["root"].rstrip("/") + "/" + suffix if suffix else ""
