import { api, loadAgents } from '../api.js';
import {
  $,
  confirmAction,
  improvementGoal,
  node,
  populateAgentFilter,
  recordRow,
  recordTable,
  uiLanguage,
} from '../common/ui.js';
import { routeParam } from '../router.js';
import { evolutionLabels } from '../common/status.js';
import { benchmarkSummary, scoreDetails } from '../precision/benchmark.js';

let auditVersions = [],
  auditSelected = null;

async function loadVersions() {
  const [data, agents] = await Promise.all([api('versions'), loadAgents()]);
  auditVersions = data.versions;
  populateAgentFilter('version-agent', agents);
  const target = routeParam('#version-panel', 'version');
  if (target) {
    const v = auditVersions.find((item) => item.id === target);
    if (v?.agent_id !== $('version-agent').value) $('version-agent').value = '';
    auditSelected = target;
  }
  renderVersions(target);
}

function adoptionLabel(v) {
  return v.adopted ? '当前采用' : '未采用';
}

function lineageStatus(v, reverted) {
  if (v.adopted) return ['当前采用', 'good'];
  if (!v.parent) return ['初始版本', ''];
  const promotion = v.adoptions.find((event) => !event.reverts);
  if (promotion) return reverted.has(promotion.seq) ? ['已回滚', 'wait'] : ['曾采用', ''];
  const run = v.evaluations.find((item) => item.role === 'candidate');
  if (!run) return ['未采用', ''];
  const styles = {
    promoted: '',
    rejected: '',
    inconclusive: 'wait',
    failed: 'bad',
    cancelled: '',
    cancelling: 'wait',
  };
  return Object.hasOwn(styles, run.state)
    ? [evolutionLabels[run.state], styles[run.state]]
    : ['评测中', 'active'];
}

function lineageGroup(versions) {
  const group = node('li', '', 'lineage-group'),
    heading = node('div', '', 'lineage-heading');
  heading.append(node('span', versions[0].agent_name), node('small', versions.length + ' 个版本'));
  const roots = node('ul'),
    branches = new Map(),
    reverted = new Set();
  for (const v of versions) {
    branches.set(v.id, node('li', '', 'lineage-node'));
    for (const event of v.adoptions) if (event.reverts) reverted.add(event.reverts);
  }
  for (const v of versions) {
    const item = branches.get(v.id),
      parent = branches.get(v.parent);
    const button = node('button', '', 'lineage-version');
    button.dataset.version = v.id;
    button.classList.toggle('is-current', v.adopted);
    button.classList.toggle('is-root', !v.parent);
    button.setAttribute('aria-pressed', 'false');
    button.title = v.id;
    button.onclick = () => selectVersion(v.id);
    const body = node('span', '', 'lineage-body');
    const date = new Date(v.created);
    const time = node(
      'time',
      date.toLocaleString(uiLanguage, {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
      }),
    );
    time.dateTime = v.created;
    time.title = '创建时间';
    const [label, style] = lineageStatus(v, reverted);
    body.append(node('code', v.id), time, node('span', label, 'status ' + style));
    button.append(body);
    item.prepend(button);
    if (!parent || item.contains(parent)) {
      roots.append(item);
    } else {
      let children = parent.querySelector(':scope > ul');
      if (!children) {
        children = node('ul');
        parent.append(children);
      }
      children.append(item);
    }
  }
  group.append(heading, roots);
  return group;
}

function renderVersions(target) {
  const agent = $('version-agent').value,
    groups = new Map(),
    list = $('versions');
  const visible = auditVersions.filter((v) => !agent || v.agent_id === agent);
  for (const v of visible) {
    if (!groups.has(v.agent_id)) groups.set(v.agent_id, []);
    groups.get(v.agent_id).push(v);
  }
  list.replaceChildren(...Array.from(groups.values(), lineageGroup));
  const selected = visible.find((v) => v.id === auditSelected);
  if (target && !selected) {
    auditSelected = null;
    $('version-detail').textContent = '版本库中找不到该版本：' + target;
  } else if (visible.length) {
    showVersion((selected || visible.find((v) => v.adopted) || visible[0]).id);
  } else {
    auditSelected = null;
    list.append(node('li', '该 Agent 暂无版本', 'empty'));
    $('version-detail').replaceChildren(node('p', '当前范围没有可审计的版本'));
  }
}

