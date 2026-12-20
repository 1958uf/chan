import { useEffect, useRef } from 'react';
import { init, type ECharts, type EChartsOption } from 'echarts';
import { download, Empty, useToast } from '../ui';

/** 功能：显示独立绘制的 ECharts 并导出 PNG；输入：标题、图形配置、是否有数据、实例就绪钩子；输出：图表面板。

    配置更新采用 setOption 合并而非销毁重建，保留缩放/平移等交互状态；
    hasData 切换或组件卸载时才真正释放实例。
 */
export function Chart({ title, option, hasData, description, onReady }: { title: string; option: EChartsOption; hasData: boolean; description?: string; onReady?: (chart: ECharts) => void }) {
  const container = useRef<HTMLDivElement>(null);
  const instance = useRef<ECharts | null>(null);
  const observer = useRef<ResizeObserver | null>(null);
  const notify = useToast();
  useEffect(() => {
    if (!hasData) {
      if (instance.current) { instance.current.dispose(); instance.current = null; }
      return;
    }
    if (!container.current) return;
    if (!instance.current) {
      const chart = init(container.current, undefined, { renderer: 'canvas' });
      instance.current = chart;
      const resize = () => { instance.current?.resize(); };
      observer.current = new ResizeObserver(resize);
      observer.current.observe(container.current);
      window.addEventListener('resize', resize);
      onReady?.(chart);
    }
    // 合并更新：保留dataZoom缩放与选中等交互状态；series数量变化按索引覆盖。
    instance.current.setOption({ backgroundColor: '#111b2c', textStyle: { color: '#a7b7d0', fontFamily: 'sans-serif' }, animation: false, ...option });
    // onReady 仅在实例首次创建时需要，语义为初始化钩子，不纳入依赖以免重复触发。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [option, hasData]);
  useEffect(() => () => {
    observer.current?.disconnect();
    window.removeEventListener('resize', () => { instance.current?.resize(); });
    instance.current?.dispose();
    instance.current = null;
  }, []);
  /** 功能：导出当前真实图表；输入：无；输出：PNG 下载或失败提示。 */
  const exportPNG = async () => {
    try {
      if (!instance.current) throw new Error('图表无数据，不能导出 PNG');
      const url = instance.current.getDataURL({ type: 'png', pixelRatio: 2, backgroundColor: '#111b2c' });
      const blob = await (await fetch(url)).blob(); download(blob, `ETF-${title}.png`);
      notify('PNG 图表已导出');
    } catch (error) { notify(error instanceof Error ? error.message : 'PNG 导出失败', 'error'); }
  };
  return <section className="panel chart-panel"><div className="panel-title"><h2>{title}</h2><button onClick={() => void exportPNG()} disabled={!hasData}>导出 PNG</button></div>{description && <p className="muted">{description}</p>}{hasData ? <div ref={container} className="chart" role="img" aria-label={title} /> : <Empty>当前范围没有可绘制数据；缺失不等于零。</Empty>}</section>;
}
