"""数据库浏览接口：直读本地库统计与原始记录，不做加工推导。"""
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request

from .routes import state

database_router = APIRouter(prefix="/api")
Code = Annotated[str, Query(pattern=r"^[0-9]{6}$")]


@database_router.get("/database/summary")
def database_summary(request: Request):
    """功能：展示本地数据库总体统计；输入：无；输出：各表计数、来源分布与逐标的覆盖。"""
    app_state = state(request)
    return {"mode": app_state.settings.mode,
            "database": "demo.sqlite" if app_state.settings.mode == "demo" else "live.sqlite",
            **app_state.repository.database_stats()}


@database_router.get("/database/records")
def database_records(request: Request, code: Code | None = None, start: date | None = None, end: date | None = None,
                     order: Literal["asc", "desc"] = "desc", limit: Annotated[int, Query(ge=1, le=500)] = 50,
                     offset: Annotated[int, Query(ge=0, le=100000)] = 0):
    """功能：分页浏览原始份额记录；输入：代码、日期、排序与分页；输出：原始记录与是否还有更多。"""
    if start is not None and end is not None and start > end:
        raise HTTPException(422, "start不能晚于end")
    app_state = state(request)
    # 多取一条探测是否还有下一页，不额外统计总数；desc为最新在前。
    items = app_state.repository.records("shares", code=code, start=start, end=end,
                                         limit=limit + 1, offset=offset, newest=order == "desc")
    has_more = len(items) > limit
    # 同日净值联查：一次批量取页内标的的净值，逐行附带展示。
    page = items[:limit]
    nav_map = {}
    if page:
        page_codes = sorted({item.code for item in page})
        days_min = min(item.trade_date for item in page)
        days_max = max(item.trade_date for item in page)
        for record in app_state.repository.records("navs", codes=page_codes, start=days_min, end=days_max, limit=10000):
            nav_map[(record.code, record.trade_date)] = record.nav
    payload = []
    for item in page:
        value = item.model_dump(mode="json")
        value["nav"] = nav_map.get((item.code, item.trade_date))
        payload.append(value)
    return {"items": payload, "has_more": has_more,
            "limit": limit, "offset": offset, "code": code, "order": order,
            "start": start.isoformat() if start else None, "end": end.isoformat() if end else None}
