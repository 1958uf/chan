import { useEffect, useRef, useState } from 'react';
import { api } from '../api/client';
import type { ApiMode, SharesHistoryStatusItem, Task, TaskRequest } from '../api/types';
import { Badge, Empty, errorText, number, ResourceStatus, useMutation, useResource } from '../ui';

// 历史授权起点；逐产品实际目标由后端按上市交易日取较晚者。
export const SHARES_HISTORY_START = '2024-01-01';
/** 功能：校验日历日期；输入：可能缺失的日期；输出：有效日期或空值，不接受溢出日期。 */
export function historyDate(value: string | null | undefined): string | null {
  if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const date = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value ? value : null;
}
/** 功能：限制历史日期上界；输入：接口模式与已披露日期；输出：中国今日或不晚于2025年的演示截止日。 */
export function sharesHistoryMax(mode?: ApiMode, disclosed?: string | null): string {
  const parts = new Intl.DateTimeFormat('en-US', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(new Date());
  const today = ['year', 'month', 'day'].map(type => parts.find(part => part.type === type)!.value).join('-');
  if (mode !== 'demo') return today;
  const sample = historyDate(disclosed);
  return [today, '2025-12-31', ...(sample?.startsWith('2025-') ? [sample] : [])].sort()[0];
}
/** 功能：展示可核验历史日期；输入：原始日期；输出：有效日期或待核文案。 */
function dateLabel(value: string | null): string { return historyDate(value) || '未知（待核）'; }
/** 功能：解释历史覆盖状态；输入：后端状态行；输出：中文标签，缺口或上市日未知不显示已完成。 */
export function historyStatusLabel(item: SharesHistoryStatusItem): string {
  if (!historyDate(item.listed_on) || !historyDate(item.target_start) || item.status === 'unknown') return '待核';
  if (item.missing_count != null && item.missing_count > 0) return '存在缺口';
  const labels: Record<string, string> = { complete: '覆盖完整（后端报告）', completed: '覆盖完整（后端报告）', missing: '缺失待补', partial: '部分缺失', submitted: '已提交（未完成）', pending: '待执行', queued: '排队', running: '补采中', failed: '补采失败', error: '补采失败', queryFailed: '历史查询失败' };
  if (['complete', 'completed'].includes(item.status)) {
    if (item.missing_count == null) return '缺口数量待核';
    if (!historyDate(item.earliest_date) || !historyDate(item.latest_date) || item.record_count == null || item.record_count === 0) return '实际覆盖待核';
  }
  return labels[item.status] || `待核（${item.status || 'unknown'}）`;
}

/** 功能：展示逐产品历史范围并可重复补采缺口；输入：已提交的产品、分组、资产类筛选；输出：后端覆盖表和真实任务受理状态。 */
export function SharesHistoryStatus({ code = '', group = '', assetClass = '' }: { code?: string; group?: string; assetClass?: string }) {
  const status = useResource(() => api.sharesHistoryStatus({ ...(code ? { codes: code } : {}), ...(group ? { group } : {}), ...(assetClass ? { asset_class: assetClass } : {}) }), [code, group, assetClass]);
  const [submitted, setSubmitted] = useState<Task[]>([]);
  const taskRequest = useRef<Promise<{ items: Task[] }> | null>(null);
  /** 功能：复用仍在执行的任务读取；输入：无；输出：同一请求结果，慢接口不因轮询重叠而永久失效。 */
  const loadTasks = () => {
    if (!submitted.length) return Promise.resolve({ items: [] as Task[] });
    if (!taskRequest.current) taskRequest.current = api.tasks().finally(() => { taskRequest.current = null; });
    return taskRequest.current;
  };
  const tasks = useResource(loadTasks, [submitted.map(task => task.id).join(',')], submitted.length ? 3000 : 0);
  const mutation = useMutation();
  const items = status.data?.items || [];
  const [coveragePage, setCoveragePage] = useState(0);
  useEffect(() => { setCoveragePage(0); }, [code, group, assetClass]);
  const pageCount = Math.max(1, Math.ceil(items.length / 50));
  const currentPage = Math.min(coveragePage, pageCount - 1);
  // 产品覆盖表同样每页最多50行，不展开后端原始 gaps 窗口列表。
  const visibleItems = items.slice(currentPage * 50, (currentPage + 1) * 50);
  /** 功能：重新提交既定历史范围，让后端仅补缺失；输入：可选单产品代码；输出：任务受理记录，不假报采集完成。 */
  const collect = async (selectedCode = code) => {
    const request: TaskRequest = { kind: 'shares_history', start: SHARES_HISTORY_START, ...(selectedCode ? { codes: [selectedCode] } : {}), ...(group ? { group } : {}), ...(assetClass ? { asset_class: assetClass } : {}) };
    await mutation.run(async () => {
      const task = await api.createTask(request);
      setSubmitted(previous => [task, ...previous.filter(item => item.id !== task.id)]);
    }, '历史补采已提交，尚未完成；重新提交由后端继续补缺失，截止到最新已披露份额日');
  };
  return <section className="panel" aria-label="历史补采与覆盖">
    <div className="panel-title"><h2>历史补采与覆盖</h2><div className="actions"><button disabled={status.loading} onClick={() => void status.reload()}>刷新历史覆盖</button><button className="primary" disabled={mutation.busy} onClick={() => void collect()}>历史补采</button></div></div>
    <p className="muted">范围：{code || group || assetClass || '全部目录产品'}。默认从 max(2024-01-01, 上市交易日) 开始，到最新已披露份额日，不超过今日。演示数据固定在2025年，不构造未来记录；上市交易日不是成立日，未知必须待核。</p>
    <p className="muted">重新提交可继续 missing 缺口；前端只提交任务，不直接联网采日份额，不采行情或净值。下表来自独立状态接口，不用曲线最早日期推断覆盖完整。</p>
    <ResourceStatus resource={status} />
    {status.error && <p className="warn-text">历史补采状态暂不可用，等待后端接口协调；不认定缺口为零。可重试恢复。</p>}
    {status.data && <p className="muted">覆盖接口模式：{status.data.mode === 'demo' ? '演示（固定样例）' : status.data.mode === 'live' ? '真实数据，须核验' : '未知（待核）'}</p>}
    {items.length ? <div className="table-wrap"><table><thead><tr><th>ETF</th><th>上市交易日</th><th>目标起点</th><th>实际最早 / 最新日期</th><th>记录数 / 缺口数</th><th>缺口状态 / 说明</th><th>补采操作</th></tr></thead><tbody>{visibleItems.map(item => <tr key={item.code}><td>{item.name || item.code}<small>{item.code}</small></td><td>{dateLabel(item.listed_on)}</td><td>{dateLabel(item.target_start)}{!historyDate(item.listed_on) && <small className="warn-text">上市交易日待核，不认定目标已确认</small>}</td><td>{dateLabel(item.earliest_date)}<small>{dateLabel(item.latest_date)}</small></td><td>{number(item.record_count, 0)} / {number(item.missing_count, 0)}</td><td><span className="badge warn">{historyStatusLabel(item)}</span><small>服务返回：{item.status || 'unknown'}</small><small>{item.message || '未提供说明，待核'}</small></td><td><button disabled={mutation.busy || !/^\d{6}$/.test(item.code)} onClick={() => void collect(item.code)}>继续补采缺口</button></td></tr>)}</tbody></table></div> : !status.loading && !status.error && <Empty>状态接口尚无产品记录，历史范围与缺口待核；不视为补采完成。</Empty>}
    {items.length > 0 && <nav className="actions" aria-label="历史覆盖分页"><button disabled={status.loading || currentPage === 0} onClick={() => setCoveragePage(currentPage - 1)}>上一页</button><span>第 {currentPage + 1} / {pageCount} 页 · 每页50条 · 返回 {items.length} 个产品</span><button disabled={status.loading || currentPage + 1 >= pageCount} onClick={() => setCoveragePage(currentPage + 1)}>下一页</button></nav>}
    {submitted.length > 0 && <><h3>历史补采任务</h3><p className="muted">任务 submitted 仅表示已提交，不等于 completed；不估算进度，完成与缺口变化请读取后端任务和刷新历史覆盖。</p><ResourceStatus resource={tasks} /><div className="table-wrap"><table><thead><tr><th>任务编号</th><th>后端状态</th><th>消息</th></tr></thead><tbody>{submitted.map(snapshot => {
      const latest = tasks.data?.items.find(task => task.id === snapshot.id);
      const task = latest || snapshot;
      return <tr key={task.id}><td>{task.id}</td><td><Badge value={task.status} />{!latest && <small>列表未返回此任务，当前为提交响应，不推断终态</small>}</td><td>{task.message || '暂无后端消息'}{task.errors?.map((error, index) => <small className="warn-text" key={index}>{errorText(error)}</small>)}</td></tr>;
    })}</tbody></table></div></>}
  </section>;
}
