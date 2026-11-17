import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { api, ApiClient, transformSharesHistoryStatusItem } from '../src/api/client';
import type { SharesHistoryStatusItem, Task } from '../src/api/types';
import { historyDate, historyStatusLabel, SHARES_HISTORY_START, sharesHistoryMax, SharesHistoryStatus } from '../src/components/SharesHistoryStatus';
import { TasksPage } from '../src/pages/Operations';
import { ToastProvider } from '../src/ui';
import { sharesHistoryStatus } from './fixtures';

const missing = sharesHistoryStatus.items[0];
const submitted: Task = { id: 'history-task-1', kind: 'shares_history', status: 'submitted', progress: 100, created_at: '2025-12-31T16:00:00+08:00', finished_at: '2025-12-31T16:00:00+08:00', message: '仅受理；后台尚未补采' };

/** 功能：提供真实通知上下文；输入：待测组件；输出：渲染结果。 */
function view(node: React.ReactNode) { return render(<ToastProvider>{node}</ToastProvider>); }
/** 功能：构造内存 JSON 响应；输入：数据和 HTTP 状态；输出：Fetch 响应，不访问真实后端。 */
function json(data: unknown, status = 200): Response { return new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } }); }
/** 功能：固定覆盖与任务列表；输入：无；输出：可调整的接口监视器，不模拟完成。 */
function mockStatus() {
  return { status: vi.spyOn(api, 'sharesHistoryStatus').mockResolvedValue(sharesHistoryStatus), tasks: vi.spyOn(api, 'tasks').mockResolvedValue({ items: [] }), create: vi.spyOn(api, 'createTask').mockResolvedValue(submitted) };
}

describe('历史日期与保守状态标签', () => {
  it('历史授权起点固定2024，真实截止按中国今日，演示不晚于2025及披露日', () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date('2026-10-29T20:00:00Z'));
      expect(SHARES_HISTORY_START).toBe('2024-01-01');
      expect(sharesHistoryMax('live')).toBe('2026-10-30'); expect(sharesHistoryMax('unknown')).toBe('2026-10-30');
      expect(sharesHistoryMax('demo')).toBe('2025-12-31'); expect(sharesHistoryMax('demo', '2026-10-30')).toBe('2025-12-31');
      expect(sharesHistoryMax('demo', '2025-10-28')).toBe('2025-10-28'); expect(sharesHistoryMax('demo', '2025-02-29')).toBe('2025-12-31');
      vi.setSystemTime(new Date('2025-06-01T16:00:00Z'));
      expect(sharesHistoryMax('demo', '2025-12-31')).toBe('2025-06-02');
    } finally { vi.useRealTimers(); }
  });
  it.each([undefined, null, '', 'bad', '2025-2-01', '2025-02-29', '2024-02-30', '2025-13-01', '2025-00-01', '2025-01-00', '2025-01-32', '2025-01-01T00:00:00Z'])('非法或缺失日历日期不溢出为有效日期：%s', value => {
    expect(historyDate(value)).toBeNull();
  });
  it.each(['2024-01-01', '2024-02-29', '2025-12-31'])('有效日期原样保留：%s', value => { expect(historyDate(value)).toBe(value); });
  it.each([
    [{ listed_on: null, status: 'complete', missing_count: 0 }, '待核'],
    [{ listed_on: '2025-02-29' }, '待核'],
    [{ target_start: null }, '待核'],
    [{ status: 'unknown', missing_count: 0 }, '待核'],
    [{ status: 'completed', missing_count: 2 }, '存在缺口'],
    [{ status: 'complete', missing_count: null }, '缺口数量待核'],
    [{ status: 'complete', missing_count: 0, earliest_date: null }, '实际覆盖待核'],
    [{ status: 'complete', missing_count: 0, latest_date: '2025-02-29' }, '实际覆盖待核'],
    [{ status: 'complete', missing_count: 0, record_count: 0 }, '实际覆盖待核'],
    [{ status: 'complete', missing_count: 0, record_count: null }, '实际覆盖待核'],
    [{ status: 'complete', missing_count: 0 }, '覆盖完整（后端报告）'],
    [{ status: 'submitted', missing_count: 0 }, '已提交（未完成）'],
    [{ status: 'missing', missing_count: 0 }, '缺失待补'],
    [{ status: 'failed', missing_count: 0 }, '补采失败'],
    [{ status: 'future', missing_count: 0 }, '待核（future）'],
  ] satisfies [Partial<SharesHistoryStatusItem>, string][])('状态标签只依据可核验证据：%j', (fields, expected) => {
    expect(historyStatusLabel({ ...missing, ...fields })).toBe(expected);
  });
});

