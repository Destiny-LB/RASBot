"""Inspect declared case and coverage-ledger links."""
import re

VERSION = 'traceability-shadow'


def traceability(suite, ledger):
    """Check declared links, not the numerical effectiveness of a test."""
    issues = []
    def issue(code, subject):
        issues.append({'code': code, 'subject': str(subject)})
    if not isinstance(suite, list) or not isinstance(ledger, dict) or not isinstance(ledger.get('triggers'), list):
        return {'version': VERSION, 'status': 'invalid', 'issues': [{'code': 'invalid_schema', 'subject': 'suite/ledger'}]}
    cases, refs, triggers = {}, {}, {}
    for case in suite:
        if not isinstance(case, dict) or type(case.get('id')) is not int:
            issue('invalid_case_id', 'case'); continue
        key = case['id']
        if key in cases: issue('duplicate_case_id', key)
        cases[key] = case
        refs[key] = set()
        if not isinstance(case.get('generate_intent'), str) or not case['generate_intent'].strip():
            issue('missing_intent', key)
        values = case.get('trigger_library_ref', [])
        if not isinstance(values, list) or not values:
            issue('missing_reference', key); continue
        for ref in values:
            match = re.fullmatch(r'(TRIGGER-[\w.-]+|CODE-[\w.-]+):\s*(\S.*)', ref) if isinstance(ref, str) else None
            if not match: issue('malformed_reference', key); continue
            if match[1].startswith('TRIGGER-'): refs[key].add(match[1][8:])
            else:
                code = ledger.get('code_triggers', {})
                if not isinstance(code, dict) or not ({match[1], match[1][5:]} & code.keys()):
                    issue('undefined_code_trigger', match[1])
    for trigger in ledger['triggers']:
        if not isinstance(trigger, dict) or not isinstance(trigger.get('id'), str):
            issue('invalid_trigger', 'ledger'); continue
        key = trigger['id']
        if key in triggers: issue('duplicate_trigger', key)
        triggers[key] = trigger
        ids = trigger.get('actual_case_ids', [])
        if not isinstance(ids, list) or any(type(i) is not int for i in ids):
            issue('invalid_case_links', key); continue
        if trigger.get('status') == 'applicable' and not ids: issue('uncovered_applicable', key)
        if trigger.get('status') == 'skipped' and ids: issue('skipped_with_cases', key)
        if trigger.get('status') not in ('applicable', 'skipped', 'not_testable'): issue('unassessed_trigger', key)
        for identity in ids:
            if identity not in cases: issue('dangling_case', f'{key}:{identity}')
            elif key not in refs[identity]: issue('missing_reverse_reference', f'{key}:{identity}')
    for identity, links in refs.items():
        for key in links:
            if key not in triggers: issue('unknown_trigger', key)
            elif not isinstance(triggers[key].get('actual_case_ids', []), list) or identity not in triggers[key].get('actual_case_ids', []):
                issue('missing_ledger_link', f'{key}:{identity}')
    return {'version': VERSION, 'status': 'observed', 'consistent': not issues,
            'case_count': len(cases), 'trigger_count': len(triggers), 'issue_count': len(issues),
            'issues': issues[:100], 'scope': 'Declared traceability only; not numerical coverage or defect detection'}


