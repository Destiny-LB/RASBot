"""Recover overflow rows omitted by the original ScatterAdd metric collector."""
import ast
import hashlib
import io
from pathlib import Path, PurePosixPath
import re
import xml.etree.ElementTree as ET
import zipfile

from rasbot.core import _io_path
from ..execution.native_metrics import statistic_rows, violations


def _workbook(trial, receipt, log):
    """Only accept the one report named in this job's archived ATK log."""
    workspace = trial.get('evaluation_result', {}).get('workspace')
    index = receipt.get('output_index')
    source = receipt.get('workspace')
    if not workspace or not source or type(index) is not int or index < 0:
        return
    paths = re.findall(r'save result excel file:\s*([^\r\n]+\.xlsx)\s*$', log.decode('utf8', 'replace'), re.M)
    if len(paths) != 1:
        return
    remote = PurePosixPath(paths[0])
    # ATK writes container paths, while the receipt uses the host mount.
    prefix = PurePosixPath(source, '02_atk_run', 'atk_output', f'job-{index}', 'atk_output')
    if not prefix.is_absolute() or '..' in prefix.parts:
        return
    if remote.is_relative_to('/cw' + str(prefix)):
        remote = PurePosixPath('/', remote.relative_to('/cw'))
    suffix = remote.relative_to(prefix)
    if (len(suffix.parts) != 3 or suffix.parent.name != 'report'
            or any(p == '..' or '\\' in p or ':' in p for p in suffix.parts)):
        return
    root = _io_path(Path(workspace))
    path = root / prefix.relative_to(source) / suffix
    if path.resolve() != path or not path.is_file():
        return
    return path.read_bytes()


def _numeric(metrics):
    return [(m['metric'], m['value'], m['threshold']) for m in metrics
            if m['metric'] != 'finite_reference_overflow']


def recover_overflow(trial, job, receipt, log, results, metrics):
    """Require a complete match, never replace archived metrics or infer a missing row."""
    if (receipt.get('job_id') != job
            or trial.get('evaluation_hashes', {}).get(f'log-{job}.txt') != hashlib.sha256(log).hexdigest()
            or any(m['metric'] == 'finite_reference_overflow'
                   for readings in metrics.values() for m in readings)):
        return {}, None
    try:
        raw = _workbook(trial, receipt, log)
        if not raw:
            return {}, None
        seen, extra = set(), {}
        with zipfile.ZipFile(io.BytesIO(raw)) as book:
            for case, detail in statistic_rows(book):
                if not case.isdecimal() or case in seen or type(results.get(int(case))) is not bool:
                    return {}, None
                seen.add(case)
                entries = [e for group in ast.literal_eval(detail).values() for e in group]
                if len(entries) != 1 or entries[0]['result'] is not results[int(case)]:
                    return {}, None
                readings = list(violations(detail))
                if _numeric(readings) != _numeric(metrics.get(case, [])):
                    return {}, None
                if case not in metrics and readings == [dict(metric='finite_reference_overflow')]:
                    extra[case] = readings
        if seen != {str(i) for i in results} or not set(metrics) <= seen or not extra:
            return {}, None
        return extra, hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, SyntaxError, KeyError, IndexError, AttributeError, TypeError,
            RuntimeError, zipfile.BadZipFile, ET.ParseError):
        # An unavailable or inconsistent old workbook cannot invalidate other jobs.
        return {}, None
