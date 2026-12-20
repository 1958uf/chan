"""净流入与溢价分析：份额变化乘同日净值的纯函数聚合，不伪造缺失。

功能：基于交易所日终份额与基金公司单位净值，逐日计算标的/分组/全池的
估算净流入（亿元口径在调用方换算），以及跨境标的折溢价（收盘价÷单位净值−1）。
同日净值缺失的标的当日不计入聚合（缺失计数另列），不前向填充、不补零。
输入：ETF目录、份额记录、净值记录、日线收盘价、真实交易日历；输出：契约字典。
"""
from bisect import bisect_left
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Iterable

GOOD = {"valid", "demo"}


def _get(value, key, default=None):
    """功能：兼容模型和字典；输入：记录、字段、默认值；输出：字段值。"""
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def _day(value) -> date:
    """功能：规范日期；输入：date或ISO文本；输出：date。"""
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def _index(records: Iterable) -> dict:
    """功能：建(代码,日期)索引并标冲突；输入：份额或净值记录；输出：索引。"""
    result = {}
    for record in records:
        key = (_get(record, "code"), _day(_get(record, "trade_date")))
        value, quality = _get(record, "shares"), _get(record, "nav")
        entry = result.get(key)
        if entry is not None and entry != (value if value is not None else quality):
            result[key] = None  # 同日冲突标记为不可用。
            continue
        result[key] = value if value is not None else quality
    return result


def _calendar(calendar: Iterable, end: date) -> list[date]:
    """功能：排序去重截止日前的交易日；输入：日历；输出：交易日列表。"""
    return sorted({_day(day) for day in calendar if _day(day) <= end})


def _flow_series(etfs, shares_index, nav_index, days, start, end):
    """功能：逐交易日计算标的级净流入；输入：索引与区间；输出：按日聚合行。"""
    codes = [etf.code for etf in etfs]
    rows = []
    for position in range(1, len(days)):
        today = days[position]
        if not start <= today <= end:
            continue
        yesterday = days[position - 1]
        flows, missing = [], 0
        for code in codes:
            shares_now, shares_prev = shares_index.get((code, today)), shares_index.get((code, yesterday))
            nav = nav_index.get((code, today))
            if shares_now is None or shares_prev is None or nav is None:
                missing += 1  # 同日净值缺失（含跨境T-1未出）或份额缺失，当日不计入。
                continue
            flows.append((shares_now - shares_prev) * nav)
        rows.append({"date": today.isoformat(), "flow": sum(flows) if flows else None,
                     "partial": 0 < missing < len(codes), "missing": missing, "total": len(codes),
                     "complete": missing == 0})
    return rows


def flow_history(etfs, share_records, nav_records, calendar, start, end) -> list[dict]:
    """功能：全池逐日净流入序列；输入：目录、份额、净值、日历、区间；输出：日期行。

    flow 单位为元（份额份×净值元/份），前端换算亿元展示；complete=False 的日子
    表示部分标的缺同日净值（跨境T-1等），聚合值仅代表已覆盖标的，不冒充全池。
    """
    start, end = _day(start), _day(end)
    if start > end:
        raise ValueError("start不能晚于end")
    days = _calendar(calendar, end)
    rows = _flow_series(etfs, _index(share_records), _index(nav_records), days, start, end)
    # 周期滚动（5/20交易日）仅对完整日累计，出现缺失即None不补。
    for length in (5, 20):
        key = f"flow_{length}d"
        for position in range(len(rows)):
            window = rows[max(0, position - length + 1):position + 1]
            if len(window) == length and all(item["complete"] for item in window):
                rows[position][key] = sum(item["flow"] for item in window)
            else:
                rows[position][key] = None
    return rows


def flow_overview(etfs, share_records, nav_records, calendar, as_of, period="day") -> dict:
    """功能：净流入总览与分组排行；输入：目录、份额、净值、日历、截止日；输出：聚合契约。"""
    if period not in {"day", "week", "month"}:
        raise ValueError("period只能day/week/month")
    as_of = _day(as_of)
    days = _calendar(calendar, as_of)
    target = days[-1] if days else None
    if target is None:
        return {"as_of": as_of.isoformat(), "period": period, "items": [], "groups": [],
                "coverage": {"total_count": 0}, "notice": "交易日历为空，无法计算净流入。"}
    boundary = target if period == "day" else (target - timedelta(days=target.weekday())
                                               if period == "week" else target.replace(day=1))
    baseline = None
    index = bisect_left(days, boundary)
    if index > 0:
        baseline = days[index - 1]
    else:
        baseline = None
    shares_index, nav_index = _index(share_records), _index(nav_records)
    baseline = baseline or (days[0] if days else None)
    # 单标的与分组聚合。
    items, groups = [], defaultdict(lambda: {"flow": 0.0, "available": 0, "missing": 0})
    for etf in etfs:
        shares_now = shares_index.get((etf.code, target))
        shares_prev = shares_index.get((etf.code, baseline)) if baseline else None
        nav = nav_index.get((etf.code, target))
        flow = (shares_now - shares_prev) * nav if shares_now is not None and shares_prev is not None and nav is not None else None
        group_key = (_get(etf, "asset_class", "宽基"), _get(etf, "group"))
        bucket = groups[group_key]
        if flow is None:
            bucket["missing"] += 1
        else:
            bucket["flow"] += flow
            bucket["available"] += 1
        items.append({"code": etf.code, "name": _get(etf, "name"), "group": _get(etf, "group"),
                      "asset_class": _get(etf, "asset_class", "宽基"), "flow": flow,
                      "nav": nav, "trade_date": target.isoformat()})
    return {"as_of": as_of.isoformat(), "period": period, "statistics_date": target.isoformat(),
            "baseline_date": baseline.isoformat() if baseline else None,
            "items": sorted(items, key=lambda item: -(item["flow"] or 0)),
            "groups": [{"asset_class": key[0], "group": key[1], **value}
                       for key, value in sorted(groups.items(), key=lambda kv: -kv[1]["flow"])],
            "coverage": {"total_count": len(items),
                         "available_count": sum(1 for item in items if item["flow"] is not None)}}


