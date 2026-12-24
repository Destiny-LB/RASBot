// Run with node --test tests/web_navigation.test.cjs and playwright-core.
// Set BROWSER_PATH to a local Chromium executable if needed.
const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright-core');

let browser;
before(async () => {
  browser = await chromium.launch({ executablePath: process.env.BROWSER_PATH });
});
after(() => browser?.close());

const task = {
  id: 'sample', title: 'Sample', agent_id: 'test', state: 'running',
  result: {}, events: [], workflow: { state: 'running' },
};

async function dashboard(t, intercept) {
  const page = await browser.newPage();
  page.setDefaultTimeout(4000);
  const errors = [];
  page.on('pageerror', (error) => errors.push(error.message));
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url()).pathname;
    if (url === '/' || url.startsWith('/web/')) {
      const file = url === '/' ? 'index.html' : url.slice('/web/'.length);
      return route.fulfill({ path: path.join(__dirname, '../rasbot/web', file) });
    }
    const reply = await intercept(url, route.request());
    if (reply) return route.fulfill(reply);
    const data = {
      '/api/engine': { connected: false },
      '/api/state': { agents: [], tasks: [task] },
      '/api/tasks/sample': task,
      '/api/settings/probe': { engines: [], models: [] },
      '/api/settings/hardware': { nodes: {}, connected: {}, run: { state: 'idle' } },
    };
    if (!Object.hasOwn(data, url)) return route.abort();
    return route.fulfill({ json: data[url] });
  });
  await page.goto('http://localhost/');
  return page;
}

async function roundTrip(page) {
  await page.click('nav button[data-route="#settings"]');
  await page.waitForSelector('#settings-page');
  await page.click('nav button[data-route="#dashboard"]');
  await page.waitForSelector('#dashboard');
}

test('sidebar buttons support keyboard navigation, history and reload without link previews', async (t) => {
  const page = await dashboard(t, () => {});
  assert.equal(await page.locator('aside nav a[href]').count(), 0);
  const settings = page.locator('nav button[data-route="#settings"]');
  const home = page.locator('nav button[data-route="#dashboard"]');
  await settings.press('Enter');
  await page.waitForSelector('#settings-page');
  await home.press('Space');
  await page.waitForSelector('#dashboard');
  await page.goBack();
  await page.waitForSelector('#settings-page');
  assert.equal(await settings.getAttribute('aria-current'), 'page');
  await page.goForward();
  await page.waitForSelector('#dashboard');
  await page.reload();
  await page.waitForSelector('nav button[data-route="#dashboard"][aria-current="page"]');
  assert.equal(new URL(page.url()).hash, '#dashboard');
});

test('a failed first state request leaves navigation and refresh usable', async (t) => {
  let attempts = 0;
  const page = await dashboard(t, (url) => {
    if (url === '/api/state' && ++attempts === 1) return { status: 503, json: { error: 'offline' } };
  });
  await page.locator('#message').filter({ hasText: 'offline' }).waitFor();
  await page.click('#refresh');
  await page.waitForSelector('#summary .detail-title');
  assert.equal(attempts, 2);
  await roundTrip(page);
});

for (const endpoint of ['/api/state', '/api/tasks/sample']) {
  test('re-entry loads fresh data while the first request is pending for ' + endpoint, { timeout: 10000 }, async (t) => {
    let attempts = 0;
    const first = Promise.withResolvers();
    const started = Promise.withResolvers();
    const page = await dashboard(t, (url) => {
      if (url === endpoint && ++attempts === 1) {
        started.resolve();
        return first.promise;
      }
    });
    try {
      await started.promise;
      await roundTrip(page);
      await page.waitForSelector('#summary .detail-title');
      assert.equal(attempts, 2);
    } finally {
      first.resolve();
    }
  });
}

test('leaving the dashboard does not cancel a stop command', async (t) => {
  const stop = Promise.withResolvers();
  const page = await dashboard(t, (url) => {
    if (url === '/api/tasks/stop') return stop.promise;
  });
  await page.click('#summary .stop-task');
  const response = page.waitForResponse('**/api/tasks/stop');
  try {
    await roundTrip(page);
  } finally {
    stop.resolve({ json: {} });
  }
  assert.equal((await response).status(), 200);
});

