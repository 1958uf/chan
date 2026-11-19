"""生猪周期——判断规则库（hog/rules.py，Layer 1/2/3）。

功能：基于落库数据计算单指标信号（Layer 1）、推断周期阶段（Layer 2）、
      输出结构修正与失效条件（Layer 3）。全部为纯函数：同样的输入必然得到
      同样的结论——阶段判定由代码算出，AI（SKILL 层）只解释、不判断。
设计原则：
        - 必要条件不满足 → 输出"不确定/过渡期"，宁缺毋滥
        - 每个结论必须附带：置信度、依据、失效条件、反方证据
        - 阈值全部注明来源（《周期性行业全景投资观察手册》3.1 节 / 发改委 2021 预案 /
          农业农村部正常保有量口径），参数变更需在此登记
依赖：common.data_quality（仅用其纯函数），无数据库/网络依赖，便于回测。
"""
from typing import List, Optional

# ============================== 阈值与参数登记（Layer 3 附表） ==============================
# 所有阈值集中在此，注明来源；调整时必须更新来源注释，禁止在函数内散落魔法数字
THRESHOLDS = {
    # 猪粮比预警分级（来源：国家发改委等五部门《完善政府猪肉储备调节机制 做好猪肉市场
    # 保供稳价工作预案》（2021）及北京市实施文件 fgw.beijing.gov.cn 2021 年转发件，已联网核实）
    "ratio_level1": 5.0,        # 低于 5:1 → 过度下跌一级预警（启动收储）= 底部区域信号
    "ratio_level1_weeks": 3,    # 连续 3 周处于 5:1~6:1 → 二级预警（视情收储）
    "ratio_warning_down": 6.0,  # 低于 6:1 → 过度下跌三级预警；历史上常被视作盈亏平衡参考，
                                # 但预案明确"盈亏平衡点随养殖成本动态调整"（近年分析师口径约 7:1，非官方定值）
    "ratio_warning_up": 9.0,    # 高于 9:1 → 过度上涨三级预警（有抛储压力）
    "ratio_level1_up": 12.0,    # 高于 12:1 → 过度上涨一级预警 = 顶部区域信号
    # 能繁母猪（来源：农业农村部；正常保有量口径动态调整：4100 → 3900（2024）→ 3750（2026），
    # 3750 来自全国畜牧总站 2026Q3 官方文章 nahs.org.cn/jcyj/jcgz/202610/t20261020_475092.htm，已联网核实）
    "sow_baseline": 3750.0,     # 万头，参数需随官方口径更新
    "sow_down_confirm": 3,      # 连续 N 个月环比下降 = 去化确认（来源：手册 3.1）
    "sow_up_confirm": 3,        # 连续 N 个月环比上升 = 补栏确认
    # 传导时滞（来源：手册 3.1 领先约 10 个月；发布滞后为经验值）
    "lead_months": 10,          # 能繁变化 → 生猪供给变化的领先期
    "release_lag_months": 1.5,  # 能繁月度数据的发布滞后（提醒：左侧信号实际领先约 8.5~9 个月）
    # 数据新鲜度上限（天）：超期降级，两倍超期禁用
    "fresh_sow": 75,            # 能繁月度：发布滞后 1~1.5 月 + 容忍
    "fresh_ratio": 21,          # 猪粮比周频
    "fresh_daily": 14,          # 日频价格
    "fresh_quarter": 130,       # 季度数据
    # 环比跳变异常阈值（%）：月度指标（能繁月环比正常波动 ±2% 内）
    "sow_jump_pct": 5.0,
}