def corporate_actions(etfs, share_records, nav_records, calendar, start, end):
    """功能：检测份额拆分/合并事件；输入：成员与份额净值记录；输出：事件列表。

    判定规则：相邻交易日份额跳变≥1.8倍或≤0.55，且净值反向等比跳变使规模守恒
    （|份额比×净值比−1|≤5%）——真实巨额申赎时净值连续，不会误判。原始数据
    不变，事件仅作为展示层复权与净流入剔除的显式依据。
    """
    shares_index, nav_index = _index(share_records), _index(nav_records)
    days = _calendar(calendar, _day(end))
    by_code = defaultdict(dict)
    for (code, day), value in shares_index.items():
        if value is not None:
            by_code[code][day] = value
    names = {etf.code: (_get(etf, "name") or etf.code) for etf in etfs}
    events = []
    for code, series in by_code.items():
        ordered = sorted(series)
        for position in range(1, len(ordered)):
            previous, today = ordered[position - 1], ordered[position]
            if not _day(start) <= today <= _day(end):
                continue
            base, now = series[previous], series[today]
            nav_prev, nav_now = nav_index.get((code, previous)), nav_index.get((code, today))
            if not base or not now or not nav_prev or not nav_now:
                continue
            ratio = now / base
            if 0.55 < ratio < 1.8:
                continue
            if abs(ratio * (nav_now / nav_prev) - 1) <= 0.05:
                events.append({"code": code, "name": names.get(code, code), "date": today.isoformat(),
                               "ratio": round(ratio, 4), "kind": "份额合并" if ratio < 1 else "份额拆分"})
    return events


def _adjusted_shares(shares_index, codes, day, events_by_code):
    """功能：取成员复权份额；输入：原始份额、事件映射与日期；输出：复权后的份额。

    事件日之后（含当日）为当前记账单位；事件日之前的原始份额乘以事件比例，
    使全部历史统一到当前单位——仅展示层变换，原始值不落库。
    """
    total = 0.0
    for code in codes:
        value = shares_index.get((code, day))
        if value is None:
            continue
        for event_day, ratio in events_by_code.get(code, []):
            if day < event_day:
                value *= ratio
        total += value
    return total


def chart_series(etfs, share_records, nav_records, index_records, calendar, start, end, extreme_multiple=3.0):
    """功能：看盘主副图全量序列；输入：组内ETF、份额、净值、指数、日历与区间；输出：契约字典。

    份额加总默认按企业行动（拆分/合并）向后复权，曲线连续无跳空；raw_shares
    保留原始口径供切换。净流入为份额变化×同日净值，事件日该成员当日不计入；
    累计净流入自首个有效日起滚雪球；极端日为|净流入|≥全期日均绝对值倍数。
    """
    start, end = _day(start), _day(end)
    days = _calendar(calendar, end)
    shares_index, nav_index = _index(share_records), _index(nav_records)
    events = corporate_actions(etfs, share_records, nav_records, calendar, start, end)
    events_by_code = defaultdict(list)
    for event in events:
        events_by_code[event["code"]].append((_day(event["date"]), event["ratio"]))
    event_days = {(event["code"], event["date"]) for event in events}
    index_by_day, index_ohlc = {}, []
    for record in index_records:
        day = _day(_get(record, "trade_date"))
        if start <= day <= end:
            close = _get(record, "close")
            index_by_day[day] = close
            open_, high, low = _get(record, "open"), _get(record, "high"), _get(record, "low")
            index_ohlc.append([open_ if open_ is not None else close, close,
                               low if low is not None else close, high if high is not None else close])
    codes = [etf.code for etf in etfs]
    dates, shares_series, raw_series, flow_series, cumulative = [], [], [], [], []
    running = 0.0
    valid_flows = []
    for position, today in enumerate(days):
        if not start <= today <= end:
            continue
        dates.append(today.isoformat())
        shares_series.append(_adjusted_shares(shares_index, codes, today, events_by_code) or None)
        raw_series.append(sum(value for key, value in ((code, shares_index.get((code, today))) for code in codes) if value is not None) or None)
        flow, missing, actions = None, 0, 0
        if position > 0:
            yesterday = days[position - 1]
            total, counted = 0.0, 0
            for code in codes:
                now, prev, nav = shares_index.get((code, today)), shares_index.get((code, yesterday)), nav_index.get((code, today))
                if (code, today.isoformat()) in event_days:
                    actions += 1  # 事件日份额单位变化，当日净流入不可比，不计入。
                    continue
                if now is None or prev is None or nav is None:
                    missing += 1
                    continue
                total += (now - prev) * nav
                counted += 1
            flow = total if counted else None
        flow_series.append({"flow": flow, "missing": missing, "actions": actions})
        if flow is not None:
            valid_flows.append(abs(flow))
            running += flow
        cumulative.append(running if valid_flows else None)
    threshold = (sum(valid_flows) / len(valid_flows) * extreme_multiple) if valid_flows else None
    extremes = [dates[position] for position, item in enumerate(flow_series)
                if item["flow"] is not None and threshold is not None and abs(item["flow"]) >= threshold]
    return {"dates": dates,
            "index": [index_by_day.get(_day(day)) for day in days if start <= _day(day) <= end],
            "index_ohlc": index_ohlc,
            "shares": shares_series, "raw_shares": raw_series,
            "flow": [item["flow"] for item in flow_series],
            "missing": [item["missing"] for item in flow_series],
            "actions": [item["actions"] for item in flow_series],
            "cumulative": cumulative, "extremes": extremes, "events": events}