describe('历史补采覆盖组件', () => {
  it('覆盖表121个产品实际每页50行，最后21行，不展开逐日gaps', async () => {
    const mocks = mockStatus();
    const rows = Array.from({ length: 121 }, (_, index) => ({ ...missing, code: String(510000 + index), name: `分页产品${index}`, gaps: Array.from({ length: 500 }, () => ({ start: '2024-01-01', end: '2024-01-02' })) }));
    mocks.status.mockResolvedValue({ mode: 'demo', items: rows });
    view(<SharesHistoryStatus />);
    const panel = within(screen.getByRole('region', { name: '历史补采与覆盖' })); await panel.findByText('分页产品0');
    const pager = within(panel.getByRole('navigation', { name: '历史覆盖分页' }));
    expect(panel.getAllByRole('row')).toHaveLength(51); expect(panel.queryByText('分页产品50')).not.toBeInTheDocument();
    await userEvent.click(pager.getByRole('button', { name: '下一页' })); expect(panel.getAllByRole('row')).toHaveLength(51); expect(panel.getByText('分页产品50')).toBeVisible(); expect(panel.queryByText('分页产品0')).not.toBeInTheDocument();
    await userEvent.click(pager.getByRole('button', { name: '下一页' })); expect(panel.getAllByRole('row')).toHaveLength(22); expect(pager.getByRole('button', { name: '下一页' })).toBeDisabled();
    expect(panel.queryByText('gaps')).not.toBeInTheDocument(); expect(mocks.status).toHaveBeenCalledTimes(1);
  });
  it('上市交易日未知待核，分开展示授权目标、实际上下界及缺口，不用曲线推断完成', async () => {
    const mocks = mockStatus(); const curves = vi.spyOn(api, 'sharesHistory');
    view(<SharesHistoryStatus />);
    const panel = within(screen.getByRole('region', { name: '历史补采与覆盖' }));
    const row = await panel.findByRole('row', { name: /历史缺口ETF/ }); const cells = within(row).getAllByRole('cell');
    expect(cells[1]).toHaveTextContent('2012-05-28'); expect(cells[2]).toHaveTextContent('2024-01-01');
    expect(cells[3]).toHaveTextContent('2024-02-01'); expect(cells[3]).toHaveTextContent('2025-12-30');
    expect(cells[4]).toHaveTextContent('420 / 65'); expect(cells[5]).toHaveTextContent('存在缺口');
    const late = panel.getByRole('row', { name: /晚上市ETF/ }); expect(within(late).getAllByRole('cell')[2]).toHaveTextContent('2025-03-03');
    const unknown = within(panel.getByRole('row', { name: /上市待核ETF/ }));
    expect(unknown.getAllByText('未知（待核）')).toHaveLength(2); expect(unknown.getByText('上市交易日待核，不认定目标已确认')).toBeVisible();
    expect(unknown.getAllByRole('cell')[4]).toHaveTextContent('240 / —'); expect(unknown.getByText('待核', { exact: true })).not.toHaveClass('good');
    expect(panel.getByText(/覆盖接口模式：演示/)).toBeVisible(); expect(panel.queryByText('已完成')).not.toBeInTheDocument();
    expect(mocks.status).toHaveBeenCalledWith({}); expect(mocks.tasks).not.toHaveBeenCalled(); expect(curves).not.toHaveBeenCalled();
  });
  it('状态接口失败不认定零缺口，重试恢复独立覆盖表', async () => {
    const mocks = mockStatus(); mocks.status.mockRejectedValueOnce(new Error('历史状态接口不存在（404）'));
    view(<SharesHistoryStatus group="沪深300" />); const panel = within(screen.getByRole('region', { name: '历史补采与覆盖' }));
    expect(await panel.findByText('读取失败')).toBeVisible(); expect(panel.getByText(/不认定缺口为零/)).toBeVisible();
    expect(panel.queryByRole('table')).not.toBeInTheDocument();
    await userEvent.click(panel.getByRole('button', { name: '重试' }));
    expect(await panel.findByRole('row', { name: /历史缺口ETF/ })).toBeVisible();
    expect(panel.queryByText('读取失败')).not.toBeInTheDocument(); expect(mocks.status).toHaveBeenCalledTimes(2);
    expect(mocks.status).toHaveBeenLastCalledWith({ group: '沪深300' });
  });
  it('刷新失败保留缓存但明确陈旧，空 items 不视为补采完成', async () => {
    const mocks = mockStatus(); view(<SharesHistoryStatus />); const panel = within(screen.getByRole('region', { name: '历史补采与覆盖' }));
    await panel.findByRole('row', { name: /历史缺口ETF/ }); mocks.status.mockRejectedValueOnce(new Error('状态服务超时'));
    await userEvent.click(panel.getByRole('button', { name: '刷新历史覆盖' }));
    expect(await panel.findByText('读取失败 · 当前显示上次缓存，不能视为最新')).toBeVisible();
    expect(panel.getByRole('row', { name: /历史缺口ETF/ })).toHaveTextContent('存在缺口');
    mocks.status.mockResolvedValue({ mode: 'unknown', items: [] }); await userEvent.click(panel.getByRole('button', { name: '重试' }));
    expect(await panel.findByText(/状态接口尚无产品记录/)).toHaveTextContent('不视为补采完成');
    expect(panel.queryByRole('table')).not.toBeInTheDocument(); expect(panel.getByText(/覆盖接口模式：未知/)).toBeVisible();
  });
  it('代码、分组、资产类沿用已提交筛选，重复POST仍从2024补missing且不传end', async () => {
    const mocks = mockStatus(); mocks.create.mockResolvedValueOnce(submitted).mockResolvedValueOnce({ ...submitted, id: 'history-task-2' }).mockResolvedValueOnce({ ...submitted, id: 'history-task-3' });
    const result = view(<SharesHistoryStatus code="510300" group="沪深300 / 核心" assetClass="宽基" />);
    const panel = within(screen.getByRole('region', { name: '历史补采与覆盖' }));
    await panel.findByRole('row', { name: /历史缺口ETF/ });
    expect(mocks.status).toHaveBeenCalledWith({ codes: '510300', group: '沪深300 / 核心', asset_class: '宽基' });
    for (let attempt = 1; attempt <= 2; attempt++) {
      await userEvent.click(panel.getByRole('button', { name: '历史补采' }));
      expect(await panel.findByText(`history-task-${attempt}`, { exact: true })).toBeVisible();
      expect(mocks.create).toHaveBeenNthCalledWith(attempt, { kind: 'shares_history', start: '2024-01-01', codes: ['510300'], group: '沪深300 / 核心', asset_class: '宽基' });
      await userEvent.click(panel.getByRole('button', { name: '刷新历史覆盖' }));
      await waitFor(() => expect(mocks.status).toHaveBeenCalledTimes(attempt + 1));
      expect(panel.getByRole('row', { name: /历史缺口ETF/ })).toHaveTextContent('420 / 65');
      expect(panel.getByRole('row', { name: /历史缺口ETF/ })).toHaveTextContent('存在缺口');
    }
    await userEvent.click(within(panel.getByRole('row', { name: /晚上市ETF/ })).getByRole('button', { name: '继续补采缺口' }));
    await panel.findByText('history-task-3');
    expect(mocks.create).toHaveBeenLastCalledWith({ kind: 'shares_history', start: '2024-01-01', codes: ['510310'], group: '沪深300 / 核心', asset_class: '宽基' });
    expect(panel.getAllByText('已提交（未完成）')).toHaveLength(3); expect(panel.getAllByText(/列表未返回此任务/)).toHaveLength(3);
    expect(panel.queryByRole('progressbar')).not.toBeInTheDocument(); expect(panel.queryByText(/\d+%/)).not.toBeInTheDocument(); expect(panel.queryByText('已完成', { exact: true })).not.toBeInTheDocument();
    result.rerender(<ToastProvider><SharesHistoryStatus group="国债" assetClass="债券" /></ToastProvider>);
    await waitFor(() => expect(mocks.status).toHaveBeenLastCalledWith({ group: '国债', asset_class: '债券' }));
  });
  it('重复返回相同任务不重复行，任务失败直接显示后端错误，提交拒绝不伪造受理', async () => {
    const mocks = mockStatus(); mocks.tasks.mockResolvedValue({ items: [{ ...submitted, status: 'failed', message: '补采部分失败', errors: ['深市日份额服务不可用'] }] });
    view(<SharesHistoryStatus />); const panel = within(screen.getByRole('region', { name: '历史补采与覆盖' })); await panel.findByRole('row', { name: /历史缺口ETF/ });
    await userEvent.click(panel.getByRole('button', { name: '历史补采' }));
    expect(await panel.findByText('补采部分失败')).toBeVisible(); expect(panel.getByText('深市日份额服务不可用')).toBeVisible(); expect(panel.getByText('失败', { exact: true })).toBeVisible();
    await userEvent.click(panel.getByRole('button', { name: '历史补采' })); await waitFor(() => expect(mocks.create).toHaveBeenCalledTimes(2));
    expect(panel.getAllByText(submitted.id)).toHaveLength(1);
    expect(mocks.create).toHaveBeenLastCalledWith({ kind: 'shares_history', start: '2024-01-01' });
    mocks.create.mockRejectedValueOnce(new Error('历史补采提交拒绝（403）'));
    await userEvent.click(panel.getByRole('button', { name: '历史补采' })); expect(await screen.findByText('历史补采提交拒绝（403）')).toBeVisible();
    expect(panel.getAllByText(submitted.id)).toHaveLength(1); expect(panel.queryByText('已完成')).not.toBeInTheDocument();
  });
  it('任务页模式接口失败禁止提交历史日期，重试演示模式后恢复默认2024', async () => {
    const mocks = mockStatus();
    vi.spyOn(api, 'sharesOverview').mockRejectedValueOnce(new Error('模式读取失败')).mockResolvedValue({ mode: 'demo', as_of: '2025-03-28', items: [], groups: [], coverage: {}, notice: '' });
    view(<TasksPage />);
    await userEvent.selectOptions(screen.getByLabelText('任务类型'), 'shares_history');
    await screen.findByText('读取失败');
    expect(screen.getByRole('button', { name: '创建任务' })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: '重试' }));
    await waitFor(() => expect(screen.getByRole('button', { name: '创建任务' })).toBeEnabled());
    expect(screen.getByLabelText('开始日期')).toHaveValue('2024-01-01');
    expect(screen.getByLabelText('结束日期')).toHaveAttribute('max', '2025-03-28');
    expect(mocks.create).not.toHaveBeenCalled();
  });
  it('任务页历史补采默认2024、demo上限2025，多代码去重并保持submitted无进度或完成时间', async () => {
    const mocks = mockStatus(); mocks.tasks.mockResolvedValue({ items: [submitted] });
    vi.spyOn(api, 'sharesOverview').mockResolvedValue({ mode: 'demo', as_of: '2026-10-30', groups: [], items: [], coverage: {}, notice: '' });
    view(<TasksPage />); await userEvent.selectOptions(screen.getByLabelText('任务类型'), 'shares_history');
    await waitFor(() => expect(screen.getByLabelText('开始日期')).toHaveAttribute('max', '2025-12-31'));
    expect(screen.getByLabelText('开始日期')).toHaveValue('2024-01-01'); expect(screen.getByLabelText('结束日期')).toHaveValue('');
    await userEvent.type(screen.getByLabelText('ETF 代码'), '510300,159919,510300'); await userEvent.type(screen.getByLabelText('指数分组'), ' 沪深300 ');
    await userEvent.selectOptions(screen.getByLabelText('资产类别'), '宽基'); await userEvent.click(screen.getByRole('button', { name: '创建任务' }));
    expect(mocks.create).toHaveBeenCalledWith({ kind: 'shares_history', start: '2024-01-01', codes: ['510300', '159919'], group: '沪深300', asset_class: '宽基' });
    const row = within(screen.getByRole('row', { name: /history-task-1/ }));
    expect(row.getByText('已提交（未完成）')).toBeVisible(); expect(row.getByText('尚无可核验进度')).toBeVisible(); expect(row.getByText('未完成（仅提交受理）')).toBeVisible();
    expect(row.queryByRole('progressbar')).not.toBeInTheDocument(); expect(row.queryByText('100%')).not.toBeInTheDocument(); expect(row.queryByText('已完成', { exact: true })).not.toBeInTheDocument();
  });
});

