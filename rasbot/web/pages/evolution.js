import {
  $,
  confirmAction,
  improvementGoal,
  node,
  operatorName,
  populateAgentPicker,
  recordDetails,
  recordFields,
  recordLog,
  pageActions,
  settingsToast,
  uiLanguage,
} from '../common/ui.js';
import { evolutionLabels, evolutionStages, statusBadge, taskStateLabel } from '../common/status.js';
import { api, loadAgents } from '../api.js';
import { appendEvidence } from '../precision/task.js';
import { navigate, routeParam } from '../router.js';
import { appendBenchmarkWarnings, scoreDetails, scoreMetrics } from '../precision/benchmark.js';

let evoPage = 1,
  evoPages = 1,
  evoRequest = 0;

const operations = pageActions();
const analysisCells = new Map();

function analysisCell(runId, trial, taskButton) {
  const id = trial.task_id;
  const cellKey = runId + '-' + trial.role + '-' + id;
  if (analysisCells.has(cellKey)) {
    const cell = analysisCells.get(cellKey);
    cell.replaceChild(taskButton, cell.firstChild);
    return cell;
  }
  const cell = node('div', undefined, 'analysis-cell'),
    toggle = node('button', '查看诊断 ▾'),
    output = node('div', undefined, 'analysis-output');
  output.id = 'analysis-' + cellKey;
  output.hidden = true;
  output.setAttribute('aria-live', 'polite');
  toggle.setAttribute('aria-controls', output.id);
  toggle.setAttribute('aria-expanded', 'false');
  const labels = {
    task_succeeded: '任务成功',
    validation_failure: '产物验证失败',
    execution_failure: '执行失败',
    interrupted: '已中断',
    in_progress: '进行中',
    available: '可读取',
    unavailable: '暂无证据',
    unreadable: '无法读取',
    'task.created': '任务创建',
    queued: '排队',
    preparing: '工作区准备',
    engine_running: '引擎执行',
    validating: '交付验证',
    stopping: '停止中',
  };
  const label = (k) => labels[k] || taskStateLabel(k);
  async function load() {
    toggle.disabled = true;
    delete output.dataset.failed;
    output.textContent = '正在读取诊断…';
    try {
      const { diagnosis: d, evidence } = await api('analysis?task_id=' + encodeURIComponent(id));
      const toolKinds = {
        read: '读取',
        edit: '编辑',
        delete: '删除',
        move: '移动',
        search: '搜索',
        execute: '执行',
        think: '思考',
        fetch: '网络请求',
        switch_mode: '模式切换',
        other: '其他',
      };
      const failures = Object.entries(d.tool_failures).map(([k, v]) => (toolKinds[k] || '其他') + ' × ' + v);
      const phases = Object.entries(d.phase_seconds).map(([k, v]) => label(k) + ' ' + v + ' 秒');
      output.replaceChildren(
        node('p', '执行状态：' + label(d.category) + ' · 轨迹证据：' + label(d.context_status)),
      );
      if (d.validation_reason) output.append(node('p', '验证原因：' + d.validation_reason));
      output.append(
        node(
          'p',
          '工具失败：' +
            (failures.join('；') ||
              (d.context_status === 'available' ? '无已记录失败' : '轨迹不可用，无法统计')),
        ),
        node('p', '已结束阶段耗时（含等待）：' + (phases.join('；') || '暂无')),
      );
      appendEvidence(output, evidence);
    } catch (e) {
      output.dataset.failed = 'true';
      output.textContent = '读取失败：' + e.message + '。收起后重新展开可重试。';
    } finally {
      toggle.disabled = false;
    }
  }
  toggle.onclick = () => {
    output.hidden = !output.hidden;
    toggle.textContent = output.hidden ? '查看诊断 ▾' : '收起诊断 ▴';
    toggle.setAttribute('aria-expanded', String(!output.hidden));
    if (!output.hidden && (!output.childNodes.length || output.dataset.failed === 'true')) load();
  };
  cell.append(taskButton, toggle, output);
  analysisCells.set(cellKey, cell);
  return cell;
}

function evolutionEnded(r) {
  return ['succeeded', 'not_qualified', 'failed', 'cancelled', 'inconclusive'].includes(r.state);
}

function developmentActivityText(event) {
  const labels = {
    pending: '等待执行',
    in_progress: '执行中',
    completed: '已完成',
    failed: '失败',
    succeeded: '已结束',
    unknown: '结果未确认',
  };
  return event.title + ' · ' + (labels[event.status] || event.status);
}

