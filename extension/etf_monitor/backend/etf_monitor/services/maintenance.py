"""每周维护：目录同步、真实份额排名与观察池增量扩充，只追加不替换。

功能：距上次维护满7天的服务启动时自动执行——目录同步、候选组成员单日
快照、按组内最新份额排名；前3且不在池中的ETF自动追加启用并提交历史
回填，落选者停用并清理当日快照，库中永远只保留池内成员数据。
输入：TaskManager实例；输出：维护结果告警，全程不阻塞服务启动。
"""
import json
import time
from collections import defaultdict
from datetime import date, timedelta

MAINTENANCE_INTERVAL_DAYS = 7
TOP_N = 3
HISTORY_START = date(2022, 1, 1)
FINAL_STATES = ("completed", "partial", "failed", "timeout", "cancelled")

# 各组期望规模（用户确认的终极方案）：组内池成员不足目标数且新标的份额排进组内前目标数时才追加；已满组不追加，现有成员永不移除。
GROUP_TARGETS = {"上证50": 1, "沪深300": 4, "中证A500": 3, "中证500": 3, "中证1000": 3, "中证2000": 1,
                 "创业板": 3, "创业板50": 1, "科创50": 3, "科创100": 3,
                 "红利": 2, "红利低波": 3, "自由现金流": 2,
                 "恒生科技": 2, "恒生指数": 1, "恒生中国企业": 2, "纳指100": 2, "标普500": 2, "日经225": 2,
                 "黄金": 2}

# 组规则：(组名, 资产类别, 包含词, 前缀词, 排除词)——与首次圈选口径一致，简称与变体逐组排除。
GROUP_RULES = [
    ("上证50", "宽基", ("上证50",), ("50ETF",), ("科创",)),
    ("沪深300", "宽基", ("沪深300",), ("300ETF", "HS300", "华夏300"), ()),
    ("中证A500", "宽基", ("A500",), (), ()),
    ("中证500", "宽基", ("中证500",), ("500",), ("低波", "红利", "增", "成长", "价值", "现金")),
    ("中证1000", "宽基", ("中证1000",), ("1000",), ("增",)),
    ("中证2000", "宽基", ("中证2000",), (), ("增强",)),
    ("创业板", "宽基", ("创业板ETF",), (), ()),
    ("创业板50", "宽基", ("创业板50",), (), ()),
    ("科创50", "宽基", ("科创50", "科创板50"), (), ("100", "创业", "芯", "增", "指")),
    ("科创100", "宽基", ("科创100",), (), ("创业", "芯")),
    ("红利", "风格", ("红利",), (), ("低波", "增强", "港股", "央企", "国企", "主动", "智选", "质量", "100")),
    ("红利低波", "风格", ("红利低波", "低波红利"), (), ("港股",)),
    ("自由现金流", "风格", ("现金流",), (), ()),
    ("恒生科技", "跨境", ("恒生科技", "恒指科技"), (), ()),
    ("恒生指数", "跨境", ("恒生",), (), ("科技", "科T", "中国", "消费", "医药", "医疗", "央企", "国企", "互联网",
                                            "互联", "汽车", "香港", "大湾区", "50", "生物", "高股息", "港股", "新药", "XD", "红")),
    ("恒生中国企业", "跨境", ("H股", "恒生中国", "恒生国企"), (), ("互联网", "央企", "金融", "消费")),
    ("纳指100", "跨境", ("纳指",), (), ("科技", "生物")),
    ("标普500", "跨境", ("标普",), (), ("生物", "油气", "消费", "红利")),
    ("日经225", "跨境", ("日经",), (), ()),
    ("黄金", "商品", ("黄金",), (), ("股",)),
]


def classify_name(name):
    """功能：按既定规则给目录名称归组；输入：目录名称；输出：(组, 资产类别)或None。"""
    for group, asset, contains, starts, excludes in GROUP_RULES:
        if ((any(word in name for word in contains) or any(name.startswith(prefix) for prefix in starts))
                and not any(word in name for word in excludes)):
            return group, asset
    return None