# ============================== 结构性修正声明（Layer 3） ==============================
STRUCTURAL_NOTES = [
    ("数据滞后", f"能繁母猪月度数据发布滞后约 {THRESHOLDS['release_lag_months']} 个月，"
              f"{THRESHOLDS['lead_months']} 个月领先期从数据月份起算，"
              "实际操作中的有效领先仅约 8.5~9 个月——左侧布局时差必须计入"),
    ("规模化修正", "手册规律形成于散户主导时代（规模化率<50%）；当前规模化率超 65%，"
               "能繁去化节奏变浅变慢（上轮 2021-2024 周期去化仅约 9% 即反转，但价格弹性显著弱于历史），"
               "散户时代'深度去化见大底'的经验需打折使用，去化深度阈值应持续用新周期数据校验"),
    ("政策平滑", "收储/抛储改变价格节奏但不改变产能-价格传导方向；预警线附近价格波动被政策压缩，"
              "左侧信号的兑现时间可能被拉长"),
    ("外生冲击", "非洲猪瘟等疫病会打断传导（扑杀导致被动去化，能繁数据短期失真），"
              "出现疫病事件时应下调全部周期判定的置信度"),
    ("利润代理", "单头养殖利润无免费权威接口（涌益/博亚和讯为付费数据），"
              "本规则以猪粮比作为官方利润代理指标，禁止推算或编造具体利润数字"),
    ("保有量口径", "能繁母猪正常保有量由农业农村部动态调整（4100 → 3900（2024）→ 3750（2026）），"
               "vs_baseline 的计算以最新口径 3750 为准；引用历史分位时应注意基线变更的影响"),
    ("盈亏平衡口径", "6:1 为预案过度下跌三级预警线，历史上常被视作盈亏平衡参考，但预案原文明确"
                 "'对相关预警指标，综合考虑生猪养殖成本变化和盈亏平衡点进行动态调整'——"
                 "近年饲料与完全成本上行后，市场普遍以约 7:1 为盈亏平衡参考（分析师口径，非官方定值）；"
                 "成本高企年份 5~6:1 区间也可能已属深度亏损，判定亏损程度时应结合成本侧数据"),
]

# 手册四阶段的标准时长（来源：手册 3.1 节）
STAGE_DURATIONS = {
    "萧条/亏损磨底期": "12-18个月", "复苏/产能出清期": "6-9个月",
    "繁荣/景气上行期": "9-12个月", "衰退/见顶回落期": "6-9个月",
}


# ============================== 工具函数 ==============================

def _ma(series: List[dict], n: int) -> Optional[float]:
    """取序列最后 n 期的简单均值。
    输入：series - [{'date','value'}] 升序；n - 均值窗口
    输出：均值；数据不足 n 期时返回 None
    """
    vals = [r["value"] for r in series[-n:]]
    return sum(vals) / len(vals) if len(vals) == n else None


def _monthly_points(series: List[dict], max_gap_days: int = 45) -> List[dict]:
    """从混合频率序列中筛出"近似月度"的连续点（间隔 ≤ max_gap_days）。
    说明：能繁序列混有年度/季度/月度点，环比计算只能用月度间隔的点，
          避免把"季度差"当成"月环比"
    """
    pts = []
    for i, r in enumerate(series):
        if i == 0:
            continue
        from datetime import datetime
        d0 = datetime.strptime(series[i - 1]["date"], "%Y-%m-%d").date()
        d1 = datetime.strptime(r["date"], "%Y-%m-%d").date()
        if 0 < (d1 - d0).days <= max_gap_days:
            if not pts:
                pts.append(series[i - 1])
            pts.append(r)
    return pts


def _quarterly_points(series: List[dict], min_gap_days: int = 60, max_gap_days: int = 100) -> List[dict]:
    """从混合频率序列中筛出"近似季度"的连续点（间隔 60~100 天）。
    说明：月度监测数据断供时（如玄田源），官方季度数据（统计局/全国畜牧总站）
          是能繁母猪的法定基准，用季度环比替代月度环比判断去化趋势
    """
    from datetime import datetime
    pts = []
    for i, r in enumerate(series):
        if i == 0:
            continue
        d0 = datetime.strptime(series[i - 1]["date"], "%Y-%m-%d").date()
        d1 = datetime.strptime(r["date"], "%Y-%m-%d").date()
        if min_gap_days <= (d1 - d0).days <= max_gap_days:
            if not pts:
                pts.append(series[i - 1])
            pts.append(r)
    return pts


def _tail_run(moms: List[float]) -> dict:
    """统计环比序列尾部连续同号段（连续下降/上升月数）。"""
    down = up = 0
    for m in reversed(moms):
        if m < 0 and up == 0:
            down += 1
        elif m > 0 and down == 0:
            up += 1
        else:
            break
    return {"down": down, "up": up}


def _trend_by_ma(series: List[dict]) -> str:
    """用 20 期 vs 60 期均线判趋势（日频指标通用）。
    输出：'上行' / '下行' / '走平' / '数据不足'
    """
    ma20, ma60 = _ma(series, 20), _ma(series, 60)
    if ma20 is None or ma60 is None or not series:
        return "数据不足"
    latest = series[-1]["value"]
    if ma20 > ma60 * 1.01 and latest >= ma60:
        return "上行"
    if ma20 < ma60 * 0.99 and latest <= ma60:
        return "下行"
    return "走平"