test('evolution shows the entire multiline goal once and wraps long identifiers', async (t) => {
  const goal = '改进用例设计，减少无效执行。'.repeat(6) + '\n' + 'LongOperatorName'.repeat(12);
  const run = {
    id: 'sample-run', state: 'cancelled', evolution_goal: goal, policy: {}, model: {},
    archive_error: '评测成绩单归档失败：目录只读',
    slugs: [], trials: [], timeline: [],
  };
  const page = await dashboard(t, (url) => {
    if (url === '/api/evolution') return { json: { runs: [run], page: 1, pages: 1, total: 1 } };
    if (url === '/api/evolution/recommendation') return { json: { source_choices: [], pool: [] } };
  });
  await page.click('nav button[data-route="#evaluation-panel"]');
  const text = page.locator('#evo-runs .evo-record-header .version-goal span');
  assert.equal(await text.innerText(), goal);
  assert.equal(await page.locator('#evo-runs .evo-warning').innerText(), run.archive_error);
  assert.equal(await text.evaluate((el) => el.scrollWidth <= el.clientWidth), true);
  assert.doesNotMatch(await page.locator('#evo-runs .evo-run-details').textContent(), /改进目标/);
});

test('version tree and audit use only current adoption for the badge', async (t) => {
  const base = {
    agent_id: 'precision', agent_name: 'Precision', created: '2026-12-18T00:00:00Z',
    adopted: false, adoptions: [], evaluations: [],
  };
  const versions = [
    { ...base, id: 'root' },
    { ...base, id: 'old', parent: 'root', adoptions: [{ seq: 1, previous: 'root', version: 'old', created: base.created }] },
    { ...base, id: 'current', parent: 'old', adopted: true },
  ];
  const page = await dashboard(t, (url) => {
    if (url === '/api/versions') return { json: { versions } };
  });
  await page.click('nav button[data-route="#version-panel"]');
  await page.waitForSelector('#versions .lineage-version');
  assert.deepEqual(await page.locator('#versions .status').allTextContents(), ['未采用', '未采用', '当前采用']);
  await page.click('#versions [data-version="old"]');
  assert.equal(await page.locator('#version-detail > h3 .status').textContent(), '未采用');
  assert.match(await page.locator('#version-detail .adoption-entry').textContent(), /采用/);
});

test('evolution displays and submits a historical baseline across refresh and adoption', async (t) => {
  const original = 'a'.repeat(20), succeeded = 'b'.repeat(20);
  let adopted = succeeded;
  let audits = 0;
  const starts = [];
  const page = await dashboard(t, (url, request) => {
    if (url === '/api/state') return { json: {
      agents: [{ id: 'precision', name: 'Precision', available: true, evolution: true }], tasks: [],
    } };
    if (url === '/api/versions') {
      audits++;
      return { json: { versions: [] } };
    }
    if (url === '/api/evolution') return { json: {
      baseline_versions: { precision: adopted }, baseline_choices: { precision: adopted ? [original, succeeded] : [] }, active_agents: [], runs: [], page: 1, pages: 1, total: 0,
    } };
    if (url === '/api/evolution/recommendation') return { json: {
      source_choices: [{ id: 'task1', slug: 'A', state: 'succeeded', version: original }],
      pool: ['B', 'C'], slugs: ['B'], task_titles: {},
    } };
    if (url === '/api/evolution/start') {
      starts.push(request.postDataJSON());
      adopted = succeeded;
      return { status: 400, json: { error: '任务选择已失效，请刷新后重试' } };
    }
  });
  const enter = () => page.click('nav button[data-route="#evaluation-panel"]');
  const waitForBaseline = (id) => page.waitForFunction(
    (value) => document.querySelector('#evo-baseline').value === value, id,
  );
  await enter();
  await waitForBaseline(succeeded);
  assert.equal(await page.locator('#evo-baseline option').first().textContent(), succeeded + '（当前采用）');
  assert.equal(audits, 0);
  await page.selectOption('#evo-baseline', original);
  await page.evaluate(async () => (await import('/web/pages/evolution.js')).poll());
  assert.equal(await page.inputValue('#evo-baseline'), original);
  await page.fill('#evo-goal', 'Improve coverage');
  await page.check('#evo-slugs input[value="C"]');
  await page.uncheck('#evo-slugs input[value="B"]');
  await page.click('nav button[data-route="#version-panel"]');
  await page.waitForSelector('#version-panel');
  adopted = original;
  await enter();
  await waitForBaseline(original);
  await page.click('#evo-start');
  await page.getByText('任务选择已失效，请刷新后重试', { exact: true }).waitFor();
  assert.equal(await page.inputValue('#evo-baseline'), original);
  assert.deepEqual(starts, [{
    agent_id: 'precision', baseline_version: original, evolution_goal: 'Improve coverage',
    source_ids: ['task1'], slugs: ['C'],
  }]);
  assert.equal(await page.inputValue('#evo-goal'), 'Improve coverage');
  assert.equal(audits, 1);
  adopted = null;
  await page.evaluate(async () => (await import('/web/pages/evolution.js')).poll());
  assert.equal(await page.inputValue('#evo-baseline'), '');
  assert.ok(await page.isDisabled('#evo-start'));
  adopted = original;
  await page.evaluate(async () => (await import('/web/pages/evolution.js')).poll());
  await waitForBaseline(original);
  assert.ok(await page.isEnabled('#evo-start'));
  assert.equal(starts.length, 1);
});