def _wait_task(repository, identifier, timeout=300):
    """功能：轮询等待任务终态；输入：任务编号与超时秒数；输出：终态任务或空字典。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = repository.document("tasks", identifier)
        if task and task.get("status") in FINAL_STATES:
            return task
        time.sleep(2)
    return repository.document("tasks", identifier) or {}


def _delete_shares(repository, codes):
    """功能：清理落选者的当日快照与修订，库中只保留池内成员数据；输入：代码列表；输出：无。"""
    with repository.connection() as db:
        placeholders = ",".join("?" for _ in codes)
        db.execute(f"DELETE FROM records WHERE kind='shares' AND code IN ({placeholders})", list(codes))
        for code in codes:
            db.execute("DELETE FROM revisions WHERE kind='shares' AND business_key LIKE ?", (code + ":%",))


def _fill_listing_dates(repository, provider, etfs):
    """功能：为新成员补官方上市日期；输入：仓储、提供器与ETF列表；输出：无，失败不阻塞。"""
    try:
        from ..providers.catalogue import enrich_listing_dates
        for item in enrich_listing_dates(provider, etfs):
            if item.listed_on is None:
                continue
            with repository.connection() as db:
                row = db.execute("SELECT payload FROM catalogue WHERE code=?", (item.code,)).fetchone()
                if row is None:
                    continue
                payload = json.loads(row[0])
                payload["listed_on"] = item.listed_on.isoformat()
                db.execute("UPDATE catalogue SET payload=? WHERE code=?",
                           (json.dumps(payload, ensure_ascii=False), item.code))
    except Exception:
        return  # 上市日期缺失只影响核验展示，不阻塞维护流程。


def _jump_report(repository, latest, previous):
    """功能：检测池内成员相邻交易日份额异常跳变；输入：两个交易日；输出：跳变描述列表。"""
    rows = repository.records("shares", start=previous, end=latest, limit=10000)
    by_code = defaultdict(dict)
    for row in rows:
        by_code[row.code][row.trade_date] = row.shares
    jumps = []
    for code, values in sorted(by_code.items()):
        first, second = values.get(previous), values.get(latest)
        if first and second and first > 0 and (second / first >= 2 or second / first <= 0.5):
            jumps.append(f"{code}：{first / 1e8:.1f} → {second / 1e8:.1f} 亿份（疑似拆分/合并或大额申赎）")
    return jumps


def run_weekly_maintenance(task_manager):
    """功能：执行一次周维护全流程；输入：TaskManager；输出：维护报告告警，只追加不替换。"""
    repository, provider, clock = task_manager.repository, task_manager.provider, task_manager.clock
    today = clock().date()
    days = repository.calendar_days(end=today, limit=10)
    latest = days[-1] if days else today
    previous = days[-2] if len(days) >= 2 else latest
    notes = [f"统计日 {latest}"]

    # ① 目录同步（复用现有任务与保存逻辑）。
    catalogue_task = task_manager.submit("catalogue", start=latest, end=latest)
    finished = _wait_task(repository, catalogue_task["id"])
    if finished.get("status") not in ("completed", "partial"):
        raise RuntimeError(f"目录同步失败：{finished.get('message', '未知')}")
    notes.append("目录同步完成")

    # ② 目录成员按名称规则归组，圈出候选全集。
    candidates = {}
    for etf in repository.catalogue(limit=5000):
        hit = classify_name(etf.name or "")
        if hit:
            candidates[etf.code] = (etf, hit[0], hit[1])
    pool_before = {etf.code for etf in repository.catalogue(classification_status="confirmed", enabled=True, limit=5000)}
    newly_enabled = [code for code in candidates if code not in pool_before]
    for code in newly_enabled:
        _, group, asset = candidates[code]
        repository.classify_catalogue(code, group=group, asset_class=asset, enabled=True)

    # ③ 单日快照：一次请求覆盖全部候选与池内成员的真实份额。
    snapshot_task = task_manager.submit("shares", start=latest, end=latest)
    _wait_task(repository, snapshot_task["id"])

    # ④ 按组内最新份额排名：仅当组内池成员不足目标数且新标的排进前目标数时追加，已满组不追加。
    by_group = defaultdict(list)
    for record in repository.records("shares", start=latest, end=latest, limit=10000):
        if record.code in candidates and record.quality in ("valid", "demo"):
            by_group[candidates[record.code][1]].append((record.shares, record.code, candidates[record.code][0].name))
    pool_count = defaultdict(int)
    for code in pool_before:
        if code in candidates:
            pool_count[candidates[code][1]] += 1
    appended = []
    for group, items in by_group.items():
        target = GROUP_TARGETS.get(group, TOP_N)
        if pool_count[group] >= target:
            continue
        items.sort(reverse=True)
        for rank, (shares, code, name) in enumerate(items[:target], 1):
            if code not in pool_before:
                appended.append((code, name, group, shares, rank))
    appended_codes = {item[0] for item in appended}

    # ⑤ 落选者停用并清理当日快照，库中只保留池内成员。
    losers = [code for code in newly_enabled if code not in appended_codes]
    for code in losers:
        _, group, asset = candidates[code]
        repository.classify_catalogue(code, group=group, asset_class=asset, enabled=False)
    if losers:
        _delete_shares(repository, losers)

    # ⑥ 追加成员：补上市日期并自动提交历史回填。
    if appended:
        _fill_listing_dates(repository, provider, [candidates[code][0] for code in appended_codes])
        task_manager.submit("shares_history", start=HISTORY_START)
    # ⑥b 净值滚动更新：最近7日窗口（含双源交叉校验），保障净流入数据连续。
    try:
        nav_task = task_manager.submit("navs", start=latest - timedelta(days=6), end=latest)
        notes.append(f"净值滚动任务已提交（{nav_task['id'][:8]}）")
    except Exception as exc:
        notes.append(f"净值滚动任务提交失败：{str(exc)[:80]}")

    # ⑦ 汇总报告：追加明细、跳变预警与快照概况。
    jumps = _jump_report(repository, latest, previous)
    lines = [f"周维护完成（{latest}）：目录同步成功，快照 {sum(len(v) for v in by_group.values())} 只。"]
    if appended:
        detail = "；".join(f"{code} {name}→{group}组第{rank}名（{shares / 1e8:.0f}亿份）" for code, name, group, shares, rank in appended)
        lines.append(f"自动追加 {len(appended)} 只（只增不减，已提交历史回填）：{detail}")
    else:
        lines.append("各组前3无变化，未追加新成员。")
    if losers:
        lines.append(f"落选候选 {len(losers)} 只已停用并清理当日快照。")
    if jumps:
        lines.append("份额异常跳变待核验：" + "；".join(jumps))
    task_manager.alert("", "weekly_maintenance", "warning" if appended or jumps else "info",
                       "每周维护报告", " ".join(line for line in lines if line))
    return " ".join(notes + lines)