# ============================== Layer 1：单指标信号 ==============================

def compute_signals(data: dict, today=None, allow_stale_sow: bool = False) -> dict:
    """从落库序列计算全部单指标信号。
    输入：data - {指标键: [{'date','value'}] 升序}（由 analyze.py 从 hog.db 读出）
          today - 参考今日（回测时可指定历史日期）
          allow_stale_sow - 豁免能繁数据过期（True 时过期仍可用，但置信度强制封顶"低"，
                            并在信号中标记 waived；默认 False 即严格拒绝）
    输出：信号字典（每个指标含最新值/趋势/区间位置/新鲜度），全部带日期，禁止推断值
    """
    from common.data_quality import freshness, jump_anomalies, cross_check

    sig = {}

    # --- 能繁母猪（最核心领先指标） ---
    sow = data.get("sow_inventory", [])
    if sow:
        latest = sow[-1]
        base = THRESHOLDS["sow_baseline"]
        vs_base = (latest["value"] - base) / base * 100
        pts = _monthly_points(sow)
        moms = []
        for i in range(1, len(pts)):
            prev = pts[i - 1]["value"]
            if prev:
                moms.append((pts[i]["value"] - prev) / prev * 100)
        run = _tail_run(moms)
        # 环比跳变异常检测（月度指标正常波动 ±2%，超 ±5% 需复核）
        anomalies = jump_anomalies(pts, THRESHOLDS["sow_jump_pct"])
        # 季度回退：月度点不足时用官方季度数据判断（连续>=2个季度环比下降）
        qpts = _quarterly_points(sow)
        qmoms = []
        for i in range(1, len(qpts)):
            prev = qpts[i - 1]["value"]
            if prev:
                qmoms.append((qpts[i]["value"] - prev) / prev * 100)
        qrun = _tail_run(qmoms)
        # 月度链与季度链哪个数据点更新，趋势以哪个为准（防止旧月度数据遮蔽新官方季度数据）
        monthly_newer = bool(pts) and (not qpts or pts[-1]["date"] >= qpts[-1]["date"])
        if monthly_newer and run["down"] >= THRESHOLDS["sow_down_confirm"]:
            trend = "去化中"
        elif monthly_newer and run["up"] >= THRESHOLDS["sow_up_confirm"]:
            trend = "补栏中"
        elif not monthly_newer and qrun["down"] >= 2:
            trend = "去化中（季度确认）"   # 官方季度数据更新时以季度链为准
        elif not monthly_newer and qrun["up"] >= 2:
            trend = "补栏中（季度确认）"
        elif len(moms) >= 2 or len(qmoms) >= 2:
            trend = "震荡"
        else:
            trend = "数据不足"
        fr = freshness(latest["date"], THRESHOLDS["fresh_sow"], today)
        waived = False
        if fr["level"] == "expired" and allow_stale_sow:
            # 豁免模式：过期仍可用，但降级为 stale 并标记，置信度将在 Layer 2 被封顶
            fr = dict(fr, level="stale")
            waived = True
        sig["sow"] = {
            "latest": latest, "mom_tail": run,
            "qom_tail": qrun, "trend": trend,
            "vs_baseline_pct": round(vs_base, 1),
            "baseline": base, "monthly_points": len(pts),
            "anomalies": anomalies,
            "freshness": fr, "waived": waived,
            "yoy_pct": None,  # 同比需上年同月数据，当前月度历史不足时保持 None（不推断）
        }
    else:
        sig["sow"] = None

    # --- 猪粮比（官方利润代理） ---
    ratio = data.get("pig_corn_ratio", [])
    if ratio:
        latest = ratio[-1]["value"]
        # 区间标签按 2021 预案官方分级（三级→一级预警），非官方表述不混入
        if latest < THRESHOLDS["ratio_level1"]:
            zone = "过度下跌一级预警(<5:1)"
        elif latest < THRESHOLDS["ratio_warning_down"]:
            zone = "过度下跌三级预警区间(5:1~6:1)"
        elif latest <= THRESHOLDS["ratio_warning_up"]:
            zone = "正常区间(6:1~9:1)"
        elif latest <= THRESHOLDS["ratio_level1_up"]:
            zone = "过度上涨三级预警(>9:1)"
        else:
            zone = "过度上涨一级预警(>12:1)"
        # 低于 6:1 的持续周数（预案二级预警条件：连续 3 周处于 5~6）
        weeks_below = 0
        for r in reversed(ratio):
            if r["value"] < THRESHOLDS["ratio_warning_down"]:
                weeks_below += 1
            else:
                break
        ma4, ma12 = _ma(ratio, 4), _ma(ratio, 12)
        improving = (ma4 is not None and ma12 is not None and ma4 > ma12)
        sig["ratio"] = {
            "latest": ratio[-1], "zone": zone, "weeks_below_warning": weeks_below,
            "trend": "回升" if improving else "未回升", "freshness": freshness(
                ratio[-1]["date"], THRESHOLDS["fresh_ratio"], today),
        }
    else:
        sig["ratio"] = None

    # --- 生猪价格（主源 + 搜猪网交叉验证） ---
    pp = data.get("pig_price", [])
    pps = data.get("pig_price_soozhu", [])
    if pp:
        cross = None
        if pps:
            # 双源交叉验证（取双方最新值，3 天内有效）
            from datetime import datetime, date as _d
            d1 = datetime.strptime(pp[-1]["date"], "%Y-%m-%d").date()
            d2 = datetime.strptime(pps[-1]["date"], "%Y-%m-%d").date()
            if abs((d1 - d2).days) <= 3:
                cross = cross_check(pp[-1]["value"], pps[-1]["value"])
        sig["pig_price"] = {
            "latest": pp[-1], "trend": _trend_by_ma(pp), "cross_check": cross,
            "freshness": freshness(pp[-1]["date"], THRESHOLDS["fresh_daily"], today),
        }
    else:
        sig["pig_price"] = None

    # --- 仔猪价格（补栏意愿）：官方周度集贸价优先，玄田日频兜底 ---
    moa = data.get("piglet_price_moa", [])
    xt = data.get("piglet_price", [])
    if moa and (not xt or moa[-1]["date"] >= xt[-1]["date"]):
        # 官方周度：用 4 周均值 vs 12 周均值判趋势
        piglet, freq, ma_short, ma_long = moa, "周度(官方集贸)", 4, 12
    elif xt:
        piglet, freq, ma_short, ma_long = xt, "日频(玄田)", 20, 60
    else:
        piglet, freq = None, None
    if piglet:
        ma_s, ma_l = _ma(piglet, ma_short), _ma(piglet, ma_long)
        if ma_s is None or ma_l is None:
            trend = "数据不足"
        elif ma_s > ma_l * 1.01:
            trend = "上行"
        elif ma_s < ma_l * 0.99:
            trend = "下行"
        else:
            trend = "走平"
        sig["piglet_price"] = {
            "latest": piglet[-1], "trend": trend,
            "source_freq": freq, "source_value": piglet[-1]["value"],
            "freshness": freshness(piglet[-1]["date"], THRESHOLDS["fresh_ratio"], today),
        }
    else:
        sig["piglet_price"] = None

    # --- 二元母猪价格（产能补充观察） ---
    gilt = data.get("gilt_price", [])
    sig["gilt_price"] = ({
        "latest": gilt[-1], "trend": _trend_by_ma(gilt),
        "freshness": freshness(gilt[-1]["date"], THRESHOLDS["fresh_daily"], today),
    } if gilt else None)

    # --- 生猪出栏（滞后确认，季度） ---
    sla = data.get("pig_slaughter", [])
    if sla:
        yoy = None
        from datetime import datetime
        d1 = datetime.strptime(sla[-1]["date"], "%Y-%m-%d").date()
        for r in reversed(sla[:-1]):
            d0 = datetime.strptime(r["date"], "%Y-%m-%d").date()
            gap = abs((d1 - d0).days - 365)
            if gap <= 21 and r["value"]:
                yoy = round((sla[-1]["value"] - r["value"]) / r["value"] * 100, 1)
                break
        sig["pig_slaughter"] = {
            "latest": sla[-1], "yoy_pct": yoy,
            "freshness": freshness(sla[-1]["date"], THRESHOLDS["fresh_quarter"], today),
        }
    else:
        sig["pig_slaughter"] = None

    return sig