test('benchmark details show exponential efficiency gain and only warn on red-line violations', async (t) => {
  const page = await dashboard(t, () => {});
  const result = await page.evaluate(async () => {
    const { scoreDetails, appendBenchmarkWarnings, scoreMetrics } = await import('/web/precision/benchmark.js');
    const card = {
      q: { baseline: 89.78, candidate: 85.9 }, max_q_drop: 5, quality_weight: 0.8, efficiency_weight: 0.2,
      e: 178.466166, efficiency_deadband: 3, efficiency_half_gain: 20,
      efficiency_gain: 92.686572, g: 15.433314,
      pairs: [181.76, 192.94, 162.08].map((e, i) => ({
        slug: ['Log1p', 'ScatterAdd', 'Cumsum'][i], kind: 'independent', e, baseline: {}, candidate: {},
      })),
    };
    const footer = (e, gain) => {
      const table = scoreDetails({ ...card, e, efficiency_gain: gain }).querySelector('tfoot');
      return Array.from(table.querySelectorAll('th, td'), (cell) => cell.textContent).join(' ');
    };
    const warnings = document.createElement('div');
    appendBenchmarkWarnings(warnings, { red_lines: [
      { rule: 'baseline_q_drop', reference_q: 88, drop: 5.001, limit: 5 },
      { rule: 'scatteradd_f1_missed', slug: 'ScatterAdd', cases: [] },
    ] });
    return {
      details: scoreDetails(card).textContent,
      metrics: scoreMetrics(card).textContent,
      warnings: warnings.textContent,
      missingQ: scoreMetrics({ ...card, q: {}, pairs: Array(2).fill({ mandatory: true, candidate: { score: 90 } }) }).textContent,
      missingGain: scoreMetrics({ ...card, efficiency_gain: null }).textContent,
      negative: footer(77, -50), deadband: footer(103, 0), pending: footer(null, null),
    };
  });
  assert.doesNotMatch(result.details, /相对本轮基线下降超过/);
  assert.match(result.warnings, /本轮基线.*未舍入.*未触发 F1/);
  assert.match(result.missingQ, /红线待判/);
  assert.match(result.details, /3 个算子的效率分取几何平均/);
  assert.match(result.details, /效率波动容差（±3 分）178\.47 − 100 − 3\+75\.47/);
  assert.match(result.details, /标准化效率增益 ΔE\*100 × .*−75\.47 ÷ 20.*\+92\.69/);
  assert.match(result.details, /G = 0\.8 × ΔQ \+ 0\.2 × ΔE\* = 0\.8 × \(-3\.88\) \+ 0\.2 × 92\.69 ≈ \+15\.43/);
  assert.match(result.metrics, /能力增益-3\.88效率增益\+92\.69综合增益/);
  assert.match(result.missingGain, /效率增益待判/);
  assert.match(result.negative, /−100 × .*−20\.00 ÷ 20.*-50\.00/);
  assert.match(result.deadband, /效率波动容差（±3 分） 效率分在 97 至 103 分之间 0\.00/);
  assert.match(result.deadband, /标准化效率增益 ΔE\* 未超出容差，增益为 0 0\.00/);
  assert.match(result.pending, /效率波动容差 待判 待判 标准化效率增益 ΔE\* 待判 待判/);
});