def table_rows(etfs, share_records, nav_records, bar_records, calendar, target):
    """功能：某交易日组内成员看盘大表；输入：记录集与目标日；输出：行列表。

    净流入=目标日与前交易日份额差×目标日净值；收盘价与净值取目标日或此前
    最新值计算折溢价；任一缺失保留None不猜测。
    """
    target = _day(target)
    days = _calendar(calendar, target)
    if not days or days[-1] != target:
        days = days + [target]
    previous = None
    for position, day in enumerate(days):
        if day == target and position > 0:
            previous = days[position - 1]
    shares_index, nav_index = _index(share_records), _index(nav_records)
    events = corporate_actions(etfs, share_records, nav_records, calendar, target, target)
    event_days = {(event["code"], event["date"]) for event in events}
    bar_latest = {}
    for record in bar_records:
        code, stamp = _get(record, "code"), _get(record, "time")
        day = stamp.date() if isinstance(stamp, datetime) else _day(stamp)
        close = _get(record, "close")
        if close and day <= target and (code not in bar_latest or day > bar_latest[code][0]):
            bar_latest[code] = (day, close)
    rows = []
    for etf in etfs:
        now, prev = shares_index.get((etf.code, target)), (shares_index.get((etf.code, previous)) if previous else None)
        nav = nav_index.get((etf.code, target))
        action = (etf.code, target.isoformat()) in event_days
        flow = (now - prev) * nav if now is not None and prev is not None and nav is not None and not action else None
        premium = None
        close = bar_latest.get(etf.code)
        if close and nav:
            premium = (close[1] / nav - 1) * 100
        rows.append({"code": etf.code, "name": _get(etf, "name"), "group": _get(etf, "group"),
                     "asset_class": _get(etf, "asset_class", "宽基"), "flow": flow, "nav": nav,
                     "corporate_action": action,
                     "close": close[1] if close else None, "close_date": close[0].isoformat() if close else None,
                     "premium_pct": premium, "alert": premium is not None and premium >= 5,
                     "trade_date": target.isoformat()})
    return sorted(rows, key=lambda row: -(row["flow"] or 0))


def premium_list(etfs, nav_records, bar_records, as_of) -> list[dict]:
    """功能：跨境标的折溢价；输入：目录、净值、日线、截止日；输出：溢价行列表。

    溢价=最新收盘价÷当日单位净值−1；任一缺失则该标的不计（不猜价格）。
    """
    as_of = _day(as_of)
    nav_latest, bar_latest = {}, {}
    for record in nav_records:
        key = _get(record, "code")
        day = _day(_get(record, "trade_date"))
        if key not in nav_latest or day > nav_latest[key][0]:
            nav_latest[key] = (day, _get(record, "nav"))
    for record in bar_records:
        key = _get(record, "code")
        stamp = _get(record, "time")
        day = stamp.date() if isinstance(stamp, datetime) else _day(stamp)
        close = _get(record, "close")
        if close and (key not in bar_latest or day > bar_latest[key][0]):
            bar_latest[key] = (day, close)
    result = []
    for etf in etfs:
        nav, close = nav_latest.get(etf.code), bar_latest.get(etf.code)
        if not nav or not close or nav[1] is None:
            continue
        premium = (close[1] / nav[1] - 1) * 100
        result.append({"code": etf.code, "name": _get(etf, "name"), "group": _get(etf, "group"),
                       "asset_class": _get(etf, "asset_class", "宽基"), "close": close[1], "close_date": close[0].isoformat(),
                       "nav": nav[1], "nav_date": nav[0].isoformat(), "premium_pct": premium,
                       "alert": premium >= 5})
    return sorted(result, key=lambda item: -item["premium_pct"])
