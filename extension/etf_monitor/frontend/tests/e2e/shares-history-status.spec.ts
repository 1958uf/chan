import { test, expect, type Page } from '@playwright/test';
import { health, sharesHistoryStatus } from '../fixtures';

// 仅固定 REST 契约模拟；所有 /api 请求均由路由截获，不执行真实后端或真实采集测试。
const group = '沪深300 / 核心';
const token = 'shares-history-browser-token';
const summary = { group, asset_class: '宽基', total_shares: 120000000, delta_shares: null, total_count: 3, available_count: 1, comparable_count: 0, missing_count: 2, candidate_count: 0, trade_date: '2026-10-30', quality: 'partial' };
const members = sharesHistoryStatus.items.map(item => ({ code: item.code, name: item.name, group, asset_class: '宽基', shares: 120000000, trade_date: summary.trade_date, quality: 'partial', classification_status: 'confirmed' }));
interface RecordedRequest { path: string; method: string; query: Record<string, string>; body: Record<string, unknown> | null; token?: string; origin?: string }
interface MockOptions { mode?: 'demo' | 'live'; failStatus?: boolean; emptyStatus?: boolean; rejectTaskOnce?: boolean; largeTables?: boolean }

/** 功能：安装历史覆盖有状态模拟；输入：页面与失败/模式选项；输出：请求与任务记录，POST不擅自改变missing。 */
async function historyContract(page: Page, options: MockOptions = {}) {
  const requests: RecordedRequest[] = []; const unexpected: string[] = []; const tasks: Record<string, unknown>[] = [];
  const state = { failStatus: options.failStatus || false, emptyStatus: options.emptyStatus || false, rejectTaskOnce: options.rejectTaskOnce || false };
  const mode = options.mode || 'demo';
  const historyItems = options.largeTables ? Array.from({ length: 121 }, (_, index) => ({ date: new Date(Date.UTC(2024, 0, index + 1)).toISOString().slice(0, 10), code: '510300', group, shares: 120000000, quality: 'partial' })) : [{ date: '2025-12-30', code: '510300', group, shares: 120000000, quality: 'partial' }];
  const statusItems = options.largeTables ? Array.from({ length: 121 }, (_, index) => ({ ...sharesHistoryStatus.items[0], code: String(510000 + index), name: `分页产品${index}`, gaps: Array.from({ length: 1000 }, () => ({ start: '2024-01-01', end: '2024-01-02' })) })) : sharesHistoryStatus.items;
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const request = route.request(); const url = new URL(request.url()); const path = url.pathname; const method = request.method();
    const headers = await request.allHeaders(); const query = Object.fromEntries(url.searchParams); const body = request.postData() ? request.postDataJSON() as Record<string, unknown> : null;
    requests.push({ path, method, query, body, token: headers['x-etf-token'], origin: headers.origin });
    if (method !== 'GET' && (headers['x-etf-token'] !== token || headers.origin !== url.origin)) { await route.fulfill({ status: 403, json: { detail: '真实客户端令牌或浏览器Origin校验失败' } }); return; }
    let payload: unknown;
    if (path === '/api/session' && method === 'GET') payload = { token };
    else if (path === '/api/health' && method === 'GET') payload = { ...health, mode };
    else if (path === '/api/shares/overview' && method === 'GET') payload = { mode, as_of: summary.trade_date, groups: [summary], items: members, coverage: {}, notice: '测试演示披露日期上限，不构造2026份额历史' };
    else if (path.startsWith('/api/shares/groups/') && method === 'GET') payload = { mode, group: summary, items: members, notice: '固定分组份额契约' };
    else if (path === '/api/catalogue' && method === 'GET') payload = { mode, items: [], total: 0, coverage: {} };
    else if (path === '/api/shares/history' && method === 'GET') payload = { mode, frequency: query.frequency || 'day', items: historyItems, notice: '曲线只有最近记录，不证明目标历史完整' };
    else if (path === '/api/shares/history/status' && method === 'GET') {
      if (state.failStatus) { await route.fulfill({ status: 503, json: { detail: '历史覆盖状态服务暂不可用' } }); return; }
      payload = { mode, items: state.emptyStatus ? [] : statusItems.filter(item => !query.codes || query.codes.split(',').includes(item.code)) };
    } else if (path === '/api/tasks' && method === 'POST' && body) {
      if (state.rejectTaskOnce) { state.rejectTaskOnce = false; await route.fulfill({ status: 403, json: { detail: '历史补采任务拒绝（403）' } }); return; }
      const task = { id: `history-browser-${tasks.length + 1}`, ...body, status: 'submitted', progress: 100, message: '仅受理，missing仍待后端补采', created_at: '2025-12-31T16:00:00+08:00', finished_at: '2025-12-31T16:00:00+08:00' };
      tasks.push(task); payload = task;
    } else if (path === '/api/tasks' && method === 'GET') payload = { items: tasks };
    else { unexpected.push(`${method} ${path}`); await route.fulfill({ status: 404, json: { detail: `未约定请求：${method} ${path}` } }); return; }
    await route.fulfill({ json: payload });
  });
  return { requests, tasks, unexpected, state };
}
/** 功能：定位独立覆盖面板；输入：页面；输出：限定范围的浏览器定位器。 */
function coverage(page: Page) { return page.getByRole('region', { name: '历史补采与覆盖' }); }
/** 功能：获取实际历史查询；输入：模拟请求记录；输出：历史GET列表。 */
function historyQueries(requests: RecordedRequest[]) { return requests.filter(item => item.path === '/api/shares/history' && item.method === 'GET').map(item => item.query); }

