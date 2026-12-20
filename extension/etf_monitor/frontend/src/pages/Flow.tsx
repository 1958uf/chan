import { useMemo, useState } from 'react';
import type { ECharts, EChartsOption, SeriesOption } from 'echarts';
import { api } from '../api/client';
import type { SharePeriod } from '../api/types';
import { Chart } from '../components/Chart';
import { Badge, Empty, ResourceStatus, useResource } from '../ui';

const PERIODS: Record<SharePeriod, string> = { day: '当日', week: '本周', month: '本月' };
const GROUPS = ['全部宽基', '上证50', '沪深300', '中证A500', '中证500', '中证1000', '中证2000', '创业板', '创业板50',
  '科创50', '科创100', '红利', '红利低波', '自由现金流', '恒生科技', '恒生指数', '恒生中国企业',
  '纳指100', '标普500', '日经225', '黄金'];

/** 功能：元转亿元数值；输入：元金额；输出：亿元或null。 */
const yi = (value: number | null | undefined) => value == null || !Number.isFinite(value) ? null : value / 1e8;
/** 功能：元转亿元显示；输入：元金额；输出：亿元文本。 */
const yiText = (value: number | null | undefined) => { const v = yi(value); return v == null ? '—' : (v >= 0 ? '+' : '') + v.toFixed(2); };
/** 功能：流量着色类；输入：元金额；输出：样式类。 */
const tone = (value: number | null | undefined) => value == null ? '' : value > 0 ? 'up' : value < 0 ? 'down' : '';

