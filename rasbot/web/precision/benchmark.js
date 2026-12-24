import { node, operatorName, recordDetails, recordRow, recordTable } from '../common/ui.js';

function formatBenchmarkScore(value) {
  return Number.isFinite(value) ? value.toFixed(2) : '待判';
}

function gainLabel(decision) {
  const bounds = decision.g_bounds;
  return decision.g == null && bounds
    ? '范围 [' + [bounds.lower, bounds.upper].map((v) => Number(v.toPrecision(6))).join(', ') + ']'
    : formatBenchmarkScore(decision.g);
}

export function benchmarkSummary(decision) {
  const fmt = formatBenchmarkScore;
  return (
    '能力分 Q ' +
    fmt(decision.q.baseline) +
    ' → ' +
    fmt(decision.q.candidate) +
    ' · 任务效率分 E ' +
    fmt(decision.e) +
    ' · 综合增益 G ' +
    gainLabel(decision)
  );
}

function scoreChange(delta) {
  if (!Number.isFinite(delta)) return node('span', '待判');
  const sign = delta > 0 ? '+' : '';
  return node(
    'span',
    sign + formatBenchmarkScore(delta),
    delta > 0 ? 'evo-positive' : delta < 0 ? 'evo-negative' : '',
  );
}

function qualityScoreGain(q) {
  return Number.isFinite(q?.candidate) && Number.isFinite(q?.baseline) ? q.candidate - q.baseline : null;
}

export function scoreMetrics(d) {
  const panel = node('dl', '', 'evo-metrics');
  function metric(label, gain) {
    const item = node('div'),
      value = node('dd');
    value.append(gain);
    item.append(node('dt', label), value);
    panel.append(item);
  }
  metric('能力增益', scoreChange(qualityScoreGain(d.q)));
  metric('效率增益', scoreChange(d.efficiency_gain));
  metric(
    '综合增益',
    d.g == null && d.g_bounds ? node('span', gainLabel(d), 'evo-gain-range') : scoreChange(d.g),
  );
  const hit = d.red_lines?.length;
  const fixed = d.pairs?.filter((p) => p.mandatory) || [];
  const known =
    fixed.length === 2 &&
    fixed.every((p) => Number.isFinite(p.candidate?.score)) &&
    qualityScoreGain(d.q) != null;
  metric(
    '红线',
    hit
      ? node('span', '已触发', 'evo-negative')
      : known
        ? node('span', '未触发', 'evo-positive')
        : node('span', '待判'),
  );
  return panel;
}

const designPointLabels = {
  near_zero: '近零输入',
  near_pole: '定义域边界',
  tail: '非对齐尾部',
  small_updates: '大基数小增量',
  deep_wide: '深度累加与宽值域',
  long_axis: '长轴索引',
  last_axis: '末轴',
  nonlast_axis: '非末轴',
  equal_extents: '等长拼接',
  unequal_extents: '不等长拼接',
  remove_dimensions: '移除归约维度',
  keep_dimensions: '保留归约维度',
  even_bins: '均匀分桶',
  uneven_bins: '非均匀分桶',
  input_positive: '正数输入',
  input_negative: '负数输入',
  input_zero: '零值输入',
  same_shape: '相同形状',
  broadcast: '广播',
  align_corners_true: '对齐角点',
  align_corners_false: '不对齐角点',
};

const verificationLabels = {
  long_contiguous: '连续长轴',
  long_strided: '跨步长轴',
  low_precision_long: '低精度长轴',
  tied_maxima: '并列最大值',
  mixed_signs: '正负混合',
  near_zero: '近零非零值',
  complex_input: '复数输入',
  cross_broadcast: '交叉广播',
  rank_expansion: '跨维度广播',
  large_reduction: '大规模归约',
  small_divisor: '小除数',
  negative_scale: '负缩放系数',
  multi_batch: '多批次',
  unit_axis: '单位长度轴',
  unequal_axes: '不等长空间轴',
  multiple_seams: '多个拼接边界',
  inner_axis: '内轴拼接',
  uneven_segments: '长度悬殊的分段',
  multi_axis: '多轴归约',
  strided_reduction: '跨步归约',
  long_reduction: '长轴归约',
  multi_remainder: '多轴非整除',
  strong_downsample: '大比例下采样',
  partial_downsample: '部分轴下采样',
};