describe('历史覆盖真实ApiClient契约（仅模拟fetch）', () => {
  it.each(['510300', '510300,159919'])('GET codes=%s与中文group/asset_class编码，不发送token或手写Origin', async codes => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(json(sharesHistoryStatus)); const client = new ApiClient('/custom/api');
    expect(await client.sharesHistoryStatus({ codes, group: '沪深300 / 核心', asset_class: '宽基' })).toEqual(sharesHistoryStatus);
    const [url, options] = fetchMock.mock.calls[0]; const parsed = new URL(String(url), 'http://localhost');
    expect(parsed.pathname).toBe('/custom/api/shares/history/status'); expect(Object.fromEntries(parsed.searchParams)).toEqual({ codes, group: '沪深300 / 核心', asset_class: '宽基' });
    expect(fetchMock).toHaveBeenCalledTimes(1); expect(options?.credentials).toBe('same-origin'); expect(options?.signal).toBeInstanceOf(AbortSignal);
    expect(new Headers(options?.headers).has('X-ETF-Token')).toBe(false); expect(new Headers(options?.headers).has('Origin')).toBe(false);
  });
  it('解码未知和异常计数保持null，不用成立日替代上市交易日，缺items显式失败可重试', async () => {
    expect(transformSharesHistoryStatusItem({ code: '159919', established_on: '2020-01-01', record_count: '100', missing_count: -1 })).toMatchObject({ listed_on: null, target_start: null, earliest_date: null, latest_date: null, record_count: null, missing_count: null, status: 'unknown' });
    expect(transformSharesHistoryStatusItem({ record_count: Infinity, missing_count: 1.5 })).toMatchObject({ record_count: null, missing_count: null });
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(json({ detail: '历史状态未实现' }, 404)).mockResolvedValueOnce(json({ mode: 'live' })).mockResolvedValueOnce(json({ mode: 'future', items: [] }));
    const client = new ApiClient(); await expect(client.sharesHistoryStatus()).rejects.toMatchObject({ status: 404, message: '历史状态未实现' });
    await expect(client.sharesHistoryStatus()).rejects.toThrow('未返回有效 items'); expect(await client.sharesHistoryStatus()).toEqual({ mode: 'unknown', items: [] }); expect(fetchMock).toHaveBeenCalledTimes(3);
  });
  it('重复历史补采复用真实session token；403不自动重放，下次重新获取token，不擅造end或Origin', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(json({ token: 'history-session-old' })).mockResolvedValueOnce(json(submitted)).mockResolvedValueOnce(json({ detail: '历史补采令牌失效' }, 403)).mockResolvedValueOnce(json({ token: 'history-session-new' })).mockResolvedValueOnce(json(submitted));
    const client = new ApiClient(); const request = { kind: 'shares_history' as const, start: '2024-01-01', codes: ['510300', '159919'], group: '沪深300', asset_class: '宽基' };
    expect((await client.createTask(request)).status).toBe('submitted'); await expect(client.createTask(request)).rejects.toThrow('历史补采令牌失效'); expect(fetchMock).toHaveBeenCalledTimes(3);
    await client.createTask(request); expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(['/api/session', '/api/tasks', '/api/tasks', '/api/session', '/api/tasks']);
    for (const index of [1, 2, 4]) {
      const options = fetchMock.mock.calls[index][1]!; expect(options.method).toBe('POST'); expect(JSON.parse(String(options.body))).toEqual(request);
      expect(new Headers(options.headers).get('X-ETF-Token')).toBe(index === 4 ? 'history-session-new' : 'history-session-old');
      expect(new Headers(options.headers).has('Origin')).toBe(false); expect(options.credentials).toBe('same-origin');
    }
  });
});