let activeEvolutionAgents = new Set(),
  submittingEvolutionAgents = new Set(),
  baselineChoices = {},
  selectedBaseline = null,
  baselineVersions = null;

function evolutionRecordHeader(r) {
  const header = node('div', '', 'evo-record-header');
  const heading = node('div', '', 'evo-record-heading'),
    title = node('h3', '', 'evo-title');
  const style =
    { succeeded: 'good', failed: 'bad', not_qualified: 'wait', cancelled: 'wait', inconclusive: 'wait' }[r.state] ||
    'active';
  title.append(
    node('span', r.agent_name || 'Agent'),
    node('span', '·', 'evo-title-separator'),
    node('span', r.id, 'evo-run-id'),
    node('span', evolutionLabels[r.state] || r.state, 'status ' + style),
  );
  heading.append(title);
  const goal = r.evolution_goal?.trim();
  if (goal) heading.append(improvementGoal(goal));
  const meta = node('div', '', 'evo-meta');
  if (evolutionStages[r.stage]) meta.append(node('span', evolutionStages[r.stage]));
  const total = 2 * r.slugs.length;
  meta.append(
    node('span', r.candidate ? '候选已生成' : evolutionEnded(r) ? '未生成候选' : '等待候选'),
    node('span', '已启动任务 ' + r.trials.length + '/' + total),
  );
  if (r.policy.hardware?.protocol === 'native-cycle')
    meta.append(node('span', '已回收报告 ' + r.trials.filter((t) => t.report_status).length + '/' + total));
  if (r.created) {
    const created = node('time', '创建于 ' + new Date(r.created).toLocaleString(uiLanguage));
    created.dateTime = r.created;
    meta.append(created);
  }
  header.append(heading);
  const actions = node('div', '', 'evo-record-actions');
  header.append(actions, meta);
  for (const [label, version] of [
    ['查看基线版本', r.baseline],
    ['查看候选版本', r.candidate],
  ]) {
    if (!version) continue;
    const view = node('button', label);
    view.onclick = () => {
      location.hash = '#version-panel?version=' + encodeURIComponent(version);
    };
    actions.append(view);
  }
  if (!evolutionEnded(r)) {
    const button = node('button', '停止演进');
    button.onclick = async () => {
      try {
        await api('evolution/cancel', { id: r.id });
        await loadEvolution();
      } catch (e) {
        $('evo-message').textContent = e.message;
      }
    };
    actions.append(button);
  } else {
    const remove = node('button', '删除记录', 'delete-record');
    remove.onclick = () =>
      operations.run(async () => {
        const dialog = $('evolution-delete-dialog');
        $('evolution-delete-id').textContent = '演进 ID：' + r.id;
        if (await confirmAction(dialog, 'delete')) {
          await api('evolution/delete', { id: r.id });
          if (linkedRunId() === r.id) setEvolutionPage(evoPage);
          await loadEvolution();
        }
      });
    actions.append(remove);
  }
  return header;
}

function trialDetails(r) {
  const section = recordDetails('tasks', '任务对比', 'evo-evidence');
  const tasks = node('div', '', 'evolution-task-pairs');
  for (const slug of new Set(r.trials.map((t) => t.slug))) {
    const pair = node('div', '', 'evolution-task-pair');
    for (const role of ['baseline', 'candidate']) {
      const trial = r.trials.find((t) => t.slug === slug && t.role === role);
      const label = role === 'baseline' ? '基线版本' : '候选版本';
      if (!trial) {
        pair.append(node('div', label + ' · 暂无任务', 'notice'));
        continue;
      }
      const header = node('div', '', 'trial-header'),
        meta = node('div', '', 'trial-meta');
      const status = trial.terminal_state || (r.state === 'cancelled' ? 'cancelled' : 'pending');
      meta.append(
        node('span', label, 'trial-role'),
        status === 'pending' ? node('span', '等待 / 执行中', 'status wait') : statusBadge(status),
      );
      const button = node('button', '打开执行会话 ↗', 'trial-session');
      button.onclick = () => {
        navigate('#execution-engine', trial.task_id);
      };
      header.append(meta, node('h4', operatorName(slug, r.task_titles?.[slug])), button);
      pair.append(analysisCell(r.id, trial, header));
    }
    tasks.append(pair);
  }
  section.append(tasks);
  return section;
}

