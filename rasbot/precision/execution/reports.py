"""Freeze report text for offline assessment without re-reading live files."""
import hashlib
import json
from pathlib import Path
from .evidence import PRIMARY_REPORT_PATHS

SLUG = 'ops-nn-v910-aclnnScatterAdd'
ARCHIVE = 'review-reports.json'


def read_archive(trial):
    path = Path(trial['report_path'])
    if path != Path(trial['verified_input']).with_name(ARCHIVE) or ARCHIVE not in trial['evaluation_hashes']:
        raise ValueError('缺少已归档的报告取证')
    return json.loads(path.read_bytes())


def collect(workspace):
    analysis, texts, issues, digests = {}, {}, [], {}
    for source in ('03_report/analysis.json', *PRIMARY_REPORT_PATHS):
        path = workspace / source
        try:
            if path.resolve() != path:
                raise ValueError('报告路径含链接')
            raw = path.read_bytes()
            digests[source] = hashlib.sha256(raw).hexdigest()
            if source.endswith('.json'):
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise ValueError('分析报告格式无效')
                analysis = parsed
            else:
                texts[source] = raw.decode('utf-8-sig')
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            issues.append(f'{source} 读取失败：{exc}')
    return dict(analysis=analysis, texts=texts, issues=issues, source_sha256=digests)
