"""Freeze precision experiment inputs and evaluate evidence from shared execution."""

import hashlib
import json
from pathlib import Path
from rasbot.core import now
from .selection import pool, recommend

from .execution.inputs import PrecisionExecutionInputs
from .execution.workflow import execution_result
from .evaluation import evaluation_directory


def freeze_trial_inputs(repo, root, slug):
    from rasbot.core import _io_path
    from .execution.driver import copy_fixed_files
    folder = root / "fixed" / slug
    folder.mkdir(parents=True)
    folder = _io_path(folder)
    copy_fixed_files(repo, folder, slug, include_defaults=False)
    manifest = folder.parent / (slug + ".json")
    files = {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(folder.rglob("*")) if p.is_file()}
    manifest.write_text(json.dumps(files, sort_keys=True), encoding="utf8")
    return root / "fixed" / manifest.name


def enqueue(evo, run):
    from rasbot.evolution.evaluation import launch_trial

    def inputs_for(slug, request_id):
        return PrecisionExecutionInputs(
            fixed_inputs=str(Path(run["root"]) / "fixed" / slug),
            remote_workspace_suffix=f".runs/rasbot-{request_id}",
        )

    trial = launch_trial(evo, run, inputs_for)
    run["state"] = "native_cell"
    return evo.save(run, "Native " + trial["role"] + " task started: " + trial["slug"])


def advance(evo, run):
    if run["state"] == "diagnosis_pending":
        return enqueue(evo, run)
    trial = run["trials"][-1]
    from rasbot.evolution.evaluation import evidence_failure, retry_read
    from .paired_results import intervention_reason
    execution = execution_result(evo.store, trial["task_id"])
    if execution is None:
        return evidence_failure(evo, run, trial, "找不到试验对应的精度工作流")
    if not execution.finished:
        return run
    task = execution.task
    intervention = intervention_reason(task)
    if intervention:
        if trial.get("evaluation", {}).get("state") == "running":
            if stop_evaluation(evo, trial):
                return run
            trial["evaluation"].update(state="cancelled", finished=now())
        return evidence_failure(evo, run, trial, intervention)
    if not execution.succeeded or task["state"] != "task_succeeded" or task["version"] != run[trial["role"]]:
        reason = execution.reason or ("实际执行版本与冻结版本不符" if task["version"] != run[trial["role"]]
                                         else "精度工作流未完成")
        return evidence_failure(evo, run, trial, reason)
    from .evaluation import poll
    if run["state"] != "native_evaluation":
        trial["terminal_state"] = task["state"]
        trial["evaluation"] = dict(id="evaluation-" + trial["task_id"], started=now(), state="running")
        run["state"] = "native_evaluation"
        return evo.save(run, "Precision evaluation started after execution completed")
    try:
        outcome = poll(evo, execution.evidence, trial)
        if outcome is None:
            return run
        trial["evaluation"].update(state=outcome["state"], finished=outcome["finished"],
                                   seconds=outcome["seconds"])
        if "error" in outcome:
            return evidence_failure(evo, run, trial, outcome["error"])
        reproduction = outcome["trial"].get("reproduction")
        trial["evaluation"]["hardware_jobs"] = [reproduction] if reproduction else []
        trial["evaluation_result"] = outcome["result"]
        task["result"].update(outcome["result"])
        collect_cell(evo, run, trial, outcome["trial"], task)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, FileNotFoundError, NotADirectoryError) as exc:
        return evidence_failure(evo, run, trial, exc)
    except OSError as exc:
        return retry_read(evo, run, trial, exc)
    if len(run["trials"]) == 1:
        run.update(state="planned", stage="proposal")
        return evo.save(run, "Full native baseline retained for comparison")
    if len(run["trials"]) < 2 * len(run["slugs"]):
        return enqueue(evo, run)
    from .paired_results import finish

    return finish(evo, run)


