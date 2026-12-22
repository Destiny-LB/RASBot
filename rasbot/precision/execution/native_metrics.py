"""Read ATK statistic workbooks on the queue host; emit measured threshold violations."""
import ast
import json
import math
from pathlib import Path
import posixpath
import re
import sys
import xml.etree.ElementTree as ET
import zipfile


# ATK reports the three value classes together for each failing output position.
_VALUE_CLASS = r'(normal|nan|(?:positive_|negative_)?inf)\b'
_POSITION = re.compile(
    rf'\bgolden\s*=\s*{_VALUE_CLASS}\s*,\s*benchmark\s*=\s*{_VALUE_CLASS}\s*,\s*npu\s*=\s*{_VALUE_CLASS}'
)


def statistic_rows(book):
    sheets = ET.fromstring(book.read('xl/workbook.xml')).findall('.//{*}sheet')
    sheet = next((s for s in sheets if s.get('name') == 'statistic'), None)
    if sheet is None:
        return
    identity = next((v for k, v in sheet.attrib.items() if k.endswith('}id')), None)
    links = ET.fromstring(book.read('xl/_rels/workbook.xml.rels'))
    target = next((r.get('Target') for r in links if r.get('Id') == identity), None)
    if not target:
        return
    part = posixpath.normpath(posixpath.join('xl', target)).lstrip('/')
    strings = []
    if 'xl/sharedStrings.xml' in book.namelist():
        strings = [''.join(s.itertext()) for s in ET.fromstring(book.read('xl/sharedStrings.xml'))]
    columns = {}
    with book.open(part) as stream:
        for _, row in ET.iterparse(stream, events=('end',)):
            if not row.tag.endswith('}row'):
                continue
            values = {}
            for cell in row:
                col = re.match(r'[A-Z]+', cell.get('r'))[0]
                value = ''.join(cell.itertext())
                values[col] = strings[int(value)] if cell.get('t') == 's' else value
            if not columns:
                columns = {v: k for k, v in values.items()}
                if not {'编号','精度详情'} <= columns.keys():
                    return
            else:
                yield values.get(columns['编号'], ''), values.get(columns['精度详情'], '')
            row.clear()


def violations(raw):
    if 'False' not in raw:
        return
    try:
        details = ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        return
    if not isinstance(details, dict):
        return
    for entries in details.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get('result') is not False:
                continue
            error = str(entry.get('error_info') or '')
            for golden, benchmark, npu in _POSITION.findall(error.lower()):
                if golden == benchmark == 'normal' and npu.endswith('inf'):
                    yield dict(metric='finite_reference_overflow')
                elif len({golden, benchmark, npu}) > 1:
                    yield dict(metric='nonfinite_mismatch', golden=golden, benchmark=benchmark, npu=npu)
            indicators = entry.get('new_benchmark_indicate') or {}
            for metric, actual, limit in re.findall(
                    r'([\w]+)\(([+\-\d.eE]+)\)超过阈值\(([+\-\d.eE]+)\)', error):
                try:
                    value, threshold = float(actual), float(limit)
                except ValueError:
                    continue
                if math.isfinite(value) and math.isfinite(threshold) and value > threshold:
                    reading = dict(metric=metric, value=value, threshold=threshold)
                    if metric == '均方根误差比例' and isinstance(indicators, dict):
                        rmse = indicators.get('Actual_均方根误差')
                        if type(rmse) in (float, int) and math.isfinite(rmse) and rmse >= 0:
                            reading['actual_rmse'] = rmse
                    yield reading


def collect(root):
    result = {}
    for file in root.rglob('*.xlsx'):
        if not file.resolve().is_relative_to(root.resolve()):
            continue
        try:
            with zipfile.ZipFile(file) as book:
                rows = [(case, list(violations(raw))) for case, raw in statistic_rows(book) if case.isdecimal()]
        except (zipfile.BadZipFile, ET.ParseError, KeyError, IndexError, ValueError, TypeError, StopIteration):
            continue
        for case, measurements in rows:
            if measurements:
                bucket = result.setdefault(case, [])
                bucket.extend(item for item in measurements if item not in bucket)
    return result


if __name__ == '__main__':
    print(json.dumps(collect(Path(sys.argv[1]))))
