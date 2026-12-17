"""Interpret archived ScatterAdd reports for the benchmark."""
import re
from html import unescape


def analysis_view(bundle):
    """Prefer native structured results; accept explicit, scoped facts in text reports."""
    analysis = bundle['analysis']
    if not isinstance(analysis, dict):
        raise ValueError('分析报告格式无效')
    section = analysis.get('s3_analysis')
    if isinstance(section, dict) and isinstance(section.get('failure_groups'), list):
        return analysis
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