test('adopt and rollback share the version action and confirm the actual switch', async (t) => {
  const base = { agent_id: 'precision', agent_name: 'Precision', created: '2026-12-18T00:00:00Z',
    adoptions: [], evaluations: [] };
  let current = 'A';
  const posts = [];
  const page = await dashboard(t, (url, request) => {
    if (url === '/api/versions') return { json: { versions: [
      { ...base, id: 'root' },
      { ...base, id: 'A', parent: 'root', adopted: current === 'A' },
      { ...base, id: 'B', parent: 'root', adopted: current === 'B',
        ...(current === 'A' ? { adopt: { current, run_id: 'r' } } : { rollback: { target: 'A', adoption_id: 2 } }) },
    ] } };
    if (url === '/api/versions/adopt' || url === '/api/versions/rollback') {
      posts.push(request.postDataJSON());
      current = current === 'A' ? 'B' : 'A';
      return { json: { version: current } };
    }
  });
  await page.click('nav button[data-route="#version-panel"]');
  await page.click('#versions [data-version="B"]');
  await page.getByText('采用此版本', { exact: true }).click();
  assert.equal(await page.innerText('#version-rollback-current'), 'A');
  assert.match(await page.innerText('#version-rollback-warning'), /root/);
  await page.getByText('确认采用', { exact: true }).click();
  await page.getByText('版本回滚', { exact: true }).click();
  assert.equal(await page.innerText('#version-rollback-target'), 'A');
  await page.getByText('确认回滚', { exact: true }).click();
  await page.waitForSelector('#versions [data-version="A"].is-current');
  assert.deepEqual(posts, [
    { agent_id: 'precision', version: 'B', current: 'A', run_id: 'r' },
    { agent_id: 'precision', version: 'B', adoption_id: 2 },
  ]);
});

test('deleted runs use the existing actions column to read their archived scorecard', async (t) => {
  const calls = [];
  const page = await dashboard(t, (url, request) => {
    if (url === '/api/versions') return { json: { versions: [{
      agent_id: 'precision', agent_name: 'Precision', id: 'v1', adopted: false, adoptions: [],
      created: '2026-12-18T00:00:00Z', evaluations: [
        { id: 'live', role: 'baseline', state: 'succeeded' },
        { id: 'deleted', role: 'candidate', state: 'not_qualified', archived: true },
      ],
    }] } };
    if (url === '/api/versions/scorecard') {
      calls.push(new URL(request.url()).searchParams.get('run_id'));
      return { json: { schema: 'precision-benchmark', state: 'not_qualified', q: { baseline: 80, candidate: 78 },
        pairs: [], g: -1.6, e: 100, red_lines: [] } };
    }
  });
  await page.click('nav button[data-route="#version-panel"]');
  const runs = page.locator('.version-runs').first();
  await runs.waitFor();
  assert.equal(await runs.locator('a').getAttribute('href'), '#evaluation-panel?run=live');
  assert.deepEqual(calls, []);
  await runs.getByText('查看成绩单').click();
  await runs.getByText('评测明细', { exact: true }).click();
  assert.match(await runs.textContent(), /综合增益 G -1.60/);
  assert.deepEqual(calls, ['deleted']);
  await runs.getByText('收起成绩单').click();
  assert.equal(await runs.locator('.evo-score-details').count(), 0);
});