# ============================== Layer 2：阶段矩阵推断 ==============================

def _cond(met: bool, evidence: str) -> dict:
    """构造单条件结果。"""
    return {"met": bool(met), "evidence": evidence}


def _usable(part: Optional[dict]) -> tuple:
    """必要条件数据可用性检查（Layer 0 门禁在条件层的执行点）。
    输入：part - 某指标的信号字典（如 sig["ratio"]）
    输出：(可用?, 原因) —— 数据缺失或过期（未豁免）时不可用，该条件判"未满足"
    """
    if not part:
        return False, "数据缺失"
    fr = part.get("freshness") or {}
    if fr.get("level") == "expired":
        return False, f"数据过期，禁用：{fr.get('note', '')}"
    return True, ""


def _stage_conditions(stage: str, sig: dict) -> dict:
    """计算某阶段的必要/支持条件满足情况。
    输入：stage - 阶段名；sig - compute_signals 输出
    输出：{'required': [条件], 'support': [条件], 'all_required': bool, 'support_met': int}
    """
    sow, ratio, price = sig.get("sow"), sig.get("ratio"), sig.get("pig_price")
    piglet = sig.get("piglet_price")

    def sow_down():
        ok, why = _usable(sow)
        if not ok:
            return _cond(False, f"能繁{why}")
        if sow["trend"] == "去化中":
            return _cond(True, f"能繁连续 {sow['mom_tail']['down']} 个月环比下降（去化中）")
        if sow["trend"] == "去化中（季度确认）":
            return _cond(True, f"能繁连续 {sow['qom_tail']['down']} 个季度环比下降（月度源断供，以官方季度数据确认去化）")
        return _cond(False, f"能繁趋势={sow['trend']}，未达去化确认标准")

    def sow_high_or_down():
        ok, why = _usable(sow)
        if not ok:
            return _cond(False, f"能繁{why}")
        if sow["trend"].startswith("去化中") or sow["vs_baseline_pct"] > 0:
            pos = f"{'高于' if sow['vs_baseline_pct']>0 else '低于'}正常保有量 {sow['vs_baseline_pct']:+.1f}%"
            return _cond(True, f"能繁{('去化中（' + pos + '）') if sow['trend'].startswith('去化中') else pos}")
        return _cond(False, f"能繁 {sow['vs_baseline_pct']:+.1f}% vs 基线，未去化也未高位")

    def sow_restock():
        ok, why = _usable(sow)
        if not ok:
            return _cond(False, f"能繁{why}")
        if sow["trend"] == "补栏中":
            return _cond(True, f"能繁连续 {sow['mom_tail']['up']} 个月环比上升（补栏中）")
        if sow["trend"] == "补栏中（季度确认）":
            return _cond(True, f"能繁连续 {sow['qom_tail']['up']} 个季度环比上升（官方季度数据确认补栏）")
        return _cond(False, f"能繁趋势={sow['trend']}")

    def sow_restock_or_high():
        ok, why = _usable(sow)
        if not ok:
            return _cond(False, f"能繁{why}")
        if sow["trend"].startswith("补栏中") or sow["vs_baseline_pct"] > 5:
            return _cond(True, f"产能充分（{'补栏中' if sow['trend']=='补栏中' else '高于基线5%以上'}）")
        return _cond(False, "产能未达充分状态")

    def loss():
        ok, why = _usable(ratio)
        if not ok:
            return _cond(False, f"猪粮比{why}")
        v = ratio["latest"]["value"]
        if v < THRESHOLDS["ratio_warning_down"]:
            zone = ratio["zone"]
            return _cond(True, f"行业亏损：猪粮比 {v}（{zone}，{ratio['latest']['date']}）")
        return _cond(False, f"猪粮比 {v} 未处亏损区")

    def profit():
        ok, why = _usable(ratio)
        if not ok:
            return _cond(False, f"猪粮比{why}")
        v = ratio["latest"]["value"]
        if v >= THRESHOLDS["ratio_warning_down"]:
            return _cond(True, f"行业盈利：猪粮比 {v}（{ratio['latest']['date']}）")
        return _cond(False, f"猪粮比 {v} 未达盈利区")

    def price_up():
        ok, why = _usable(price)
        if not ok:
            return _cond(False, f"猪价{why}")
        if price["trend"] == "上行":
            return _cond(True, f"猪价 20 日均线上穿 60 日均线（{price['latest']['date']} {price['latest']['value']} 元/kg）")
        return _cond(False, f"猪价趋势={price['trend']}")

    def price_down():
        ok, why = _usable(price)
        if not ok:
            return _cond(False, f"猪价{why}")
        if price["trend"] == "下行":
            return _cond(True, f"猪价 20 日均线下穿 60 日均线（{price['latest']['date']}）")
        return _cond(False, f"猪价趋势={price['trend']}")

    def ratio_deep():
        ok, why = _usable(ratio)
        if not ok:
            return _cond(False, f"猪粮比{why}")
        v = ratio["latest"]["value"]
        return _cond(v < THRESHOLDS["ratio_level1"],
                     f"猪粮比 {v} {'<' if v < THRESHOLDS['ratio_level1'] else '≥'} 5（一级预警线）")

    def loss_long():
        ok, why = _usable(ratio)
        if not ok:
            return _cond(False, f"猪粮比{why}")
        w = ratio["weeks_below_warning"]
        return _cond(w >= 8, f"猪粮比低于盈亏平衡已持续 {w} 周{'' if w >= 8 else '（不足 8 周）'}")

    def ratio_recover():
        ok, why = _usable(ratio)
        if not ok:
            return _cond(False, f"猪粮比{why}")
        v = ratio["latest"]["value"]
        return _cond(v >= THRESHOLDS["ratio_level1"] and ratio["trend"] == "回升",
                     f"猪粮比 {v}（{'已离开一级预警区且回升' if v >= THRESHOLDS['ratio_level1'] and ratio['trend']=='回升' else '未回升'}）")

    def piglet_weak():
        ok, why = _usable(piglet)
        if not ok:
            return _cond(False, f"仔猪价格{why}")
        return _cond(piglet["trend"] == "下行", f"仔猪价格趋势={piglet['trend']}（补栏意愿观察）")

    def piglet_up():
        ok, why = _usable(piglet)
        if not ok:
            return _cond(False, f"仔猪价格{why}")
        return _cond(piglet["trend"] == "上行", f"仔猪价格趋势={piglet['trend']}（补栏意愿观察）")

    def ratio_top_or_fall():
        ok, why = _usable(ratio)
        if not ok:
            return _cond(False, f"猪粮比{why}")
        v = ratio["latest"]["value"]
        return _cond(v > THRESHOLDS["ratio_warning_up"] or (ratio["trend"] == "未回升" and v > THRESHOLDS["ratio_warning_down"]),
                     f"猪粮比 {v}（顶部预警/高位回落观察）")

    MATRIX = {
        "萧条/亏损磨底期": {
            "required": [loss, sow_high_or_down],
            "support": [ratio_deep, piglet_weak, loss_long],
        },
        "复苏/产能出清期": {
            "required": [sow_down, price_up],
            "support": [ratio_recover, piglet_up, lambda: _cond(
                bool(ratio and ratio["trend"] == "回升"), "猪粮比 4 周均值回升")],
        },
        "繁荣/景气上行期": {
            "required": [profit, price_up],
            "support": [sow_restock, piglet_up, ratio_top_or_fall],
        },
        "衰退/见顶回落期": {
            "required": [sow_restock_or_high, price_down],
            "support": [ratio_top_or_fall, piglet_weak],
        },
    }
    m = MATRIX[stage]
    required = [fn() for fn in m["required"]]
    support = [fn() for fn in m["support"]]
    return {"required": required, "support": support,
            "all_required": all(c["met"] for c in required),
            "support_met": sum(1 for c in support if c["met"])}