def collect_cell(evo, run, trial, t, task):
    from rasbot.evolution.runner import trajectory
    from .development.diagnostics import diagnose

    shared = evaluation_directory(evo.store, trial["task_id"]) / "shared-inputs.sha256"
    trial["shared_inputs_sha256"] = hashlib.sha256(shared.read_bytes()).hexdigest()
    for previous in run["trials"][:-1]:
        if previous["slug"] == trial["slug"] and previous["shared_inputs_sha256"] != trial["shared_inputs_sha256"]:
            raise ValueError("基线与候选使用的共享 PrecisionTesting 文件不同")
    trial.update(
        {
            k: t[k]
            for k in (
                "report_path",
                "report_sha256",
                "report_status",
                "jobs",
                "comparisons",
                "evaluation_hashes",
                "verified_input",
                "suite_jobs",
                "evidence_hashes",
            )
        }
    )
    trial.update(
        terminal_state=task["state"],
        trajectory=trajectory(task),
        passed=True,
        comparable=True,
    )
    if "reproduction" in t:
        trial["reproduction"] = t["reproduction"]
    metrics = diagnose(task, evo.runtime.repo, evo.store.root / "tool-deps")
    trial["meta_evaluation"] = metrics
    if len(run["trials"]) == 1:
        run["evidence"] = [
            dict(
                trial["trajectory"],
                source="current_baseline",
                analysis=json.loads(Path(t["report_path"]).read_bytes()),
                jobs=t["jobs"],
            )
        ]

# Protocol owned by the Precision adapter. The controller supplies a frozen
# experiment and consumes the resulting tasks and independent decision.
states = {'diagnosis_pending', 'native_cell', 'native_evaluation'}
evaluator_modules = ('task_management/analysis.py',) + tuple(
    f'precision/{name}.py' for name in (
        '__init__', 'agent', 'analysis', 'evaluation', 'evaluation_policy', 'package',
        'paired_results', 'promotion', 'promotion_evidence', 'quality',
        'trial_protocol',
        'benchmark/__init__', 'benchmark/evidence', 'benchmark/scoring',
        'development/__init__', 'development/diagnostics', 'development/risk_profile',
        'development/traceability', 'development/sources', 'development/planning',
        'development/implementation', 'development/review', 'development/check_budget', 'development/acceptance',
        'development/toolchain', 'development/toolchain_contracts', 'development/workspace',
        'execution/__init__', 'execution/driver', 'execution/evidence', 'execution/inputs',
        'execution/workflow',
        'hardware/__init__', 'hardware/atk_queue', 'hardware/environment', 'hardware/queue_probe',
        'hardware/replay', 'hardware/ssh_command',
    )
)

def check_ready(store):
    from .hardware.atk_queue import require_config
    require_config(store)

def configured(run):
    return run['policy'].get('hardware', {}).get('protocol') == 'native-cycle'

def promotion_valid(run):
    from .promotion import POLICY, BASIS
    return (run.get('policy', {}).get('promotion_policy') == POLICY
            and run.get('decision', {}).get('basis') == BASIS)

def initialize(evo, run):
    root = Path(run['root'])
    paths = [freeze_trial_inputs(evo.runtime.repo, root, slug) for slug in run['slugs']]
    paths.extend([evo.store.root / 'hardware.json', evo.runtime.repo / 'scripts/verify_precision_report.py'])
    for path in paths:
        run['assets'][str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    run['policy']['hardware'] = {'protocol': 'native-cycle'}
    run.update(state='diagnosis_pending', stage='diagnosis')

def validate_selection(slugs, source_ids):
    if source_ids:
        raise ValueError('Precision diagnosis uses the current baseline')
    if not isinstance(slugs, list) or len(slugs) < 2 or len(set(slugs)) != len(slugs):
        raise ValueError('请选择一个诊断算子和至少一个不同的独立评测算子。')

def stop_evaluation(evo, trial):
    from .evaluation import stop
    return stop(evo, trial)