function runDetails(r) {
  const section = recordDetails('run', '演进轨迹', 'evo-run-details');
  const body = node('div', '', 'evo-detail-body');
  body.append(
    recordFields([
      ['对照基线', r.baseline],
      ['候选版本', r.candidate || (evolutionEnded(r) ? '未生成候选' : '等待候选')],
      ['评测快照指纹', r.evaluator_id],
      ['模型', r.model.providerID + '/' + r.model.id],
    ]),
  );
  const dev = r.development;
  if (dev) {
    const status =
      dev.status === 'frozen'
        ? '已冻结'
        : { ready: '就绪', failed: '失败' }[dev.status] || evolutionLabels[r.state] || dev.status;
    const details = recordDetails('development', '候选开发 · ' + status);
    details.append(
      recordFields([
        ['开发目录', dev.root],
        ['开发会话', dev.session_id || '待创建'],
        ['源码冻结', dev.frozen || '尚未冻结'],
        ['平台基础验收', dev.delivery ? '通过' : dev.delivery_feedback || '等待引擎交付'],
      ]),
    );
    const events = dev.activities || [];
    const activity = recordDetails(
      'activity',
      '候选开发活动 · ' + (events.length >= 30 ? '最近 30 条' : events.length + ' 条'),
    );
    activity.append(
      events.length ? recordLog(events, developmentActivityText) : node('p', '暂无引擎活动记录'),
    );
    body.append(details, activity);
  }
  for (const t of r.trials) {
    if (!t.evaluation) continue;
    const j = t.evaluation,
      role = t.role === 'baseline' ? '基线' : '候选';
    const evidence = recordDetails(
      'evidence-' + t.task_id,
      '证据核验 · ' + role + ' · ' + t.slug + ' · ' + (evolutionLabels[j.state] || j.state),
    );
    evidence.append(
      node('pre', JSON.stringify({ evaluation: j, source_task: t.task_id, suites: t.suite_jobs }, null, 2)),
    );
    body.append(evidence);
  }
  const timeline = recordDetails('timeline', '执行时间线 · ' + r.timeline.length + ' 个事件');
  timeline.append(recordLog(r.timeline, (t) => t.event));
  body.append(timeline);
  section.append(body);
  return section;
}

function evolutionRecord(r) {
  const box = node('article');
  box.dataset.runId = r.id;
  box.append(evolutionRecordHeader(r));
  const failure =
    ['failed', 'inconclusive', 'cancelling'].includes(r.state) && (r.decision?.reason || r.reason);
  const warning = [failure || (!r.reason && r.last_error), r.archive_error].filter(Boolean).join(' · ');
  if (warning && warning !== r.paired_evidence_issue) box.append(node('p', warning, 'evo-warning'));
  const d = !r.paired_evidence_issue && r.decision?.schema === 'precision-benchmark' ? r.decision : null;
  if (d) box.append(scoreMetrics(d));
  if (r.paired_evidence_issue) box.append(node('p', r.paired_evidence_issue, 'evo-warning'));
  if (d) appendBenchmarkWarnings(box, d);
  if (r.policy.hardware && !r.trials.length && !d?.pairs?.length)
    box.append(node('p', '当前任务算子：' + r.slugs.map((slug) => operatorName(slug)).join('、')));
  const latest = r.development?.activities?.at(-1);
  if (latest && !evolutionEnded(r))
    box.append(
      node(
        'p',
        '最近开发活动：' +
          developmentActivityText(latest) +
          ' · ' +
          new Date(latest.time).toLocaleString(uiLanguage),
      ),
    );
  if (d) box.append(scoreDetails(d));
  else if (!r.paired_evidence_issue && r.decision?.decision_policy)
    box.append(node('p', '已记录的评价策略：' + r.decision.decision_policy));
  if (r.scores)
    box.append(
      node(
        'p',
        `任务验收：基线通过 ${r.scores.baseline_passes}/${r.scores.tasks_per_arm} → 候选通过 ${r.scores.candidate_passes}/${r.scores.tasks_per_arm}`,
      ),
    );
  if (r.trials.length) box.append(trialDetails(r));
  box.append(runDetails(r));
  return box;
}

function linkedRunId() {
  return routeParam('#evaluation-panel', 'run');
}

function setEvolutionPage(page) {
  if (linkedRunId()) history.replaceState(null, '', '#evaluation-panel');
  evoPage = page;
}