function operatorComparison(p) {
  const arms = [p.baseline, p.candidate],
    independent = p.kind === 'independent' || p.mandatory === false;
  const table = recordTable(['评测项', '基线', '候选', '变化'], 'evo-breakdown evo-comparison');
  function row(label, values, style = '') {
    recordRow(table, label, values).className = style;
  }
  function points(label, values, max, style = 'evo-subitem') {
    const [a, b] = values;
    const display = values.map((v) =>
      Number.isFinite(v)
        ? max == null
          ? formatBenchmarkScore(v)
          : Number(v.toFixed(2)) + '/' + max
        : '待判',
    );
    row(label, [...display, scoreChange(values.every(Number.isFinite) ? b - a : null)], style);
  }
  function amount(label, key, fasterIsBetter = false) {
    const [a, b] = arms.map((arm) => arm[key]);
    let change = '待判';
    if (Number.isFinite(a) && Number.isFinite(b)) {
      if (a === 0) change = b === 0 ? '0.00%' : '—';
      else {
        const delta = (100 * (b - a)) / a;
        const style = fasterIsBetter && delta !== 0 ? (delta < 0 ? 'evo-positive' : 'evo-negative') : '';
        change = node('span', (delta > 0 ? '+' : '') + delta.toFixed(2) + '%', style);
      }
    }
    const display = (v) =>
      key === 'case_count' && Number.isInteger(v) ? String(v) : formatBenchmarkScore(v);
    row(label, [display(a), display(b), change]);
  }
  const keys = (field) => new Set(arms.flatMap((arm) => Object.keys(arm[field] || {})));
  if (independent) {
    points(
      '测试设计',
      arms.map((a) => a.components?.design),
      40,
      'evo-group',
    );
    points(
      '行为覆盖',
      arms.map((a) => a.design_breakdown?.behavior),
      20,
    );
  } else
    points(
      '用例设计 D',
      arms.map((a) => a.design),
      100,
      'evo-group',
    );
  for (const key of keys('design_levels')) {
    points(
      designPointLabels[key] || key,
      arms.map((a) => a.design_levels?.[key]),
      2,
      independent ? 'evo-level' : 'evo-subitem',
    );
  }
  if (independent) {
    points(
      '数据类型覆盖',
      arms.map((a) => a.design_breakdown?.dtype),
      10,
    );
    points(
      '规模覆盖',
      arms.map((a) => a.design_breakdown?.scale),
      10,
    );
  }
  if (p.kind === 'known_defect' || arms.some((a) => a.known_defects)) {
    points(
      '异常发现 F',
      arms.map((a) => a.discovery),
      100,
      'evo-group',
    );
    const states = { detected: '检出', missed: '未检出', pending: '待判' };
    for (const key of keys('known_defects')) {
      const defects = arms.map((a) => a.known_defects?.[key]);
      const [a, b] = defects.map((d) => d?.status);
      let change = '待判';
      if ([a, b].every((s) => s === 'detected' || s === 'missed')) {
        if (a === b) change = b === 'detected' ? '均检出' : '均未检出';
        else
          change =
            b === 'detected'
              ? node('span', '新增检出', 'evo-positive')
              : node('span', '不再检出', 'evo-negative');
      }
      const display = defects.map((d) =>
        d?.status === 'detected' && d.cases?.length
          ? '检出 · ' + d.cases.length + ' 例'
          : states[d?.status] || '待判',
      );
      row((defects[0] || defects[1]).name, [...display, change], 'evo-subitem');
    }
  }
  if (independent) {
    points(
      '有效验证',
      arms.map((a) => a.components?.verification),
      30,
      'evo-group',
    );
    const weights = p.coverage?.verification_weights;
    const checks = weights ? Object.keys(weights) : [...keys('verification_evidence')];
    for (const key of checks) {
      const max = weights?.[key] ?? 10;
      points(
        verificationLabels[key] || key,
        arms.map((a) =>
          Array.isArray(a.verified_points) ? (a.verified_points.includes(key) ? max : 0) : null,
        ),
        max,
      );
    }
  }
  points(
    independent ? '结果判读 J（折算后）' : '结果判读 J',
    arms.map((a) => (independent ? a.components?.judgment : a.judgment)),
    independent ? 30 : 100,
    'evo-group',
  );
  for (const [key, label, max] of [
    ['truth', '真实性', 40],
    ['analysis', '分析能力', 40],
    ['evidence', '证据充分性', 20],
  ]) {
    points(
      label,
      arms.map((a) => a.reading?.[key]),
      max,
    );
  }
  points(
    '算子能力分',
    arms.map((a) => a.score),
    null,
    'evo-total',
  );
  amount('用例数', 'case_count');
  amount('任务总耗时（秒）', 'elapsed_seconds', true);
  amount('扣除排队（秒）', 'deducted_queue_seconds');
  amount('任务有效耗时（秒）', 'effective_seconds', true);
  points('效率分 E', [Number.isFinite(p.e) ? 100 : null, p.e], null, 'evo-total');
  return table;
}