def infer_stage(sig: dict) -> dict:
    """推断当前周期阶段（Layer 2 核心）。
    输入：sig - compute_signals 输出
    输出：{'stage', 'confidence', 'detail': 各阶段条件明细, 'counter_evidence': 反方证据,
           'invalidation': 失效条件}
    判定规则：必要条件全满足的阶段为候选；取支持条件最多者为主判定；
              无候选 → '不确定'；两个候选支持数相同 → '过渡期'
    """
    stages = list(STAGE_DURATIONS.keys())
    detail = {s: _stage_conditions(s, sig) for s in stages}
    candidates = [s for s in stages if detail[s]["all_required"]]

    if not candidates:
        # 无阶段满足必要条件：检查是否因数据缺失
        data_missing = any(v is None for v in [sig.get("sow"), sig.get("ratio"), sig.get("pig_price")])
        return {"stage": "不确定（必要条件未满足）",
                "confidence": "无",
                "detail": detail, "counter_evidence": [], "invalidation": [],
                "note": "核心数据缺失，无法判定" if data_missing else
                        "各阶段必要条件均未满足，市场处于阶段过渡或规则盲区——按纪律输出'不判断'"}

    candidates.sort(key=lambda s: detail[s]["support_met"], reverse=True)
    primary = candidates[0]
    # 并列支持数 → 过渡期
    if len(candidates) > 1 and detail[candidates[1]]["support_met"] == detail[primary]["support_met"]:
        stage = f"过渡期（{primary} ↔ {candidates[1]}）"
        primary_key = primary
    else:
        stage = primary
        primary_key = primary

    n_support = detail[primary_key]["support_met"]
    n_support_total = len(detail[primary_key]["support"])
    if n_support >= n_support_total * 0.6:
        confidence = "高"
    elif n_support >= 1:
        confidence = "中"
    else:
        confidence = "低"

    # 数据豁免降级：主判定使用了被豁免的过期指标（当前仅能繁）时，置信度强制封顶"低"
    waived_note = ""
    sow_sig = sig.get("sow") or {}
    if sow_sig.get("waived"):
        confidence = "低"
        waived_note = (f"注意：能繁数据已过期（最新 {sow_sig['latest']['date']}），"
                       "本判定基于 --allow-stale-sow 豁免模式，可靠性严重受限")

    # 反方证据：其他阶段已满足的必要条件（与主判定方向相悖的信号）
    counter = []
    for s in stages:
        if s == primary_key:
            continue
        for c in detail[s]["required"]:
            if c["met"]:
                counter.append(f"[{s}] 必要条件成立：{c['evidence']}")

    INVALIDATION = {
        "萧条/亏损磨底期": ["猪粮比回升站上 6 并持续 4 周以上", "能繁由去化转为补栏"],
        "复苏/产能出清期": ["能繁环比转增（去化中断）", "猪价跌破前期低点（企稳失败）"],
        "繁荣/景气上行期": ["猪价 20 日均线下穿 60 日均线（趋势反转）", "猪粮比回落至 6 以下（盈利恶化）"],
        "衰退/见顶回落期": ["能繁重回去化且猪价企稳", "猪粮比跌破 6（供给收缩快于预期）"],
    }
    return {"stage": stage, "confidence": confidence, "detail": detail,
            "counter_evidence": counter, "invalidation": INVALIDATION.get(primary_key, []),
            "waived_note": waived_note}