async function loadEvolution(locate = false) {
  const request = ++evoRequest;
  const target = linkedRunId();
  const query = new URLSearchParams({ page: evoPage, page_size: $('evo-page-size').value });
  if (target) query.set('run_id', target);
  let data;
  try {
    data = await api('evolution?' + query);
  } catch (e) {
    if (request !== evoRequest) return;
    baselineVersions = {};
    renderSelection();
    throw e;
  }
  if (request !== evoRequest) return;
  activeEvolutionAgents = new Set(data.active_agents || []);
  baselineVersions = data.baseline_versions;
  baselineChoices = data.baseline_choices || {};
  renderSelection();
  evoPage = data.page;
  evoPages = data.pages;
  const runList = $('evo-runs');
  const expanded = new Set();
  for (const box of runList.querySelectorAll('article')) {
    for (const details of box.querySelectorAll('details[open]'))
      expanded.add(box.dataset.runId + ':' + details.dataset.section);
  }
  const records = data.runs.map(evolutionRecord);
  for (const box of records) {
    for (const details of box.querySelectorAll('details'))
      details.open = expanded.has(box.dataset.runId + ':' + details.dataset.section);
  }
  runList.replaceChildren(...records);
  for (const [key, cell] of analysisCells) {
    if (!runList.contains(cell)) analysisCells.delete(key);
  }
  if (target && target === linkedRunId()) {
    const record = records.find((box) => box.dataset.runId === target);
    if (record) {
      record.classList.add('linked-run');
      if (locate) record.scrollIntoView({ block: 'start', behavior: 'instant' });
    } else {
      setEvolutionPage(data.page);
      settingsToast('关联的演进记录已不存在。', 4000);
    }
  }
  if (!data.total) runList.append(node('p', '暂无演进记录'));
  $('evo-page-info').textContent = `第 ${data.page} / ${data.pages} 页 · 共 ${data.total} 条`;
  $('evo-prev').disabled = data.page <= 1;
  $('evo-next').disabled = data.page >= data.pages;
}

function evolutionInputs() {
  const { ids, slugs } = evaluationSelection();
  return { source_ids: ids, slugs };
}

function evolutionError(message) {
  const translations = {
    'Select historical task runs to diagnose and distinct evaluation operators':
      '请选择要诊断的历史任务和不同的评测算子。',
    'Selected historical runs must be completed tasks belonging to this Agent':
      '用于诊断的历史任务必须属于当前 Agent 且已结束。',
    'Unknown evaluation task': '评测任务不存在，请刷新任务列表后重试。',
    'Agent does not support evolution': '当前 Agent 尚不支持自主演进。',
  };
  return (
    translations[message] ||
    (/^[\u3400-\u9fff]/.test(message || '')
      ? message
      : '启动未能确认，请检查执行引擎连接并刷新演进历史，确认是否已创建任务后再重试。')
  );
}

let evolutionChoices = null,
  choicesLoading = false;

function evolutionChoice(value, name, checked) {
  const label = node('label'),
    check = node('input');
  check.type = 'checkbox';
  check.value = value;
  check.checked = checked;
  label.dataset.search = name + ' ' + value;
  label.append(check, node('span', name, 'source-name'));
  return label;
}

function evaluationSelection() {
  const checked = (id) => Array.from($(id).querySelectorAll('input:checked'), (o) => o.value);
  const ids = checked('evo-sources');
  const sources = (evolutionChoices?.source_choices || []).filter((t) => ids.includes(t.id));
  const independent = checked('evo-slugs');
  return { ids, sources, independent, slugs: independent };
}

function refreshIndependentOptions(initial = false, preferred) {
  const { sources, independent } = evaluationSelection();
  const diagnosis = new Set(sources.flatMap((t) => t.independent_exclusions || [t.slug]));
  const pool = evolutionChoices.pool.filter((slug) => !diagnosis.has(slug));
  const selected = initial ? [] : independent.filter((slug) => pool.includes(slug));
  if (pool.length && !selected.length) {
    const index = $('evo-agent').value === 'precision' ? Math.floor(Math.random() * pool.length) : 0;
    selected.push(pool.includes(preferred) ? preferred : pool[index]);
  }
  $('evo-slugs').replaceChildren(
    ...pool.map((slug) =>
      evolutionChoice(slug, operatorName(slug, evolutionChoices.task_titles[slug]), selected.includes(slug)),
    ),
  );
}