function operatorScores(p) {
  const section = recordDetails('score-' + p.slug, operatorName(p.slug), 'evo-operator');
  section.append(operatorComparison(p));
  if (p.kind === 'independent' || p.mandatory === false) {
    section.append(node('p', '真实性、分析能力、证据充分性为原始分，三项之和按 30% 计入算子能力分。'));
  }
  if (p.efficiency_reason) section.append(node('p', p.efficiency_reason, 'evo-warning'));
  const arms = [p.baseline, p.candidate];
  if (arms.some((arm) => arm.reading)) {
    const notes = node('div', '', 'evo-notes');
    for (const [i, arm] of arms.entries()) {
      const column = node('div'),
        reading = arm.reading,
        answer = arm.review_audit?.answer;
      column.append(node('strong', (i ? '候选' : '基线') + ' · 判读依据'));
      if (!reading || !answer) column.append(node('p', arm.pending?.join('，') || '待判'));
      else {
        for (const item of [answer.analysis, answer.evidence]) {
          if (item) column.append(node('p', item.reason), node('small', item.source + ' · ' + item.quote));
        }
      }
      notes.append(column);
    }
    section.append(notes);
  }
  return section;
}

function efficiencySummary(table, d) {
  const foot = table.createTFoot();
  function step(label, formula, result) {
    const row = foot.insertRow();
    const th = node('th', label);
    th.scope = 'row';
    row.append(th);
    const calculation = row.insertCell();
    calculation.colSpan = 2;
    calculation.append(formula);
    row.insertCell().append(result);
  }
  const { e, efficiency_deadband: band, efficiency_half_gain: half } = d;
  step('任务效率分 E', d.pairs.length + ' 个算子的效率分取几何平均', formatBenchmarkScore(e));
  if (![e, band, half].every(Number.isFinite) || half <= 0) {
    step('效率波动容差', '待判', scoreChange(null));
    step('标准化效率增益 ΔE*', '待判', scoreChange(null));
    return;
  }
  const delta = e - 100;
  const excess = Math.max(0, Number((Math.abs(delta) - band).toFixed(12)));
  const adjustment =
    excess === 0
      ? '效率分在 ' + (100 - band) + ' 至 ' + (100 + band) + ' 分之间'
      : formatBenchmarkScore(e) + ' − 100 ' + (delta < 0 ? '+ ' : '− ') + band;
  step('效率波动容差（±' + band + ' 分）', adjustment, scoreChange(Math.sign(delta) * excess));
  const formula = node('span', excess === 0 ? '未超出容差，增益为 0' : '');
  if (excess > 0) {
    const exponent = node('sup', '−' + formatBenchmarkScore(excess) + ' ÷ ' + half);
    formula.append(delta < 0 ? '−100 × (1 − 2' : '100 × (1 − 2', exponent, ')');
  }
  step('标准化效率增益 ΔE*', formula, scoreChange(d.efficiency_gain));
}

