"""Freeze native ScatterAdd reports used to check reported anomalies."""
import hashlib
import json
import re
from html import unescape
from ..execution.evidence import PRIMARY_REPORT_PATHS

SLUG = 'ops-nn-v910-aclnnScatterAdd'
ARCHIVE = 'scatter-reports.json'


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
                analysis = json.loads(raw)
                if not isinstance(analysis, dict):
                    raise ValueError('分析报告格式无效')
            else:
                texts[source] = raw.decode('utf-8-sig')
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            issues.append(f'{source} 读取失败：{exc}')
    return dict(analysis=analysis, texts=texts, issues=issues, source_sha256=digests)

def analysis_view(bundle):
    """Prefer native structured results; accept explicit, scoped facts in text reports."""
    analysis = bundle['analysis']
    if not isinstance(analysis, dict):
        raise ValueError('分析报告格式无效')
    if isinstance(analysis.get('s3_analysis', {}).get('failure_groups'), list):
        return dict(analysis, exhaustive_flags=True)
    groups = []
    status = None
    for source, text in bundle['texts'].items():
        if source.endswith('.html'):
            text = unescape(re.sub(r'<[^>]+>', ' ', text))
        for line in text.splitlines():
            match = re.search(r'(?:任务状态|总体结论)\s*[:：]\s*(PASS|FAULT)\b', line, re.I)
            if match:
                new_status = match[1].lower()
                if status and status != new_status:
                    raise ValueError('报告总体结论冲突')
                status = new_status
            ids = re.search(r'(?:正式失败|精度失败|精度超阈)\s*(?:case|用例|ID)\s*[:：]\s*([0-9、,， ]+)', line, re.I)
            if ids:
                groups.append(dict(case_ids=list(map(int, re.findall(r'\d+', ids[1]))), criterion=line))
    if not status:
        raise ValueError('无法核实 ScatterAdd 报告的异常声明')
    if status == 'fault' and not groups:
        raise ValueError('无法从 ScatterAdd 报告核实异常用例 ID')
    return dict(analysis, verdict=dict(status=status), s3_analysis=dict(failure_groups=groups),
                exhaustive_flags=status == 'pass')