function selectVersion(id) {
  history.replaceState(null, '', '#version-panel?version=' + encodeURIComponent(id));
  showVersion(id);
}

function auditSection(container, label, expanded = true) {
  const section = node('details', undefined, 'audit-section');
  const title = node('summary');
  title.append(node('h3', label));
  section.open = expanded;
  const body = node('div', undefined, 'audit-section-body');
  section.append(title, body);
  container.append(section);
  return body;
}

function versionImprovements(box, v) {
  const summary = v.summary;
  if (!summary?.goal && !summary?.improvements?.length) return;
  const body = auditSection(box, '版本改进摘要');
  if (summary.goal) body.append(improvementGoal(summary.goal));
  if (!summary.improvements?.length) return;
  const table = node('table', '', 'version-changes');
  const head = table.createTHead().insertRow();
  for (const label of ['改进项', '改进前', '改进后']) head.append(node('th', label));
  const rows = table.createTBody();
  for (const item of summary.improvements) {
    const row = rows.insertRow(),
      title = node('th', item.title);
    title.scope = 'row';
    row.append(title);
    for (const [label, value] of [
      ['改进前', item.before],
      ['改进后', item.after],
    ]) {
      const cell = row.insertCell();
      cell.dataset.label = label;
      cell.textContent = value;
    }
  }
  body.append(table);
}

function adoptionHistory(box, v) {
  if (!v.adoptions?.length) return;
  const body = auditSection(box, '版本采用历史');
  const historySection = body.parentElement;
  for (const entry of v.adoptions) {
    const item = node('div', '', 'adoption-entry');
    item.append(
      node(
        'strong',
        (entry.reverts ? '回滚' : '晋升') + ' · ' + new Date(entry.created).toLocaleString(uiLanguage),
      ),
      node('small', entry.previous + ' → ' + entry.version),
    );
    if (entry.scorecard) {
      const summary = node('p');
      item.append(summary);
      async function loadScorecard() {
        if (!historySection.open) return;
        historySection.removeEventListener('toggle', loadScorecard);
        summary.textContent = '晋升成绩单：正在读取…';
        try {
          const data = await api('versions/scorecard?promotion_id=' + entry.seq);
          summary.textContent =
            '晋升成绩单：' + (data.q ? benchmarkSummary(data) : data.reason || '暂无评分');
          if (data.schema === 'precision-benchmark' && data.pairs) item.append(scoreDetails(data));
        } catch (error) {
          summary.textContent = '晋升成绩单读取失败：' + error.message;
          historySection.addEventListener('toggle', loadScorecard);
        }
      }
      historySection.addEventListener('toggle', loadScorecard);
    }
    body.append(item);
  }
}

function sourceDiff(diff) {
  if (!diff) return node('p', '没有可显示的逐行差异。');
  const view = node('div', '', 'source-diff'),
    head = node('div', '', 'diff-head'),
    body = node('div', '', 'diff-body');
  let oldLine,
    newLine,
    added = 0,
    removed = 0;
  for (const line of diff.split('\n')) {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (hunk) {
      if (oldLine !== undefined)
        body.append(node('div', '省略 ' + (Number(hunk[1]) - oldLine) + ' 行未改动内容', 'diff-gap'));
      oldLine = Number(hunk[1]);
      newLine = Number(hunk[2]);
      continue;
    }
    if (oldLine === undefined) continue;
    const sign = line[0],
      add = sign === '+',
      remove = sign === '-';
    if (add) added++;
    if (remove) removed++;
    const row = node('div', '', 'diff-line ' + (add ? 'diff-add' : remove ? 'diff-remove' : 'diff-context'));
    row.append(
      node('span', add ? '' : oldLine++),
      node('span', remove ? '' : newLine++),
      node('b', sign),
      node('code', line.slice(1)),
    );
    body.append(row);
  }
  const tools = node('div', '', 'diff-tools');
  tools.append(node('span', '+' + added, 'evo-positive'), node('span', '−' + removed, 'evo-negative'));
  if (body.querySelector('.diff-context')) {
    const label = node('label'),
      toggle = node('input');
    toggle.type = 'checkbox';
    toggle.onchange = () => {
      body.classList.toggle('changes-only', toggle.checked);
      body.scrollTop = 0;
    };
    label.append(toggle, '仅看改动');
    tools.append(label);
  }
  head.append(node('span', '旧行'), node('span', '新行'), tools);
  view.append(head, body);
  return view;
}