def leading_interpretation(sig: dict) -> Optional[str]:
    """对能繁领先信号做规则化解释（不预测价格点位，只描述传导逻辑）。
    输出：解释文本或 None；供 SKILL 层直接引用
    """
    sow = sig.get("sow")
    if not sow:
        return None
    lead = THRESHOLDS["lead_months"]
    lag = THRESHOLDS["release_lag_months"]
    d = sow["latest"]["date"]
    if sow["trend"].startswith("去化中"):
        unit = "个季度" if "季度" in sow["trend"] else "个月"
        n = sow["qom_tail"]["down"] if "季度" in sow["trend"] else sow["mom_tail"]["down"]
        return (f"能繁母猪连续 {n} {unit}环比下降（最新 {d}，{sow['latest']['value']} 万头，"
                f"为正常保有量的 {round(sow['latest']['value']/THRESHOLDS['sow_baseline']*100,1)}%）——"
                f"按 {lead} 个月传导期推算，对应 {d[:7]} 之后约 {lead} 个月的生猪供给趋于收缩；"
                f"注意月度数据发布滞后约 {lag} 个月，实际操作中的有效领先约 {lead - lag:.1f} 个月。"
                "本解释仅描述产能-供给传导逻辑，不构成价格点位预测")
    if sow["trend"].startswith("补栏中"):
        unit = "个季度" if "季度" in sow["trend"] else "个月"
        n = sow["qom_tail"]["up"] if "季度" in sow["trend"] else sow["mom_tail"]["up"]
        return (f"能繁母猪连续 {n} {unit}环比上升——按 {lead} 个月传导期推算，"
                f"远期供给趋于增加，猪价面临上行阻力；同样需扣除 {lag} 个月发布滞后。")
    return None