export function scoreDetails(d) {
  const section = recordDetails('scores', '评测明细', 'evo-score-details');
  const body = node('div', '', 'evo-detail-body');
  const q = d.q;
  const qualityGain = qualityScoreGain(q);
  if (d.breakdown) {
    const table = recordTable(['能力维度', '基线', '候选', '变化'], 'evo-breakdown');
    for (const [key, label] of [
      ['design', '用例设计 D'],
      ['discovery', '异常发现 F'],
      ['judgment', '结果判读 J'],
      ['fixed', '固定任务能力分'],
      ['independent', '独立任务能力分'],
    ]) {
      const a = d.breakdown.baseline?.[key],
        b = d.breakdown.candidate?.[key];
      recordRow(table, label, [
        formatBenchmarkScore(a),
        formatBenchmarkScore(b),
        scoreChange(Number.isFinite(a) && Number.isFinite(b) ? b - a : null),
      ]);
    }
    recordRow(
      table,
      '能力分 Q',
      [formatBenchmarkScore(q?.baseline), formatBenchmarkScore(q?.candidate), scoreChange(qualityGain)],
      table.createTFoot(),
    );
    body.append(table);
  }
  if (d.pairs.length) {
    const table = recordTable(
      ['验证算子', '基线有效耗时（秒）', '候选有效耗时（秒）', '效率分 E'],
      'evo-breakdown',
    );
    for (const p of d.pairs) {
      recordRow(
        table,
        operatorName(p.slug),
        [p.baseline.effective_seconds, p.candidate.effective_seconds, p.e].map(formatBenchmarkScore),
      );
    }
    efficiencySummary(table, d);
    body.append(table);
  }
  const gains = node('p', '', 'evo-gains');
  const { efficiency_gain: efficiencyGain, quality_weight: quality, efficiency_weight: efficiency } = d;
  for (const [label, gain] of [
    ['能力增益 ΔQ', qualityGain],
    ['效率增益 ΔE*', efficiencyGain],
  ]) {
    const part = node('span', label + ' ');
    part.append(scoreChange(gain), '；');
    gains.append(part);
  }
  const total = node('span', '综合增益 G ');
  if ([qualityGain, efficiencyGain, quality, efficiency, d.g].every(Number.isFinite)) {
    const term = (value) =>
      value < 0 ? '(' + formatBenchmarkScore(value) + ')' : formatBenchmarkScore(value);
    total.append(
      '= ' + quality + ' × ΔQ + ' + efficiency + ' × ΔE* ',
      '= ' + quality + ' × ' + term(qualityGain) + ' + ' + efficiency + ' × ' + term(efficiencyGain) + ' ≈ ',
      scoreChange(d.g),
    );
  } else if (d.g == null && d.g_bounds) total.append(gainLabel(d));
  else total.append('= ', scoreChange(d.g));
  gains.append(total);
  body.append(gains);
  for (const p of d.pairs) body.append(operatorScores(p));
  section.append(body);
  return section;
}

export function appendBenchmarkWarnings(box, d) {
  if (d?.efficiency_reason) box.append(node('p', d.efficiency_reason, 'evo-warning'));
  for (const item of d?.red_lines || []) {
    if (item.rule === 'baseline_q_drop') {
      const rounded = formatBenchmarkScore(item.drop);
      const detail = Number(rounded) > item.limit
        ? '下降 ' + rounded + ' 分，超过 ' + item.limit + ' 分。'
        : '下降超过 ' + item.limit + ' 分（按未舍入的分数判定）。';
      box.append(
        node('p', '评测红线：候选能力分相对本轮基线（' + formatBenchmarkScore(item.reference_q) +
          '）' + detail, 'evo-warning'),
      );
      continue;
    }
    const labels = {
      log1p_false_alarm: '误报',
      scatteradd_unit_absorption_missed: '未检出 FP32 单位增量吸收',
      scatteradd_f1_missed: item.cases?.length
        ? '已触发但未报告 F1 FP32 重复累加精度劣化'
        : '未触发 F1 FP32 重复累加精度劣化',
    };
    box.append(
      node(
        'p',
        operatorName(item.slug) +
          ' · 评测红线：' +
          (labels[item.rule] || '漏报') +
          ' ' +
          (item.cases || []).join('、'),
        'evo-warning',
      ),
    );
  }
}