test('历史分页模拟：两个记录表实际最多50行，翻页不重新查询，不展开gaps导致巨高页面', async ({ page }) => {
  const mock = await historyContract(page, { largeTables: true }); await page.goto('/#/history');
  const detail = page.getByRole('region', { name: '份额历史明细' }); const panel = coverage(page);
  await expect(detail.locator('tbody tr')).toHaveCount(50); await expect(panel.locator('tbody tr')).toHaveCount(50);
  const detailPager = detail.getByRole('navigation', { name: '历史明细分页' }); const coveragePager = panel.getByRole('navigation', { name: '历史覆盖分页' });
  await expect(detailPager).toContainText('返回 121 条'); await expect(coveragePager).toContainText('返回 121 个产品');
  await detailPager.getByRole('button', { name: '下一页' }).click(); await expect(detail.locator('tbody tr')).toHaveCount(50);
  await detailPager.getByRole('button', { name: '下一页' }).click(); await expect(detail.locator('tbody tr')).toHaveCount(21);
  await coveragePager.getByRole('button', { name: '下一页' }).click(); await expect(panel.locator('tbody tr')).toHaveCount(50);
  await coveragePager.getByRole('button', { name: '下一页' }).click(); await expect(panel.locator('tbody tr')).toHaveCount(21);
  expect(historyQueries(mock.requests)).toHaveLength(1); expect(mock.requests.filter(item => item.path === '/api/shares/history/status')).toHaveLength(1);
  expect(await page.evaluate(() => document.documentElement.scrollHeight)).toBeLessThan(15000); expect(mock.unexpected).toEqual([]);
});

test('历史覆盖模拟：默认2024起，demo查询与输入上限不超过2025，目标、实际及未知上市日分开展示', async ({ page }) => {
  const mock = await historyContract(page); await page.goto('/#/history'); const panel = coverage(page);
  await expect(panel.getByRole('row', { name: /历史缺口ETF/ })).toBeVisible();
  expect(historyQueries(mock.requests)).toEqual([{ start: '2024-01-01', end: '2025-12-31', frequency: 'day' }]);
  await expect(page.getByLabel('开始日期', { exact: true })).toHaveValue('2024-01-01');
  await expect(page.getByLabel('开始日期', { exact: true })).toHaveAttribute('max', '2025-12-31'); await expect(page.getByLabel('结束日期', { exact: true })).toHaveAttribute('max', '2025-12-31');
  const row = panel.getByRole('row', { name: /历史缺口ETF/ });
  await expect(row.getByRole('cell').nth(1)).toHaveText('2012-05-28'); await expect(row.getByRole('cell').nth(2)).toHaveText('2024-01-01');
  await expect(row.getByRole('cell').nth(3)).toHaveText('2024-02-012025-12-30'); await expect(row.getByRole('cell').nth(4)).toHaveText('420 / 65'); await expect(row).toContainText('存在缺口');
  await expect(panel.getByRole('row', { name: /晚上市ETF/ }).getByRole('cell').nth(2)).toHaveText('2025-03-03');
  const unknown = panel.getByRole('row', { name: /上市待核ETF/ }); await expect(unknown.getByRole('cell').nth(1)).toHaveText('未知（待核）'); await expect(unknown.getByRole('cell').nth(2)).toContainText('未知（待核）');
  await expect(unknown).toContainText('上市交易日待核，不认定目标已确认'); await expect(unknown.getByRole('cell').nth(4)).toHaveText('240 / —'); await expect(unknown.getByText('待核', { exact: true })).not.toHaveClass(/good/);
  await expect(panel.getByText('已完成', { exact: true })).toHaveCount(0);
  await page.getByLabel('结束日期', { exact: true }).fill('2026-01-01'); await page.getByRole('button', { name: '查询历史', exact: true }).click();
  expect(await page.getByLabel('结束日期', { exact: true }).evaluate((input: HTMLInputElement) => input.validity.rangeOverflow)).toBe(true);
  expect(historyQueries(mock.requests)).toHaveLength(1); expect(mock.requests.some(item => item.path === '/api/session')).toBe(false); expect(mock.unexpected).toEqual([]);
});