function showVersion(id) {
  auditSelected = id;
  document.querySelectorAll('#versions button[data-version]').forEach((b) => {
    const active = b.dataset.version === id;
    b.setAttribute('aria-pressed', String(active));
    if (active) b.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  });
  const v = auditVersions.find((x) => x.id === id),
    box = $('version-detail');
  const heading = node('h3', v.id);
  heading.append(node('span', adoptionLabel(v), v.adopted ? 'status good' : 'status'));
  const meta = node('dl', '', 'version-meta');
  meta.append(
    node('dt', '父版本'),
    node('dd', v.parent || '无'),
    node('dt', '创建时间'),
    node('dd', new Date(v.created).toLocaleString(uiLanguage)),
  );
  const actions = node('div', '', 'version-actions');
  const info = node('div', '', 'version-info');
  info.append(meta, actions);
  box.replaceChildren(heading, info);
  if (auditVersions.some((parent) => parent.id === v.parent && parent.agent_id === v.agent_id)) {
    const parent = node('button', '查看父版本');
    parent.onclick = () => selectVersion(v.parent);
    actions.append(parent);
  }
  if (v.rollback) {
    const { target, blocker, promotion_id } = v.rollback;
    const rollback = node('button', '版本回滚');
    const message = node('div', blocker || '', 'version-message');
    message.setAttribute('role', 'status');
    rollback.disabled = !!blocker;
    rollback.onclick = async () => {
      $('version-rollback-agent').textContent = v.agent_name;
      $('version-rollback-current').textContent = v.id;
      $('version-rollback-target').textContent = target;
      if (!(await confirmAction($('version-rollback-dialog'), 'rollback'))) return;
      rollback.disabled = true;
      try {
        await api('versions/rollback', { agent_id: v.agent_id, version: v.id, promotion_id });
        history.replaceState(null, '', '#version-panel?version=' + target);
        await loadVersions();
      } catch (error) {
        message.textContent = error.message;
        rollback.disabled = false;
      }
    };
    actions.append(rollback);
    box.append(message);
  }
  if (v.summary_error) box.append(node('p', '改进摘要读取失败：' + v.summary_error));
  versionImprovements(box, v);
  if (v.source_error) box.append(node('p', '源码差异不可用：' + v.source_error));
  if (Object.hasOwn(v, 'file_diffs')) {
    const sources = auditSection(box, v.source_snapshot ? '版本源文件快照' : '版本源文件差异');
    if (v.source_snapshot)
      sources.append(
        node(
          'p',
          v.parent
            ? '首次将已有源码纳入版本快照；全文收录不代表模型修改。'
            : '初始版本没有父版本，以下为初始化时收录的源文件。',
        ),
      );
    for (const f of v.file_diffs) {
      const d = node('details'),
        status = { added: '新增文件', modified: '修改文件', removed: '删除文件' };
      if (f.status === 'snapshot') d.append(node('summary', f.path), node('pre', f.content));
      else {
        d.className = 'source-change';
        d.append(node('summary', f.path + ' · ' + (status[f.status] || f.status)));
        d.addEventListener('toggle', () => d.append(sourceDiff(f.diff)), { once: true });
      }
      sources.append(d);
    }
    if (!v.file_diffs.length) sources.append(node('p', v.source_snapshot ? '源码快照为空' : '无文件变更'));
  }
  adoptionHistory(box, v);
  if (v.evaluations.length) linkedEvolutionRuns(box, v.evaluations);
}

function linkedEvolutionRuns(box, runs) {
  const body = auditSection(box, '关联演进记录');
  const table = recordTable(['演进记录', '版本角色', '演进结果', '操作'], 'version-runs');
  for (const run of runs) {
    const link = node('a', '查看演进记录 →');
    link.href = '#evaluation-panel?run=' + encodeURIComponent(run.id);
    const role = run.role === 'baseline' ? '基线版本' : '候选版本';
    recordRow(table, run.id, [role, evolutionLabels[run.state] || run.state, link]);
  }
  body.append(table);
}

export function enter() {
  return loadVersions().catch((e) => ($('version-detail').textContent = e.message));
}

export function init() {
  $('version-agent').onchange = () => {
    history.replaceState(null, '', '#version-panel');
    renderVersions();
  };
  $('versions-refresh').onclick = () =>
    loadVersions().catch((e) => ($('version-detail').textContent = e.message));
}