function renderSelection() {
  const agentId = $('evo-agent').value;
  const busy = activeEvolutionAgents.has(agentId) || submittingEvolutionAgents.has(agentId);
  const current = baselineVersions?.[agentId];
  const field = $('evo-baseline');
  const choices = baselineVersions?.[agentId] !== undefined ? baselineChoices[agentId] || [] : [];
  const versionIds = choices.includes(current) ? [current, ...choices.filter((id) => id !== current)] : choices;
  const wanted = selectedBaseline ?? current;
  const baseline = versionIds.includes(wanted) ? wanted : '';
  const key = JSON.stringify([current, versionIds, !baseline, !!baselineVersions, !!agentId]);
  if (field.dataset.options !== key) {
    field.dataset.options = key;
    const options = versionIds.map((id) => new Option(id === current ? id + '（当前采用）' : id, id));
    if (!baseline) {
      const label = !baselineVersions || !agentId ? '正在读取基线版本…' :
        versionIds.length ? '基线版本不可用，请重新选择' : '基线版本暂不可用';
      options.unshift(new Option(label, ''));
      options[0].disabled = true;
    }
    field.replaceChildren(...options);
  }
  field.value = baseline;
  field.disabled = busy || !versionIds.length;

  $('evo-start').textContent = busy ? '当前 Agent 演进中' : '启动演进';
  if (!evolutionChoices) {
    $('evo-start').disabled = true;
    return;
  }
  const { ids, sources, independent } = evaluationSelection();
  for (const check of $('evo-slugs').querySelectorAll('input'))
    check.disabled = independent.length >= 2 && !check.checked;
  for (const id of ['evo-sources', 'evo-slugs']) filterEvolutionOptions(id);
  const title = (k) => operatorName(k, evolutionChoices.task_titles[k]);
  const diagnosisError = !ids.length ? '请选择要诊断的历史任务。' : '';
  const validationError = !independent.length ? '请选择至少一个独立验证算子。' : '';
  const invalid =
    diagnosisError ||
    validationError ||
    (evolutionChoices.benchmark_ready === false ? evolutionChoices.reason : '');
  const diagnosis = sources.map((t) => t.id.slice(0, 8) + ' · ' + title(t.slug));
  const diagnosisLine = node(
    'span',
    '所选历史任务：' + (diagnosis.join('、') || '尚未选择') + (diagnosisError ? ' · ' + diagnosisError : ''),
  );
  const validationLine = node(
    'span',
    '所选独立验证算子：' +
      (independent.map(title).join('、') || '尚未选择') +
      (validationError ? ' · ' + validationError : ''),
  );
  diagnosisLine.style.display = validationLine.style.display = 'block';
  const summary = $('evo-final-selection');
  summary.replaceChildren(diagnosisLine, validationLine);
  if (evolutionChoices.benchmark_ready === false) {
    summary.append(node('span', evolutionChoices.reason));
  } else if (evolutionChoices.benchmark_fixed) {
    const fixedNames = evolutionChoices.benchmark_fixed.map((slug) =>
      slug.replace(/^ops-.+?-v[0-9]+-(?=aclnn)/, ''),
    );
    if (fixedNames.length) summary.append(node('span', '固定验证算子：' + fixedNames.join('、')));
  }

  $('evo-start').disabled =
    busy ||
    !baseline ||
    choicesLoading ||
    !!invalid ||
    independent.length < 1 ||
    independent.length > 2 ||
    !$('evo-goal').value.trim();
}

function filterEvolutionOptions(id) {
  const input = $(id + '-search'),
    query = input.value.trim().toLowerCase();
  let matches = 0;
  for (const option of $(id).children) {
    const text = option.dataset.search.toLowerCase();
    option.hidden = !text.includes(query);
    if (!option.hidden) matches++;
  }
  $(id + '-empty').hidden = !query || matches > 0;
}

function centerEvolutionChoices() {
  requestAnimationFrame(() => {
    if ($('evaluation-panel').hidden) return;
    for (const id of ['evo-sources', 'evo-slugs']) {
      const list = $(id);
      const selected = [...list.children].filter((o) => !o.hidden && o.querySelector('input:checked'));
      if (!selected.length) continue;
      const first = selected[0].getBoundingClientRect();
      const last = selected[selected.length - 1].getBoundingClientRect();
      const bottom = last.bottom - first.top <= list.clientHeight ? last.bottom : first.bottom;
      const viewportTop = list.getBoundingClientRect().top + list.clientTop;
      list.scrollTop += (first.top + bottom) / 2 - viewportTop - list.clientHeight / 2;
    }
  });
}