test('历史覆盖模拟：状态失败不认定零缺口，重试恢复；空状态仍待核而非完成', async ({ page }) => {
  const mock = await historyContract(page, { failStatus: true }); await page.goto('/#/history'); const panel = coverage(page);
  await expect(panel.getByText('读取失败', { exact: true })).toBeVisible(); await expect(panel).toContainText('不认定缺口为零'); await expect(panel.getByRole('table')).toHaveCount(0);
  await expect(page.getByRole('img', { name: '历史日份额（亿份）', exact: true })).toBeVisible();
  mock.state.failStatus = false; await panel.getByRole('button', { name: '重试', exact: true }).click();
  await expect(panel.getByRole('row', { name: /历史缺口ETF/ })).toContainText('存在缺口'); await expect(panel.getByText('读取失败', { exact: true })).toHaveCount(0);
  expect(mock.requests.filter(item => item.path === '/api/shares/history/status')).toHaveLength(2);
  mock.state.emptyStatus = true; await panel.getByRole('button', { name: '刷新历史覆盖', exact: true }).click();
  await expect(panel).toContainText('状态接口尚无产品记录'); await expect(panel).toContainText('不视为补采完成'); await expect(panel.getByRole('table')).toHaveCount(0); expect(mock.unexpected).toEqual([]);
});

test('历史覆盖模拟：已提交代码分组用于GET与重复POST，保持missing，不传end且沿用真实token和浏览器Origin', async ({ page }) => {
  const mock = await historyContract(page); await page.goto('/#/history'); const panel = coverage(page);
  await expect(panel.getByRole('row', { name: /历史缺口ETF/ })).toBeVisible();
  await page.getByRole('combobox', { name: '指数分组', exact: true }).selectOption(group); await page.getByLabel('ETF 代码', { exact: true }).fill('510300');
  await page.getByRole('button', { name: '查询历史', exact: true }).click(); await expect(panel.getByRole('row', { name: /上市待核ETF/ })).toHaveCount(0);
  expect(mock.requests.filter(item => item.path === '/api/shares/history/status').at(-1)?.query).toEqual({ codes: '510300', group });
  // 草稿未提交不更改补采范围；真正提交范围仍为510300及已确认分组。
  await page.getByLabel('ETF 代码', { exact: true }).fill('159919');
  for (let attempt = 1; attempt <= 2; attempt++) {
    await panel.getByRole('button', { name: '历史补采', exact: true }).click(); await expect(panel.getByText(`history-browser-${attempt}`, { exact: true })).toBeVisible();
    const request = mock.requests.filter(item => item.path === '/api/tasks' && item.method === 'POST').at(-1)!;
    expect(request.body).toEqual({ kind: 'shares_history', start: '2024-01-01', codes: ['510300'], group }); expect(request.token).toBe(token); expect(request.origin).toBe(new URL(page.url()).origin);
    await panel.getByRole('button', { name: '刷新历史覆盖', exact: true }).click(); await expect(panel.getByRole('row', { name: /历史缺口ETF/ })).toContainText('420 / 65'); await expect(panel.getByRole('row', { name: /历史缺口ETF/ })).toContainText('存在缺口');
  }
  await expect(panel.getByText('已提交（未完成）', { exact: true })).toHaveCount(2); await expect(panel.getByText('已完成', { exact: true })).toHaveCount(0); await expect(panel.getByRole('progressbar')).toHaveCount(0); await expect(panel.getByText('100%', { exact: true })).toHaveCount(0);
  expect(mock.requests.filter(item => item.path === '/api/session')).toHaveLength(1);
  expect(mock.requests.filter(item => item.method === 'GET').every(item => !item.token)).toBe(true); expect(mock.unexpected).toEqual([]);
});

