"""数据质量门禁（Layer 0）。

功能：在指标进入判断规则前执行三道检查——新鲜度、异常值、双源交叉验证，
      不达标的数据会被降级或标记，防止脏数据污染周期判断。
设计：全部为纯函数，供各行业 analyze.py 调用；任何检查不通过都返回明确的
      结构化结果而非抛异常，让"数据不足"成为可表达的状态。
"""
from datetime import date, datetime
from typing import List, Optional


def parse_date(s: str) -> date:
    """将 ISO 字符串解析为 date 对象（容错处理）。"""
    return datetime.strptime(s[:10], "%Y-%m-%d").date()


def days_ago(date_str: str, today: Optional[date] = None) -> int:
    """计算数据日期距今天数。
    输入：date_str - 数据日期 ISO 字符串；today - 参考今日（默认系统日期）
    输出：整数天数
    """
    today = today or date.today()
    return (today - parse_date(date_str)).days


def freshness(date_str: str, max_age_days: int, today: Optional[date] = None) -> dict:
    """新鲜度检查：数据日期是否超过最大允许滞后。
    输入：date_str - 数据日期；max_age_days - 允许的最大滞后天数（按指标频率设定）
    输出：{'ok': bool, 'age_days': int, 'level': 'fresh'|'stale'|'expired', 'note': str}
    说明：stale（陈旧）仍可用但必须降置信度；expired（过期）禁止参与必要条件判定
    """
    age = days_ago(date_str, today)
    if age <= max_age_days:
        level, ok = "fresh", True
    elif age <= max_age_days * 2:
        level, ok = "stale", False
    else:
        level, ok = "expired", False
    note = f"数据日期 {date_str}，距今 {age} 天（允许 {max_age_days} 天）"
    return {"ok": ok, "age_days": age, "level": level, "note": note}


def jump_anomalies(series: List[dict], threshold_pct: float = 15.0) -> List[dict]:
    """环比跳变异常检测：找出单期环比变动超过阈值的点。
    输入：series - [{'date','value'}] 升序序列；threshold_pct - 环比阈值百分数
    输出：异常点列表 [{'date','value','mom_pct','note'}]
    说明：数据源（聚合类网站）偶发记录错误，如搜猪网后备母猪价格单日 ±47% 跳变；
          异常点由上层决定剔除或标注，本函数只负责发现
    """
    out = []
    for i in range(1, len(series)):
        prev, cur = series[i - 1]["value"], series[i]["value"]
        if prev in (0, None) or cur is None:
            continue
        mom = (cur - prev) / abs(prev) * 100
        if abs(mom) > threshold_pct:
            out.append({"date": series[i]["date"], "value": cur,
                        "mom_pct": round(mom, 1),
                        "note": f"环比跳变 {mom:+.1f}% 超过 ±{threshold_pct}%，需人工复核"})
    return out


def cross_check(v1: float, v2: float, tolerance_pct: float = 5.0) -> dict:
    """双源交叉验证：同一指标两个来源的相对偏差。
    输入：v1 / v2 - 两个来源的值；tolerance_pct - 允许偏差百分数
    输出：{'ok': bool, 'dev_pct': float, 'note': str}
    说明：超过阈值时该指标降级为"待核实"，报告必须标注
    """
    if v1 is None or v2 is None or (v1 == 0 and v2 == 0):
        return {"ok": False, "dev_pct": None, "note": "双源数据缺失，无法交叉验证"}
    base = abs(v1) if v1 != 0 else abs(v2)
    dev = abs(v1 - v2) / base * 100
    ok = dev <= tolerance_pct
    note = f"双源偏差 {dev:.1f}%（{'通过' if ok else '超阈值，数据待核实'}）"
    return {"ok": ok, "dev_pct": round(dev, 1), "note": note}
