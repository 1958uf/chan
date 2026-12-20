import { Fragment, useState, type FormEvent } from 'react';
import { api } from '../api/client';
import { Badge, billion, Empty, ResourceStatus, useResource, useToast } from '../ui';

/** 记录浏览筛选：草稿态由表单编辑，提交后生效并重置分页。 */
interface RecordFilters { start: string; end: string }

/** 线路映射：观察池的组织结构，组名与目录分类一致，未列出的组自动归入其他。 */
const LINES: { name: string; groups: string[] }[] = [
  { name: '宽基 · 市值主线', groups: ['上证50', '沪深300', '中证A500', '中证500', '中证1000', '中证2000'] },
  { name: '宽基 · 板块线', groups: ['创业板', '创业板50', '科创50', '科创100'] },
  { name: '风格', groups: ['红利', '红利低波', '自由现金流'] },
  { name: '跨境', groups: ['恒生科技', '恒生指数', '恒生中国企业', '纳指100', '标普500', '日经225'] },
  { name: '商品', groups: ['黄金'] },
];

/** 功能：单只ETF的原始记录展开面板；输入：六位代码；输出：日期筛选、分页记录表。 */
function CodeRecords({ code }: { code: string }) {
  const [draft, setDraft] = useState<RecordFilters>({ start: '', end: '' });
  const [applied, setApplied] = useState<RecordFilters>({ start: '', end: '' });
  const [offset, setOffset] = useState(0);
  const limit = 20;
  const resource = useResource(() => api.databaseRecords({
    code, start: applied.start || undefined, end: applied.end || undefined, limit, offset, order: 'desc',
  }), [code, applied.start, applied.end, offset]);

  /** 功能：提交日期筛选并归零分页；输入：表单事件；输出：更新生效筛选。 */
  const submit = (event: FormEvent) => {
    event.preventDefault();
    setApplied({ ...draft });
    setOffset(0);
  };
  const data = resource.data;
  return <div>
    <form className="toolbar" onSubmit={submit}>
      <label>开始日期<input aria-label="开始日期" type="date" value={draft.start} onChange={event => setDraft({ ...draft, start: event.target.value })} /></label>
      <label>结束日期<input aria-label="结束日期" type="date" value={draft.end} onChange={event => setDraft({ ...draft, end: event.target.value })} /></label>
      <button className="primary" type="submit">筛选</button>
    </form>
    <ResourceStatus resource={resource} />
    {data && (data.items.length > 0
      ? <div className="table-wrap"><table>
          <thead><tr><th>交易日期</th><th>份额（亿份）</th><th>原始值（份）</th><th>当日净值</th><th>来源</th><th>质量</th><th>采集时间</th></tr></thead>
          <tbody>{data.items.map(item => <tr key={`${item.code}-${item.trade_date}-${item.source}`}>
            <td className="mono">{item.trade_date}</td>
            <td>{billion(item.shares)}</td>
            <td><small>{item.shares.toLocaleString()}</small></td>
            <td>{item.nav != null ? item.nav.toFixed(4) : '—'}</td>
            <td><small>{item.source}</small></td>
            <td><Badge value={item.quality} /></td>
            <td><small>{item.fetched_at.replace('T', ' ').slice(0, 19)}</small></td>
          </tr>)}</tbody>
        </table></div>
      : <Empty>当前筛选没有记录；缺失不等于零。</Empty>)}
    {data && <div className="actions">
      <button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - limit))}>上一页</button>
      <span className="muted">最新在前 · 第 {offset + 1}–{offset + data.items.length} 条{data.has_more ? '' : ' · 已到最早'}</span>
      <button disabled={!data.has_more} onClick={() => setOffset(offset + limit)}>下一页</button>
    </div>}
  </div>;
}