/** 功能：净流入观察看盘页：主图K线+份额叠加、副图净流入柱与联动大表；输入：无；输出：01页面。 */
export function FlowPage() {
  const [period, setPeriod] = useState<SharePeriod>('day');
  const [group, setGroup] = useState('全部宽基');
  const [selectedDate, setSelectedDate] = useState<string | null>(null);
  const [sortKey, setSortKey] = useState<'flow' | 'premium'>('flow');
  const [adjusted, setAdjusted] = useState(true);
  const overview = useResource(() => api.flowOverview({ period }), [period]);
  const chart = useResource(() => api.flowChart({ group }), [group]);
  const table = useResource(() => api.flowTable({ group, day: selectedDate || undefined }), [group, selectedDate]);

  const data = chart.data;
  const option = useMemo<EChartsOption | null>(() => {
    if (!data || data.dates.length === 0) return null;
    const dates = data.dates;
    const source = adjusted ? data.shares : data.raw_shares;
    const sharesYi = source.map(v => v == null ? null : +(v / 1e8).toFixed(2));
    const flowYi = data.flow.map(v => v == null ? null : +(v / 1e8).toFixed(3));
    const extremeSet = new Set(data.extremes);
    const flowBars = flowYi.map((value, position) => ({
      value,
      itemStyle: {
        color: extremeSet.has(dates[position])
          ? (value != null && value >= 0 ? '#ff5252' : '#00e5c3')
          : (value != null && value >= 0 ? 'rgba(240,113,111,0.85)' : 'rgba(78,205,196,0.85)'),
        borderRadius: value != null && value >= 0 ? [2, 2, 0, 0] : [0, 0, 2, 2],
      },
    }));
    const seriesList: SeriesOption[] = [];
    if (data.index_name) {
      seriesList.push({
        name: data.index_name, type: 'candlestick', xAxisIndex: 0, yAxisIndex: 0, data: data.index_ohlc,
        barMaxWidth: 18, z: 2,
        itemStyle: { color: '#f0524d', color0: '#2fbfa8', borderColor: '#f0524d', borderColor0: '#2fbfa8' },
      });
    }
    const eventMarks = data.events.map(event => ({
      xAxis: event.date,
      lineStyle: { color: 'rgba(232,176,75,0.5)', type: 'dashed' as const, width: 1 },
      label: { show: true, position: 'insideEndTop' as const, color: '#e8b04b', fontSize: 9, formatter: `${event.name}·${event.kind}` },
    }));
    seriesList.push({
      name: adjusted ? '组内份额·复权（亿份）' : '组内份额·原始（亿份）', type: 'line', xAxisIndex: 0, yAxisIndex: 1, data: sharesYi,
      smooth: 0.35, symbol: 'none', lineStyle: { width: 2, color: '#6fa8f5' },
      areaStyle: { color: { type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
        colorStops: [{ offset: 0, color: 'rgba(111,168,245,0.28)' }, { offset: 1, color: 'rgba(111,168,245,0.02)' }] } },
      z: 3,
      markLine: {
        silent: true, symbol: 'none', animation: false,
        data: [
          ...(selectedDate ? [{
            xAxis: selectedDate,
            lineStyle: { color: 'rgba(220,232,255,0.6)', type: 'solid' as const, width: 1 },
            label: { show: true, position: 'insideEndTop' as const, color: '#dce8ff', fontSize: 10, formatter: selectedDate },
          }] : []),
          ...eventMarks,
        ],
      },
    });
      seriesList.push({
        name: '净流入（亿元）', type: 'bar', xAxisIndex: 1, yAxisIndex: 2, data: flowBars,
        barMaxWidth: 10, z: 2,
      });
    return {
      backgroundColor: 'transparent',
      animationDuration: 350,
      axisPointer: { link: [{ xAxisIndex: 'all' }], lineStyle: { color: '#8fa8d0', type: 'dashed' } },
      grid: [
        { top: 46, left: 68, right: 68, height: '44%' },
        { top: '64%', left: 68, right: 68, height: '23%' },
      ],
      xAxis: [
        { type: 'category', gridIndex: 0, data: dates, boundaryGap: true, axisLine: { lineStyle: { color: '#31425f' } },
          axisLabel: { show: false }, axisTick: { show: false } },
        { type: 'category', gridIndex: 1, data: dates, boundaryGap: true, axisLine: { lineStyle: { color: '#31425f' } },
          axisLabel: { color: '#7d95bb', fontSize: 10, hideOverlap: true }, axisTick: { show: false } },
      ],
      yAxis: [
        { gridIndex: 0, scale: true, splitLine: { lineStyle: { color: '#1c2b45', type: 'dashed' } },
          axisLabel: { color: '#e8b04b', fontSize: 10, formatter: (v: number) => v.toFixed(0) } },
        { gridIndex: 0, scale: true, position: 'right', splitLine: { show: false },
          axisLabel: { color: '#6fa8f5', fontSize: 10, formatter: (v: number) => `${v.toFixed(0)}亿份` } },
        { gridIndex: 1, scale: true, splitLine: { lineStyle: { color: '#1c2b45', type: 'dashed' } },
          axisLabel: { color: '#a7b7d0', fontSize: 10, formatter: (v: number) => `${v.toFixed(0)}亿` } },
      ],
      dataZoom: [
        { type: 'inside', xAxisIndex: [0, 1], filterMode: 'filter', zoomOnMouseWheel: true, moveOnMouseMove: true },
        { type: 'slider', xAxisIndex: [0, 1], bottom: 4, height: 16, filterMode: 'filter',
          borderColor: '#2a3b58', backgroundColor: 'rgba(13,23,40,0.6)', fillerColor: 'rgba(82,124,225,0.18)',
          handleStyle: { color: '#527ce1', borderColor: '#88acff' }, moveHandleStyle: { color: '#3a5588' },
          dataBackground: { lineStyle: { color: '#3a5588' }, areaStyle: { color: 'rgba(58,85,136,0.3)' } },
          textStyle: { color: '#7d95bb', fontSize: 9 }, brushSelect: false },
      ],
      series: seriesList,
      tooltip: {
        trigger: 'axis', backgroundColor: 'rgba(10,18,32,0.92)', borderColor: '#33517b',
        textStyle: { color: '#dce8ff', fontSize: 11 },
        axisPointer: { type: 'cross', crossStyle: { color: '#5a76a8' } },
        formatter: (params: unknown) => {
          const list = params as { axisValue: string; seriesName: string; value: number | null | [number, number, number, number]; marker: string }[];
          if (!Array.isArray(list) || !list.length) return '';
          const day = list[0].axisValue;
          const lines = list.map(item => {
            let text = '—';
            if (Array.isArray(item.value)) {
              const [, close] = item.value;
              text = String(close);
            } else if (item.value != null) text = String(item.value);
            return `${item.marker}${item.seriesName}：<strong>${text}</strong>`;
          });
          return `<div style="font-family:Consolas,monospace">${day}<br/>${lines.join('<br/>')}</div>`;
        },
      },
    };
  }, [data, selectedDate, adjusted]);

  /** 功能：图表点击选日联动表格；输入：ECharts实例；输出：无。 */
  const bindChart = (instance: ECharts) => {
    instance.on('click', params => {
      if (params.componentType === 'series' && params.dataIndex != null && data) {
        setSelectedDate(data.dates[params.dataIndex] ?? null);
      }
    });
  };

  const overviewData = overview.data;
  const totalFlow = overviewData ? overviewData.items.reduce((sum, item) => sum + (item.flow || 0), 0) : null;
  const rows = table.data?.items || [];
  const sorted = [...rows].sort((a, b) => {
    if (sortKey === 'flow') return (b.flow ?? -Infinity) - (a.flow ?? -Infinity);
    return (b.premium_pct ?? -Infinity) - (a.premium_pct ?? -Infinity);
  });
  return <>
    <div className="page-heading">
      <div><h1>净流入观察</h1></div>
      <div className="actions">
        {(['day', 'week', 'month'] as const).map(value => (
          <button key={value} className={period === value ? 'primary' : ''} onClick={() => setPeriod(value)}>{PERIODS[value]}</button>
        ))}
      </div>
    </div>
    {overviewData && <section className="panel" style={{ marginBottom: 16 }}>
      <div className="market-grid">
        <div><span>{PERIODS[period]}全池净流入</span><strong className={tone(totalFlow)}>{yiText(totalFlow)} 亿元</strong><small>统计日 {overviewData.statistics_date}</small></div>
        <div><span>净申购分组数</span><strong>{overviewData.groups.filter(g => g.flow > 0).length} / {overviewData.groups.length}</strong><small>覆盖 {overviewData.coverage.available_count}/{overviewData.coverage.total_count} 只</small></div>
        <div><span>最大净流入组</span><strong>{overviewData.groups[0]?.group || '—'}</strong><small className="up">{yiText(overviewData.groups[0]?.flow)} 亿元</small></div>
        <div><span>最大净流出组</span><strong>{overviewData.groups[overviewData.groups.length - 1]?.group || '—'}</strong><small className="down">{yiText(overviewData.groups[overviewData.groups.length - 1]?.flow)} 亿元</small></div>
      </div>
    </section>}
    <section className="panel" style={{ marginBottom: 16 }}>
      <div className="panel-title"><h2>分组切换</h2><span className="muted">{data?.group_display || group} · {data?.members ?? '—'} 只成员{data?.index_name ? ` · 基准：${data.index_name}` : ' · 无基准指数'}</span></div>
      <div className="actions" style={{ flexWrap: 'wrap' }}>
        {GROUPS.map(name => (
          <button key={name} className={group === name ? 'primary' : ''} onClick={() => { setGroup(name); setSelectedDate(null); }}>{name}</button>
        ))}
      </div>
    </section>
    <ResourceStatus resource={chart} />
    {option && <section className="panel chart-panel" style={{ marginBottom: 16 }}>
      <div className="panel-title">
        <h2>{data?.index_name ? `${data.index_name}K线 × ${adjusted ? '复权' : '原始'}份额加总` : `组内份额加总（${adjusted ? '复权' : '原始'}）`}</h2>
        <div className="actions">
          <span className="muted">滚轮缩放 · 点击选日{data && data.events.length > 0 ? ` · ${data.events.length}个拆分/合并事件已标记` : ''}</span>
          <button className={adjusted ? 'primary' : ''} onClick={() => setAdjusted(true)}>复权份额</button>
          <button className={!adjusted ? 'primary' : ''} onClick={() => setAdjusted(false)}>原始份额</button>
        </div>
      </div>
      <ChartBody option={option} hasData onReady={bindChart} />
      <p className="muted" style={{ fontSize: 11 }}>{data?.notice}{data && data.events.length > 0 ? ' 复权=按拆分/合并比例统一记账单位（原始数据不变，见00本地数据库）。' : ''}</p>
    </section>}
    <ResourceStatus resource={table} />
    <section className="panel">
      <div className="panel-title">
        <h2>成员大表</h2>
        <div className="actions">
          <span className="muted">{table.data?.group_display || ''} · {table.data?.date || ''}</span>
          {selectedDate && <button onClick={() => setSelectedDate(null)}>回到最新日</button>}
          <button className={sortKey === 'flow' ? 'primary' : ''} onClick={() => setSortKey('flow')}>净流入排行</button>
          <button className={sortKey === 'premium' ? 'primary' : ''} onClick={() => setSortKey('premium')}>溢价率排行</button>
        </div>
      </div>
      {sorted.length ? <div className="table-wrap"><table>
        <thead><tr>
          <th>代码 / 名称</th><th>分组</th>
          <th style={{ cursor: 'pointer' }} onClick={() => setSortKey('flow')}>当日净流入（亿元）{sortKey === 'flow' ? ' ▾' : ''}</th>
          <th>收盘价</th><th>单位净值</th>
          <th style={{ cursor: 'pointer' }} onClick={() => setSortKey('premium')}>溢价率{sortKey === 'premium' ? ' ▾' : ''}</th>
          <th>信号</th>
        </tr></thead>
        <tbody>{sorted.map(row => <tr key={row.code}>
          <td><strong className="mono">{row.code}</strong><small>{row.name || '—'}</small></td>
          <td><small>{[row.asset_class, row.group].filter(Boolean).join(' · ')}</small></td>
          <td className={tone(row.flow)}><strong>{row.corporate_action ? <span className="warn-text">拆分/合并日</span> : yiText(row.flow)}</strong></td>
          <td>{row.close != null ? row.close.toFixed(3) : '—'}{row.close_date && <small>{row.close_date}</small>}</td>
          <td>{row.nav != null ? row.nav.toFixed(4) : '—'}</td>
          <td className={row.premium_pct != null && row.premium_pct > 3 ? 'down' : ''}>
            <strong>{row.premium_pct == null ? '—' : `${row.premium_pct >= 0 ? '+' : ''}${row.premium_pct.toFixed(2)}%`}</strong>
          </td>
          <td>{row.alert ? <Badge value="warn" /> : <Badge value="neutral" />}</td>
        </tr>)}</tbody>
      </table></div> : <Empty>暂无数据，请先采集份额与净值。</Empty>}
      {table.data && <p className="muted" style={{ fontSize: 11 }}>{table.data.notice}</p>}
    </section>
  </>;
}

/** 功能：直接渲染深度定制的ECharts（复用深色画布但接管全部样式）；输入：option；输出：图表面板。 */
function ChartBody({ option, hasData, onReady }: { option: EChartsOption; hasData: boolean; onReady?: (chart: ECharts) => void }) {
  // 复用 Chart 组件的容器生命周期，通过 onReady 额外挂点击与初始化钩子。
  return <Chart title="" option={{ ...option, title: undefined } as EChartsOption} hasData={hasData} description=""
    onReady={onReady} />;
}