test('历史覆盖模拟：编码分组GET与单产品继续补采，live历史默认2024且不擅造end', async ({ page }) => {
  const mock = await historyContract(page, { mode: 'live' }); await page.goto(`/#/groups/${encodeURIComponent(group)}`); const panel = coverage(page);
  await expect(panel.getByRole('row', { name: /晚上市ETF/ })).toBeVisible();
  expect(mock.requests.find(item => item.path === '/api/shares/history/status')?.query).toEqual({ group });
  expect(historyQueries(mock.requests).every(query => query.start === '2024-01-01')).toBe(true);
  await panel.getByRole('row', { name: /晚上市ETF/ }).getByRole('button', { name: '继续补采缺口', exact: true }).click();
  await expect(panel.getByText('history-browser-1', { exact: true })).toBeVisible(); expect(mock.tasks[0]).toMatchObject({ kind: 'shares_history', start: '2024-01-01', codes: ['510310'], group, status: 'submitted' }); expect(mock.tasks[0]).not.toHaveProperty('end');
  await page.getByRole('navigation', { name: '主导航' }).getByRole('link', { name: /份额历史/ }).click(); await expect(page.getByRole('heading', { name: '历史份额', exact: true })).toBeVisible();
  await expect.poll(() => historyQueries(mock.requests).at(-1)).toEqual({ start: '2024-01-01', frequency: 'day' }); expect(mock.unexpected).toEqual([]);
});

test('历史覆盖模拟：真实ApiClient接受逗号codes/group/asset_class，任务页多代码提交无假进度', async ({ page }) => {
  const mock = await historyContract(page); await page.goto('/#/history'); await expect(coverage(page).getByRole('row', { name: /历史缺口ETF/ })).toBeVisible();
  // 浏览器中使用应用导出的真实客户端，只模拟REST响应，不替换fetch或鉴权实现。
  await page.evaluate(async selectedGroup => {
    const modulePath = '/src/api/client.ts'; const { ApiClient } = await import(/* @vite-ignore */ modulePath);
    await new ApiClient().sharesHistoryStatus({ codes: '510300,159919', group: selectedGroup, asset_class: '宽基' });
  }, group);
  const statusRequest = mock.requests.filter(item => item.path === '/api/shares/history/status').at(-1)!;
  expect(statusRequest.query).toEqual({ codes: '510300,159919', group, asset_class: '宽基' }); expect(statusRequest.token).toBeUndefined();
  await page.getByRole('navigation', { name: '主导航' }).getByRole('link', { name: /采集任务/ }).click(); await page.getByRole('combobox', { name: '任务类型', exact: true }).selectOption('shares_history');
  await expect(page.getByLabel('开始日期', { exact: true })).toHaveValue('2024-01-01'); await expect(page.getByLabel('结束日期', { exact: true })).toHaveAttribute('max', '2025-12-31');
  await page.getByLabel('ETF 代码', { exact: true }).fill('510300,159919,510300'); await page.getByLabel('指数分组', { exact: true }).fill(` ${group} `); await page.getByRole('combobox', { name: '资产类别', exact: true }).selectOption('宽基');
  await page.getByRole('button', { name: '创建任务', exact: true }).click(); const row = page.getByRole('row', { name: /history-browser-1/ });
  await expect(row).toContainText('已提交（未完成）'); await expect(row).toContainText('尚无可核验进度'); await expect(row).toContainText('未完成（仅提交受理）');
  await expect(row.getByRole('progressbar')).toHaveCount(0); await expect(row.getByText('100%', { exact: true })).toHaveCount(0); await expect(row.getByText('已完成', { exact: true })).toHaveCount(0);
  const request = mock.requests.filter(item => item.path === '/api/tasks' && item.method === 'POST').at(-1)!;
  expect(request.body).toEqual({ kind: 'shares_history', start: '2024-01-01', codes: ['510300', '159919'], group, asset_class: '宽基' }); expect(request.token).toBe(token); expect(request.origin).toBe(new URL(page.url()).origin); expect(mock.unexpected).toEqual([]);
});

test('历史覆盖模拟：提交403不重放、不伪造任务，下次显式操作重新取session后恢复', async ({ page }) => {
  const mock = await historyContract(page, { rejectTaskOnce: true }); await page.goto('/#/history'); const panel = coverage(page); await expect(panel.getByRole('row', { name: /历史缺口ETF/ })).toBeVisible();
  await panel.getByRole('button', { name: '历史补采', exact: true }).click(); await expect(page.getByText('历史补采任务拒绝（403）', { exact: true })).toBeVisible();
  expect(mock.tasks).toHaveLength(0); expect(mock.requests.filter(item => item.method === 'POST')).toHaveLength(1); await expect(panel.getByRole('heading', { name: '历史补采任务', exact: true })).toHaveCount(0);
  await panel.getByRole('button', { name: '历史补采', exact: true }).click(); await expect(panel.getByText('history-browser-1', { exact: true })).toBeVisible();
  expect(mock.requests.filter(item => item.path === '/api/session')).toHaveLength(2); expect(mock.requests.filter(item => item.method === 'POST')).toHaveLength(2); await expect(panel.getByRole('row', { name: /历史缺口ETF/ })).toContainText('存在缺口'); expect(mock.unexpected).toEqual([]);
});