async function loadEvolutionChoices() {
  if (choicesLoading) return;
  choicesLoading = true;
  $('evo-agent').disabled = true;
  $('evo-message').textContent = '';
  renderSelection();
  try {
    populateAgentPicker('evo-agent', await loadAgents());
    renderSelection();
    const query = new URLSearchParams({ agent_id: $('evo-agent').value || 'precision' });
    const d = await api('evolution/recommendation?' + query);
    evolutionChoices = d;
    for (const id of ['evo-sources', 'evo-slugs']) $(id).replaceChildren();
    for (const [index, t] of d.source_choices.entries()) {
      const full = operatorName(t.slug, d.task_titles[t.slug]);
      const name = full.replace(/^ops-.+?-v[0-9]+-(?=aclnn)/, '');
      const label = evolutionChoice(t.id, name, index === 0);
      const status = statusBadge(t.state);
      const version = '版本' + (t.version || '未记录');
      label.title = [full, status.textContent, version, '任务 ' + t.id].join(' · ');
      label.dataset.search = label.title + ' ' + t.slug;
      label.append(node('small', version + ' · ' + t.id.slice(0, 8)), status);
      $('evo-sources').append(label);
    }
    refreshIndependentOptions(true, d.slugs?.[0]);
  } catch (e) {
    $('evo-message').textContent = '任务选择加载失败：' + e.message;
  } finally {
    choicesLoading = false;
    $('evo-agent').disabled = false;
    renderSelection();
    centerEvolutionChoices();
  }
}

export function enter() {
  baselineVersions = null;
  renderSelection();
  if (!evolutionChoices) loadEvolutionChoices();
  centerEvolutionChoices();
  return loadEvolution(true).catch((e) => ($('evo-message').textContent = e.message));
}
export function leave() {
  ++evoRequest;
}
export function poll() {
  return loadEvolution().catch(() => {});
}

export function init() {
  $('evo-prev').onclick = () => {
    setEvolutionPage(Math.max(1, evoPage - 1));
    loadEvolution().catch((e) => ($('evo-message').textContent = e.message));
  };
  $('evo-next').onclick = () => {
    setEvolutionPage(Math.min(evoPages, evoPage + 1));
    loadEvolution().catch((e) => ($('evo-message').textContent = e.message));
  };
  $('evo-page-size').onchange = () => {
    setEvolutionPage(1);
    loadEvolution().catch((e) => ($('evo-message').textContent = e.message));
  };
  $('evo-baseline').onchange = () => {
    selectedBaseline = $('evo-baseline').value;
    renderSelection();
  };
  $('evo-goal').addEventListener('input', renderSelection);
  $('evo-start').onclick = async () => {
    const b = $('evo-start'),
      agentId = $('evo-agent').value;
    const baseline = $('evo-baseline').value;
    if (b.disabled || !baseline || submittingEvolutionAgents.has(agentId) || activeEvolutionAgents.has(agentId))
      return;
    if (!$('evo-goal').value.trim()) {
      $('evo-message').textContent = '请填写改进目标';
      $('evo-goal').focus();
      return;
    }
    submittingEvolutionAgents.add(agentId);
    renderSelection();
    $('evo-message').textContent = '';
    try {
      await api('evolution/start', {
        agent_id: agentId,
        baseline_version: baseline,
        evolution_goal: $('evo-goal').value,
        ...evolutionInputs(),
      });
      activeEvolutionAgents.add(agentId);
      if ($('evo-agent').value === agentId) selectedBaseline = null;
      if (evolutionChoices && $('evo-agent').value === agentId) refreshIndependentOptions(true);
      $('evo-goal').value = '';
      setEvolutionPage(1);
      settingsToast('已启动自主演进，关闭页面不影响运行。', 4000);
    } catch (e) {
      settingsToast(evolutionError(e.message), 6000);
    } finally {
      // Refresh the baseline even if the submitted version was rejected. Never retry the POST.
      if (!$('evaluation-panel').hidden) await loadEvolution().catch(() => {});
      submittingEvolutionAgents.delete(agentId);
      renderSelection();
    }
  };
  for (const id of ['evo-sources', 'evo-slugs']) {
    $(id + '-search').addEventListener('input', () => filterEvolutionOptions(id));
  }
  $('evo-sources').onchange = () => {
    if (evolutionChoices) refreshIndependentOptions();
    renderSelection();
  };
  $('evo-slugs').onchange = renderSelection;
  $('evo-start').disabled = true;
  $('evo-agent').onchange = () => {
    if (choicesLoading) return;
    selectedBaseline = null;
    evolutionChoices = null;
    loadEvolutionChoices();
  };
}