/** 功能：按线路树状展示观察池逐标的覆盖与原始记录；输入：无；输出：00 本地数据库页。 */
export function DatabasePage() {
  const summary = useResource(() => api.databaseSummary(), []);
  const [openGroups, setOpenGroups] = useState<Set<string>>(new Set());
  const [expanded, setExpanded] = useState<string | null>(null);
  const data = summary.data;

  /** 功能：把目录成员组装为线路树；输入：无；输出：线路列表（含未映射组的兜底线）。 */
  const buildLines = () => {
    if (!data) return [];
    const byGroup = new Map<string, typeof data.per_code>();
    for (const item of data.per_code) {
      const key = item.group || '未分组';
      const list = byGroup.get(key) || [];
      list.push(item);
      byGroup.set(key, list);
    }
    const lines = LINES
      .map(line => ({ name: line.name, groups: line.groups.filter(group => byGroup.has(group))
        .map(group => ({ group, items: byGroup.get(group)! })) }))
      .filter(line => line.groups.length > 0);
    const mapped = new Set(LINES.flatMap(line => line.groups));
    const others = [...byGroup.keys()].filter(group => !mapped.has(group));
    if (others.length) {
      lines.push({ name: '其他', groups: others.map(group => ({ group, items: byGroup.get(group)! })) });
    }
    return lines;
  };
  const lines = buildLines();

  /** 功能：切换组展开状态；输入：线路+组的唯一键；输出：更新展开集合。 */
  const toggleGroup = (key: string) => setOpenGroups(previous => {
    const next = new Set(previous);
    if (next.has(key)) { next.delete(key); } else { next.add(key); }
    return next;
  });

  return <>
    <div className="page-heading"><div><h1>本地数据库</h1></div></div>
    <ResourceStatus resource={summary} />
    {data && <>
      <section className="panel">
        <div className="panel-title"><h2>数据库概览</h2><span className="muted">{data.database} · {data.mode === 'demo' ? '演示模式' : '真实模式'}</span></div>
        <div className="market-grid">
          <div><span>份额记录</span><strong>{data.shares.count.toLocaleString()} 条</strong><small>{data.shares.first_day || '—'} ～ {data.shares.last_day || '—'}</small></div>
          <div><span>交易日历</span><strong>{data.calendar.count.toLocaleString()} 天</strong><small>{data.calendar.first_day || '—'} ～ {data.calendar.last_day || '—'}</small></div>
          <div><span>目录 / 任务 / 告警 / 修订</span><strong>{(data.counts.catalogue ?? 0).toLocaleString()} 只</strong><small>任务 {data.counts.tasks ?? 0} · 告警 {data.counts.alerts ?? 0} · 修订 {data.counts.revisions ?? 0}</small></div>
          {Object.entries(data.sources).map(([source, count]) => (
            <div key={source}><span>{source}</span><strong>{count.toLocaleString()} 条</strong><small>交易所来源真实计数</small></div>
          ))}
        </div>
      </section>
      <section className="panel">
        <div className="panel-title"><h2>观察池 · 逐标的覆盖</h2><span className="muted">共 {data.per_code.length} 只 · 点击组展开成员 · 点击成员展开原始记录</span></div>
        <div className="table-wrap"><table>
          <thead><tr><th>代码 / 名称</th><th>记录数</th><th>覆盖区间</th><th>最新份额</th><th>最新净值</th><th>上市日期</th></tr></thead>
          <tbody>
            {lines.map(line => <Fragment key={line.name}>
              <tr style={{ background: '#111e32' }}>
                <td colSpan={6}><strong>{line.name}</strong><small>{line.groups.reduce((sum, g) => sum + g.items.length, 0)} 只 · 合计 {billion(line.groups.reduce((sum, g) => sum + g.items.reduce((s, i) => s + (i.latest_shares || 0), 0), 0))} 亿份</small></td>
              </tr>
              {line.groups.map(({ group, items }) => {
                const key = `${line.name}|${group}`;
                const open = openGroups.has(key);
                const total = items.reduce((sum, item) => sum + (item.latest_shares || 0), 0);
                return <Fragment key={group}>
                  <tr style={{ cursor: 'pointer', background: '#0d1728' }} title="点击展开/收起组成员" onClick={() => toggleGroup(key)}>
                    <td colSpan={6}><strong className="mono">{open ? '▾' : '▸'} {group}</strong><small>{items.length} 只 · 合计 {billion(total)} 亿份</small></td>
                  </tr>
                  {open && items.map(item => <Fragment key={item.code}>
                    <tr style={{ cursor: 'pointer' }} title="点击展开/收起原始记录" onClick={() => setExpanded(expanded === item.code ? null : item.code)}>
                      <td><strong className="mono">{expanded === item.code ? '▾' : '▸'} {item.code}</strong><small>{item.name || '目录无名称'}</small></td>
                      <td>{item.records.toLocaleString()}</td>
                      <td>{item.first_day || '—'} ～ {item.last_day || '—'}</td>
                      <td>{billion(item.latest_shares)} 亿份</td>
                      <td>{item.latest_nav != null ? item.latest_nav.toFixed(4) : '待采集'}</td>
                      <td>{item.listed_on || '待核验'}</td>
                    </tr>
                    {expanded === item.code && <tr>
                      <td colSpan={6} style={{ padding: '4px 14px 18px', background: '#0d1728' }}><CodeRecords code={item.code} /></td>
                    </tr>}
                  </Fragment>)}
                </Fragment>;
              })}
            </Fragment>)}
          </tbody>
        </table></div>
      </section>
    </>}
  </>;
}
