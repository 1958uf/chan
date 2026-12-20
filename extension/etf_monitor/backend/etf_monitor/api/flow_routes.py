"""净流入看盘接口：主副图全量序列、联动大表与总览，缺失不伪造。"""
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request

from .routes import date_range, state

flow_router = APIRouter(prefix="/api")
Period = Literal["day", "week", "month"]
Group = Annotated[str, Query(min_length=1, max_length=40)]
CHART_START = date(2022, 1, 1)


def flow_pool(app_state, *, asset_class=None, group=None):
    """功能：取已确认且启用的观察池成员；输入：分类筛选；输出：ETF列表。"""
    return app_state.repository.catalogue(classification_status="confirmed", enabled=True,
                                          asset_class=asset_class, group=group, limit=5000)


def resolve_group(app_state, group):
    """功能：解析图表分组为成员与展示名；输入：组名或全部宽基；输出：(成员, 展示名)。"""
    if group == "全部宽基":
        return flow_pool(app_state, asset_class="宽基"), "全部宽基（25只宽基ETF）"
    etfs = flow_pool(app_state, group=group)
    if not etfs:
        raise HTTPException(404, f"分组 {group} 不在观察池中")
    return etfs, group


def load_window(app_state, etfs, start, end):
    """功能：有界分页加载组内份额与净值；输入：成员及区间；输出：两类记录。"""
    repository = app_state.repository
    codes = [item.code for item in etfs]
    shares, navs, offset = [], [], 0
    while codes:
        batch = repository.records("shares", codes=codes, start=start, end=end, limit=10000, offset=offset)
        shares.extend(batch)
        if len(batch) < 10000:
            break
        offset += 10000
    offset = 0
    while codes:
        batch = repository.records("navs", codes=codes, start=start, end=end, limit=10000, offset=offset)
        navs.extend(batch)
        if len(batch) < 10000:
            break
        offset += 10000
    return shares, navs


@flow_router.get("/flow/overview")
def flow_overview(request: Request, as_of: date | None = None, period: Period = "day"):
    """功能：净流入总览四卡片；输入：截止日与周期；输出：聚合看板。"""
    from ..analysis.flow import flow_overview as compute
    app_state = state(request)
    day = as_of or app_state.clock().date()
    date_range(day - timedelta(days=65), day, app_state.clock().date())
    etfs = flow_pool(app_state)
    shares, navs = load_window(app_state, etfs, day - timedelta(days=65), day)
    calendar = app_state.repository.calendar_days(start=day - timedelta(days=65), end=day, limit=10000)
    result = compute(etfs, shares, navs, calendar, day, period=period)
    result.update(as_of=str(day), mode=app_state.settings.mode,
                  notice="净流入=日终份额变化×同日单位净值；同日净值缺失（如跨境T-1）的标的当日不计入。")
    return result


@flow_router.get("/flow/chart")
def flow_chart(request: Request, group: Group = "全部宽基",
               start: date | None = None, end: date | None = None):
    """功能：看盘主副图全量序列；输入：分组与区间；输出：指数/份额/净流入/累计/极端日。"""
    from ..analysis.flow import chart_series
    from ..providers.indexes import index_entry
    app_state = state(request)
    right = end or app_state.clock().date()
    left = start or CHART_START
    date_range(left, right, app_state.clock().date())
    if (right - left).days > 2200:
        raise HTTPException(422, "图表区间超过2200天上限")
    etfs, display = resolve_group(app_state, group)
    shares, navs = load_window(app_state, etfs, left - timedelta(days=10), right)
    calendar = app_state.repository.calendar_days(start=left - timedelta(days=10), end=right, limit=10000)
    index_records, index_name = [], None
    entry = index_entry(group)
    if entry is not None:
        index_records = app_state.repository.records("index", group, start=left, end=right, limit=10000)
        index_name = entry[2]
    result = chart_series(etfs, shares, navs, index_records, calendar, left, right)
    result.update(group=group, group_display=display, index_name=index_name, members=len(etfs),
                  mode=app_state.settings.mode,
                  notice="净流入=份额变化×同日净值，缺失日断线不补；份额加总随成员上市自然增加。")
    return result


@flow_router.get("/flow/table")
def flow_table(request: Request, group: Group = "全部宽基", day: date | None = None):
    """功能：某交易日组内成员联动大表；输入：分组与目标日；输出：净流入与折溢价行。

    默认取日历内不晚于今天的最近交易日（非交易日不显示空表）。
    """
    from ..analysis.flow import table_rows
    app_state = state(request)
    today = app_state.clock().date()
    known_days = app_state.repository.calendar_days(end=today, limit=10)
    target = day or (known_days[-1] if known_days else today)
    date_range(target - timedelta(days=10), target, today)
    etfs, display = resolve_group(app_state, group)
    since = target - timedelta(days=20)
    shares, navs = load_window(app_state, etfs, since, target)
    calendar = app_state.repository.calendar_days(start=since, end=target, limit=10000)
    bars = []
    for etf in etfs:
        bars.extend(app_state.repository.records("bars", etf.code, start=since, end=target, limit=30, newest=True))
    rows = table_rows(etfs, shares, navs, bars, calendar, target)
    return {"group": group, "group_display": display, "date": target.isoformat(),
            "items": rows, "total": len(rows), "mode": app_state.settings.mode,
            "notice": "净流入与净值为目标日数据；收盘价为不晚于目标日的最新日线。溢价≥5%高亮为QDII额度信号。"}
