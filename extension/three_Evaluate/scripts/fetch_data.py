"""三维基本面评价——数据采集脚本。

功能：
    对指定 A股/港股/美股 拉取权威财务与估值数据，输出统一结构的数据包
    （JSON + Markdown 摘要），供后续按《评分细则》做三维评价。
    采集内容包括：
      1. 估值历史与分位（PE/PE(TTM)/PB/PS/PEG，全历史与近5年分位）
      2. 年度财务指标（ROE、净利率、毛利率、总资产周转率、资产负债率、营收增速）
      3. 盈利质量校验数据（经营现金流/净利润、应收/存货/营收增速对比）
      4. 同行估值比较（行业均值、可比公司、机构一致预期）【仅A股】

数据来源（akshare，全部为公开权威接口）：
    A股估值:  东方财富-估值分析 stock_value_em
    A股指标:  新浪财经-财务指标 stock_financial_analysis_indicator
    A股报表:  东方财富-现金流量表/资产负债表 stock_cash_flow_sheet_by_report_em / stock_balance_sheet_by_report_em
    A股同行:  东方财富-同行比较 stock_zh_valuation_comparison_em
    港股估值: 百度股市通 stock_hk_valuation_baidu
    美股估值: 百度股市通 stock_us_valuation_baidu

设计要点（严谨性约定）：
    - 每个数据分区独立 try/except，单区失败不影响其他分区，失败项记入 data_gaps
    - 所有接口调用带重试（默认2次）与请求间隔，避免限流
    - 列名用模糊匹配（各数据源列名可能微调），实际命中的列名写入输出，保证可追溯
    - 年度趋势一律取年报（12-31）行，避免把季报累计值当年度值
    - 无法获取的数据一律置 null 并写入 data_gaps，禁止编造
    - 输出文件 UTF-8 编码

输入：--code 股票代码（603993 / 603993.SH / SH603993 / 00700 / 0700.HK / AAPL 均可）
      --years 年度趋势年数（默认5）
      --outdir 输出目录（默认本目录下 output/）
输出：{outdir}/{code}_data.json（完整数据包）与 {code}_data.md（可读摘要），控制台打印简短状态
用法：
    conda run -n chan_py311 python scripts/fetch_data.py --code 603993
"""
import argparse
import datetime as _dt
import json
import re
import sys
import time
from pathlib import Path

# 请求间隔（秒）：对数据源保持礼貌，降低限流风险
_REQUEST_GAP = 1.0
# 单接口最大重试次数（不含首次）
_MAX_RETRY = 2


# ---------------------------------------------------------------- 工具函数

def _retry_call(fn, *args, **kwargs):
    """带重试的数据源调用。
    功能：调用 akshare 接口，失败时间隔递增重试，全部失败返回 None。
    输入：fn - 接口函数；args/kwargs - 接口参数
    输出：成功返回 DataFrame，失败返回 None
    """
    for attempt in range(_MAX_RETRY + 1):
        try:
            df = fn(*args, **kwargs)
            time.sleep(_REQUEST_GAP)
            if df is None or len(df) == 0:
                return None
            return df
        except Exception as e:  # noqa: BLE001 数据源异常种类繁多，统一降级
            if attempt < _MAX_RETRY:
                time.sleep(_REQUEST_GAP * (attempt + 1))
                continue
            print(f"[warn] interface failed: {getattr(fn, '__name__', fn)} -> {type(e).__name__}: {str(e)[:120]}")
            return None
    return None


def _pick_col(df, candidates):
    """按候选关键词匹配列名（精确优先）。
    功能：先做整列名精确匹配，再做子串匹配，避免 'NETPROFIT' 命中 'NETPROFIT_YOY'/'PARENT_NETPROFIT' 这类干扰列。
    输入：df - 数据框；candidates - 关键词列表（按优先级排序）
    输出：命中返回列名，未命中返回 None
    """
    cols = list(df.columns)
    for key in candidates:  # 第一轮：精确匹配
        for c in cols:
            if c == key:
                return c
    for key in candidates:  # 第二轮：子串匹配
        for c in cols:
            if key in c:
                return c
    return None


def _to_float(v):
    """安全转浮点数。
    功能：把各类数值/字符串转为 float，无效值返回 None。
    输入：v - 任意值
    输出：float 或 None
    """
    if v is None:
        return None
    try:
        s = str(v).strip().replace(",", "").replace("%", "")
        if s in ("", "--", "-", "nan", "None", "NaN", "null"):
            return None
        f = float(s)
        return f if f == f else None  # 过滤 NaN
    except (ValueError, TypeError):
        return None


def _percentile(series, value):
    """计算数值在序列中所处分位。
    功能：value 小于等于序列中多少比例的样本。
    输入：series - 历史数值列表；value - 当前值
    输出：0~1 的分位数；样本不足或值无效返回 None
    """
    vals = [x for x in series if x is not None and x == x]
    if value is None or len(vals) < 60:  # 至少约一个季度以上的样本
        return None
    return sum(1 for x in vals if x <= value) / len(vals)


def _stats(series):
    """序列统计摘要。
    功能：返回 min/max/median/mean，样本不足返回 None。
    输入：series - 数值列表
    输出：dict 或 None
    """
    vals = sorted(x for x in series if x is not None and x == x)
    if not vals:
        return None
    n = len(vals)
    return {
        "count": n,
        "min": vals[0],
        "median": vals[n // 2],
        "max": vals[-1],
    }


def _annual_rows(df, date_col, years):
    """筛选年报行（日期以 12-31 结尾），按日期升序返回最近 N+2 行副本。
    功能：把报告期数据分离出年度数据，防止把季报累计值当年度值。
    输入：df - 数据框；date_col - 日期列名；years - 保留年数
    输出：DataFrame（可能为空）
    注意：东财报表接口为倒序（最新在前），必须先排序再截取。
    """
    if date_col is None:
        return df.tail(0)
    dates = df[date_col].astype(str)
    annual = df[dates.str.contains("12-31")].copy()
    if len(annual) > 1:
        annual = annual.sort_values(date_col)
    return annual.tail(years + 2)


# ---------------------------------------------------------------- 代码归一化

def normalize_code(raw):
    """归一化股票代码并判定市场。
    功能：识别 A股/港股/美股，输出统一代码格式。
    输入：raw - 用户输入的代码（多种格式）
    输出：dict {market, code, em_symbol}；无法识别返回 None
    """
    s = str(raw).strip().upper()
    # 美股：纯字母或含 US. 前缀
    if re.fullmatch(r"[A-Z]{1,6}", s.replace("US.", "")) and ("US." in s or re.fullmatch(r"[A-Z]{1,6}", s)):
        return {"market": "US", "code": s.replace("US.", ""), "em_symbol": s.replace("US.", "")}
    # 港股：HK00700 / 00700.HK / 0700.HK / 5位纯数字
    m = re.search(r"(\d{4,5})", s)
    if "HK" in s or (m and m.group(1).isdigit() and len(m.group(1)) in (4, 5) and not re.fullmatch(r"\d{6}", s)):
        num = m.group(1).zfill(5)
        return {"market": "HK", "code": num, "em_symbol": num}
    # A股：6位纯数字（含 SH/SZ 前缀变体）
    m = re.search(r"(\d{6})", s)
    if m:
        num = m.group(1)
        prefix = "SH" if num[0] == "6" else ("BJ" if num[0] in "48" else "SZ")
        return {"market": "A", "code": num, "em_symbol": f"{prefix}{num}"}
    return None


# ---------------------------------------------------------------- 各分区采集

def fetch_valuation(info):
    """采集估值历史并计算分位。
    功能：拉取 PE/PB/PS/PEG 历史序列，计算当前值在全历史与近5年的分位。
    输入：info - normalize_code 的输出
    输出：dict（含 latest/percentiles/history_stats/source），失败分区返回 {"error": ...}
    """
    import akshare as ak

    df = None
    source = None
    if info["market"] == "A":
        df = _retry_call(ak.stock_value_em, symbol=info["code"])
        source = "东方财富-估值分析-每日估值 akshare.stock_value_em"
    elif info["market"] == "HK":
        # 百度接口按单指标返回，分别拉市盈率TTM与市净率
        frames = {}
        for ind in ("市盈率(TTM)", "市净率"):
            sub = _retry_call(ak.stock_hk_valuation_baidu, symbol=info["code"], indicator=ind, period="近十年")
            if sub is not None:
                frames[ind] = sub
        source = "百度股市通-港股估值 akshare.stock_hk_valuation_baidu"
        if not frames:
            return {"source": source, "error": "数据不足：估值接口无返回"}
        # 合并为按日期对齐的单表
        merged = None
        for ind, sub in frames.items():
            dcol = _pick_col(sub, ["日期", "date"])
            vcol = _pick_col(sub, ["值", "value", "估值"])
            if dcol is None or vcol is None:
                continue
            sub2 = sub[[dcol, vcol]].copy()
            sub2.columns = ["日期", {"市盈率(TTM)": "PE(TTM)", "市净率": "市净率"}[ind]]
            merged = sub2 if merged is None else merged.merge(sub2, on="日期", how="outer")
        df = merged
    elif info["market"] == "US":
        frames = {}
        for ind in ("市盈率(TTM)", "市净率"):
            sub = _retry_call(ak.stock_us_valuation_baidu, symbol=info["code"], indicator=ind, period="近十年")
            if sub is not None:
                frames[ind] = sub
        source = "百度股市通-美股估值 akshare.stock_us_valuation_baidu"
        if not frames:
            return {"source": source, "error": "数据不足：估值接口无返回"}
        merged = None
        for ind, sub in frames.items():
            dcol = _pick_col(sub, ["日期", "date"])
            vcol = _pick_col(sub, ["值", "value", "估值"])
            if dcol is None or vcol is None:
                continue
            sub2 = sub[[dcol, vcol]].copy()
            sub2.columns = ["日期", {"市盈率(TTM)": "PE(TTM)", "市净率": "市净率"}[ind]]
            merged = sub2 if merged is None else merged.merge(sub2, on="日期", how="outer")
        df = merged

    if df is None or len(df) == 0:
        return {"source": source, "error": "数据不足：估值接口无返回"}

    date_col = _pick_col(df, ["数据日期", "日期", "date", "交易日"])
    metric_map = {
        "pe_ttm": _pick_col(df, ["PE(TTM)", "市盈率(TTM)", "PE_TTM"]),
        "pe_static": _pick_col(df, ["PE(静)", "市盈率(静)"]),
        "pb": _pick_col(df, ["市净率"]),
        "ps": _pick_col(df, ["市销率"]),
        "peg": _pick_col(df, ["PEG"]),
    }
    close_col = _pick_col(df, ["收盘价", "当日收盘价"])
    mv_col = _pick_col(df, ["总市值"])

    result = {"source": source, "columns_used": {k: v for k, v in metric_map.items() if v}}
    latest_row = df.iloc[-1]
    result["latest"] = {
        "date": str(latest_row[date_col]) if date_col else None,
        "close": _to_float(latest_row[close_col]) if close_col else None,
        "total_mv": _to_float(latest_row[mv_col]) if mv_col else None,
        **{k: _to_float(latest_row[c]) for k, c in metric_map.items() if c},
    }

    # 近5年窗口分界
    five_years_ago = (_dt.date.today() - _dt.timedelta(days=365 * 5)).isoformat()
    result["percentiles"] = {}
    result["history_stats"] = {}
    for key, col in metric_map.items():
        if col is None:
            continue
        full = [_to_float(v) for v in df[col].tolist()]
        if date_col:
            recent = [_to_float(v) for v, d in zip(df[col].tolist(), df[date_col].astype(str).tolist()) if d >= five_years_ago]
        else:
            recent = full[-1250:]
        cur = result["latest"].get(key)
        # 剔除负值/极端异常样本后再算分位（亏损期 PE 为负无意义）
        if key in ("pe_ttm", "pe_static", "ps", "peg"):
            full = [x for x in full if x is not None and x > 0]
            recent = [x for x in recent if x is not None and x > 0]
        result["percentiles"][key] = {"full": _percentile(full, cur), "recent_5y": _percentile(recent, cur)}
        result["history_stats"][key] = _stats(full)
    return result


def fetch_fundamentals(info, years):
    """采集年度财务指标（杜邦三因子原料）。
    功能：拉取 ROE/净利率/毛利率/周转率/负债率/营收增速 的年度序列与最新报告期值。
    输入：info - 市场信息；years - 年数
    输出：dict（annual 列表 + latest_report + columns_used）
    """
    import akshare as ak

    if info["market"] == "A":
        df = _retry_call(ak.stock_financial_analysis_indicator, symbol=info["code"], start_year=str(_dt.date.today().year - years - 2))
        source = "新浪财经-财务指标 akshare.stock_financial_analysis_indicator"
    elif info["market"] == "HK":
        # 港股接口仅返回单期快照（无年报序列、无ROE），作为参考数据返回并明确降级
        df = None
        snap = _retry_call(ak.stock_hk_financial_indicator_em, symbol=info["code"])
        source = "东方财富-港股财务指标快照 akshare.stock_hk_financial_indicator_em（仅单期，无年度序列）"
        if snap is not None:
            nm = _pick_col(snap, ["销售净利率"])
            gr = _pick_col(snap, ["营业收入同比增长率", "营业收入同比"])
            row = snap.iloc[0]
            return {
                "source": source,
                "snapshot": {
                    "net_margin": _to_float(row[nm]) if nm else None,
                    "rev_growth": _to_float(row[gr]) if gr else None,
                },
                "annual": [],
                "error": "数据不足：港股接口仅单期快照，杜邦年度趋势需联网检索年报数据补充",
            }
        return {"source": source, "annual": [], "error": "数据不足：港股财务指标接口无返回"}
    else:
        return {"error": "数据不足：美股财务指标请通过联网检索财报数据补充"}

    if df is None:
        return {"source": source, "error": "数据不足：财务指标接口无返回"}

    # 各指标模糊匹配（列名因数据源而异，命中列名写入输出保证可追溯）
    col_map = {
        "date": _pick_col(df, ["日期", "报告期", "REPORT_DATE"]),
        "roe": _pick_col(df, ["加权净资产收益率", "净资产收益率", "ROE"]),
        "net_margin": _pick_col(df, ["销售净利率", "净利率", "净利润率"]),
        "gross_margin": _pick_col(df, ["销售毛利率", "毛利率"]),
        "asset_turnover": _pick_col(df, ["总资产周转率"]),
        "debt_ratio": _pick_col(df, ["资产负债率"]),
        "rev_growth": _pick_col(df, ["主营业务收入增长率", "营业收入增长率", "营收增速"]),
        "equity_multiplier": None,  # 由 1/(1-资产负债率) 推导
    }
    if col_map["date"] is None or col_map["roe"] is None:
        return {"source": source, "error": "数据不足：未找到日期或ROE列", "columns_found": list(df.columns)[:30]}

    annual = _annual_rows(df, col_map["date"], years)
    rows = []
    for _, r in annual.iterrows():
        item = {"period": str(r[col_map["date"]])}
        for k in ("roe", "net_margin", "gross_margin", "asset_turnover", "debt_ratio", "rev_growth"):
            item[k] = _to_float(r[col_map[k]]) if col_map[k] else None
        dr = item["debt_ratio"]
        item["equity_multiplier"] = round(1.0 / (1.0 - dr / 100.0), 3) if dr is not None and 0 < dr < 100 else None
        rows.append(item)

    # 毛利率兜底：新浪接口该列部分股票全为 NaN，改用东财利润表 (营收-营业成本)/营收 计算
    if info["market"] == "A" and (not rows or all(r["gross_margin"] is None for r in rows)):
        gm_map = _gross_margin_from_profit_sheet(info["em_symbol"])
        if gm_map:
            for r in rows:
                y = str(r["period"])[:4]
                if r["gross_margin"] is None and y in gm_map:
                    r["gross_margin"] = gm_map[y]

    latest = df.iloc[-1]
    latest_item = {
        "period": str(latest[col_map["date"]]),
        **{k: (_to_float(latest[col_map[k]]) if col_map[k] else None) for k in ("roe", "net_margin", "gross_margin", "asset_turnover", "debt_ratio", "rev_growth")},
    }
    return {
        "source": source,
        "columns_used": {k: v for k, v in col_map.items() if v},
        "annual": rows,
        "latest_report": latest_item,
        "note": "annual 仅取年报(12-31)行；latest_report 为最新报告期累计值（非年度），仅作参考",
    }


def _gross_margin_from_profit_sheet(em_symbol):
    """从东财利润表计算年度毛利率。
    功能：拉取利润表，按年报行计算 毛利率 = (营业总收入-营业成本)/营业总收入×100。
    输入：em_symbol - 东财代码（如 SH603993）
    输出：{年份: 毛利率} 字典；失败返回空字典
    """
    import akshare as ak

    df = _retry_call(ak.stock_profit_sheet_by_report_em, symbol=em_symbol)
    if df is None:
        return {}
    date_col = _pick_col(df, ["REPORT_DATE"])
    rev_col = _pick_col(df, ["TOTAL_OPERATE_INCOME"])
    cost_col = _pick_col(df, ["OPERATE_COST"])
    if None in (date_col, rev_col, cost_col):
        return {}
    out = {}
    for _, r in df.iterrows():
        d = str(r[date_col])
        if "12-31" not in d:
            continue
        rev, cost = _to_float(r[rev_col]), _to_float(r[cost_col])
        if rev not in (None, 0) and cost is not None:
            out[d[:4]] = round((rev - cost) / rev * 100, 3)
    return out


def fetch_earnings_quality(info, years):
    """采集盈利质量校验数据（现金流/应收/存货 vs 营收）。
    功能：从东财三张报表拉年度经营现金流、净利润、应收账款、存货、营收，
         计算 OCF/净利润 与 应收/存货/营收增速对比。
    输入：info - 市场信息；years - 年数
    输出：dict（annual 列表，含 ocf_np_ratio / 增速对比），仅支持 A股
    """
    import akshare as ak

    if info["market"] != "A":
        return {"error": "数据不足：非A股的现金流/应收/存货校验请通过联网检索财报数据补充"}

    cf = _retry_call(ak.stock_cash_flow_sheet_by_report_em, symbol=info["em_symbol"])
    bs = _retry_call(ak.stock_balance_sheet_by_report_em, symbol=info["em_symbol"])
    pl = _retry_call(ak.stock_profit_sheet_by_report_em, symbol=info["em_symbol"])
    source = ("东方财富-三张报表 akshare.stock_cash_flow_sheet_by_report_em / "
              "stock_balance_sheet_by_report_em / stock_profit_sheet_by_report_em")
    if cf is None or bs is None or pl is None:
        return {"source": source, "error": "数据不足：报表接口无返回"}

    cf_date = _pick_col(cf, ["REPORT_DATE"])
    bs_date = _pick_col(bs, ["REPORT_DATE"])
    pl_date = _pick_col(pl, ["REPORT_DATE"])
    # 营收与归母净利润取自利润表（现金流量表不含营收；归母口径与ROE一致）
    cols = {
        "ocf": _pick_col(cf, ["NETCASH_OPERATE"]),
        "net_profit": _pick_col(pl, ["PARENT_NETPROFIT", "NETPROFIT"]),
        "revenue": _pick_col(pl, ["TOTAL_OPERATE_INCOME"]),
        "receivable": _pick_col(bs, ["ACCOUNTS_RECE"]),
        "inventory": _pick_col(bs, ["INVENTORY"]),
    }
    if None in (cf_date, pl_date, bs_date) or cols["ocf"] is None or cols["net_profit"] is None:
        return {"source": source, "error": "数据不足：未找到现金流/净利润/日期列"}

    cf_a = _annual_rows(cf, cf_date, years)
    bs_a = _annual_rows(bs, bs_date, years)
    pl_a = _annual_rows(pl, pl_date, years)

    def _series(df, date_col, col):
        """提取 (年份, 数值) 序列。"""
        out = {}
        for _, r in df.iterrows():
            d = str(r[date_col])
            if "12-31" in d:
                out[d[:4]] = _to_float(r[col]) if col else None
        return out

    s = {
        "ocf": _series(cf_a, cf_date, cols["ocf"]),
        "net_profit": _series(pl_a, pl_date, cols["net_profit"]),
        "revenue": _series(pl_a, pl_date, cols["revenue"]),
        "receivable": _series(bs_a, bs_date, cols["receivable"]),
        "inventory": _series(bs_a, bs_date, cols["inventory"]),
    }

    rows = []
    years_list = sorted(set(s["net_profit"].keys()) | set(s["ocf"].keys()))
    for y in years_list:
        ocf, np_ = s["ocf"].get(y), s["net_profit"].get(y)
        rows.append({
            "year": y,
            "ocf": ocf,
            "net_profit": np_,
            "ocf_np_ratio": round(ocf / np_, 3) if ocf is not None and np_ not in (None, 0) else None,
            "revenue": s["revenue"].get(y),
            "receivable": s["receivable"].get(y),
            "inventory": s["inventory"].get(y),
        })

    # 增速对比：应收增速/存货增速 是否超过营收增速（逐年）
    growth_check = []
    for i in range(1, len(rows)):
        prev, curr = rows[i - 1], rows[i]
        def _g(a, b):  # b 相对 a 的增速
            return round((b - a) / abs(a), 4) if None not in (a, b) and a != 0 else None
        growth_check.append({
            "year": curr["year"],
            "revenue_growth": _g(prev["revenue"], curr["revenue"]),
            "receivable_growth": _g(prev["receivable"], curr["receivable"]),
            "inventory_growth": _g(prev["inventory"], curr["inventory"]),
        })
    return {"source": source, "columns_used": {k: v for k, v in cols.items() if v}, "annual": rows, "growth_check": growth_check}


def fetch_peers(info):
    """采集同行估值比较（仅A股）。
    功能：拉取东财同行比较表，含公司自身、行业均值、可比公司及一致预期估值。
    输入：info - 市场信息
    输出：dict（industry/company/industry_avg/peers）
    """
    import akshare as ak

    if info["market"] != "A":
        return {"error": "数据不足：非A股同行比较请通过联网检索补充"}

    df = _retry_call(ak.stock_zh_valuation_comparison_em, symbol=info["em_symbol"])
    source = "东方财富-同行估值比较 akshare.stock_zh_valuation_comparison_em"
    if df is None:
        return {"source": source, "error": "数据不足：同行比较接口无返回"}

    code_col = _pick_col(df, ["代码"])
    name_col = _pick_col(df, ["简称", "名称", "证券简称"])
    # 市盈率/市净率列按报告期多列，取 TTM 与一致预期（25E）列
    pe_ttm = _pick_col(df, ["市盈率-TTM"])
    pe_fwd = _pick_col(df, ["市盈率-25E", "市盈率-26E"])
    pb_mrq = _pick_col(df, ["市净率-TTM", "市净率-MRQ"])
    peg = _pick_col(df, ["PEG"])

    records = []
    for _, r in df.iterrows():
        name = str(r[name_col]) if name_col else ""
        item = {"code": str(r[code_col]) if code_col else None, "name": name}
        for key, col in (("pe_ttm", pe_ttm), ("pe_forward", pe_fwd), ("pb", pb_mrq), ("peg", peg)):
            item[key] = _to_float(r[col]) if col else None
        records.append(item)

    company = next((r for r in records if r["code"] == info["code"]), None)
    industry_avg = next((r for r in records if "行业" in str(r["name"])), None)
    peers = [r for r in records if r is not company and r is not industry_avg]
    return {"source": source,
            "industry": None,  # 本接口不返回行业板块名；本表即为同行业可比公司集合
            "company": company, "industry_avg": industry_avg, "peers": peers[:10]}


# ---------------------------------------------------------------- 输出

def _fmt(v, suffix=""):
    """数值格式化，None 显示为数据不足标记。"""
    if v is None:
        return "数据不足"
    if isinstance(v, float):
        return f"{v:.4g}{suffix}"
    return f"{v}{suffix}"


def write_markdown(info, data, path):
    """把数据包渲染为可读 Markdown 摘要。
    功能：生成供分析阅读的数据摘要文件。
    输入：info - 市场信息；data - 完整数据包 dict；path - 输出路径
    输出：无（写文件）
    """
    lines = []
    lines.append(f"# {info['code']} 三维评价数据包（采集于 {data['meta']['fetched_at']}）\n")
    lines.append(f"- 市场：{info['market']} 股  |  akshare {data['meta']['akshare_version']}\n")

    v = data.get("valuation", {})
    lines.append("\n## 一、估值（维度三原料）\n")
    if "error" in v:
        lines.append(f"- {v['error']}\n")
    else:
        lines.append(f"- 数据源：{v['source']}，历史样本 {v['history_stats'].get('pe_ttm', {}).get('count', 0)} 个交易日\n")
        lat = v["latest"]
        lines.append(f"- 最新（{lat.get('date')}）：收盘 {_fmt(lat.get('close'))}，总市值 {_fmt(lat.get('total_mv'))}")
        lines.append(f"  PE(TTM) {_fmt(lat.get('pe_ttm'))}，PB {_fmt(lat.get('pb'))}，PS {_fmt(lat.get('ps'))}，PEG {_fmt(lat.get('peg'))}\n")
        lines.append("| 指标 | 全历史分位 | 近5年分位 | 历史中位 | 历史极值 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for key in ("pe_ttm", "pb", "ps", "peg"):
            p = v["percentiles"].get(key, {})
            st = v["history_stats"].get(key, {})
            lines.append(f"| {key} | {_fmt(p.get('full'))} | {_fmt(p.get('recent_5y'))} | {_fmt(st.get('median'))} | {_fmt(st.get('min'))}~{_fmt(st.get('max'))} |")

    f = data.get("fundamentals", {})
    lines.append("\n## 二、财务指标（维度二·杜邦原料）\n")
    if "error" in f:
        lines.append(f"- {f['error']}\n")
    else:
        lines.append(f"- 数据源：{f['source']}\n")
        lines.append("| 年度 | ROE% | 净利率% | 毛利率% | 总资产周转 | 资产负债率% | 权益乘数 | 营收增速% |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in f.get("annual", []):
            lines.append(f"| {r['period']} | {_fmt(r['roe'])} | {_fmt(r['net_margin'])} | {_fmt(r['gross_margin'])} | "
                         f"{_fmt(r['asset_turnover'])} | {_fmt(r['debt_ratio'])} | {_fmt(r['equity_multiplier'])} | {_fmt(r['rev_growth'])} |")
        lr = f.get("latest_report", {})
        lines.append(f"\n- 最新报告期（{lr.get('period')}，累计值仅供参考）：ROE {_fmt(lr.get('roe'))}%，净利率 {_fmt(lr.get('net_margin'))}%，负债率 {_fmt(lr.get('debt_ratio'))}%")

    eq = data.get("earnings_quality", {})
    lines.append("\n## 三、盈利质量校验（杜邦否决项原料）\n")
    if "error" in eq:
        lines.append(f"- {eq['error']}\n")
    else:
        lines.append(f"- 数据源：{eq['source']}\n")
        lines.append("| 年度 | 经营现金流 | 净利润 | OCF/净利 | 营收 | 应收 | 存货 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for r in eq.get("annual", []):
            lines.append(f"| {r['year']} | {_fmt(r['ocf'])} | {_fmt(r['net_profit'])} | {_fmt(r['ocf_np_ratio'])} | "
                         f"{_fmt(r['revenue'])} | {_fmt(r['receivable'])} | {_fmt(r['inventory'])} |")
        lines.append("\n| 年度 | 营收增速 | 应收增速 | 存货增速 |")
        lines.append("| --- | --- | --- | --- |")
        for r in eq.get("growth_check", []):
            lines.append(f"| {r['year']} | {_fmt(r['revenue_growth'])} | {_fmt(r['receivable_growth'])} | {_fmt(r['inventory_growth'])} |")

    p = data.get("peers", {})
    lines.append("\n## 四、同行估值比较（维度三原料，仅A股）\n")
    if "error" in p:
        lines.append(f"- {p['error']}\n")
    else:
        lines.append(f"- 数据源：{p['source']}；行业板块名：数据不足（本表即同行业可比公司集合，可直接用表中数据做横向对比）\n")
        lines.append("| 对象 | PE(TTM) | PE(远期E) | PB | PEG |")
        lines.append("| --- | --- | --- | --- | --- |")
        for item in ([p.get("company")] if p.get("company") else []) + ([p.get("industry_avg")] if p.get("industry_avg") else []) + (p.get("peers") or []):
            lines.append(f"| {item['name']}({_fmt(item['code'])}) | {_fmt(item['pe_ttm'])} | {_fmt(item['pe_forward'])} | {_fmt(item['pb'])} | {_fmt(item['peg'])} |")

    if data.get("data_gaps"):
        lines.append("\n## 五、数据缺口（必须按协议处理，禁止编造）\n")
        for g in data["data_gaps"]:
            lines.append(f"- {g}")
    path.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------- 主流程

def main(argv=None):
    """主流程：解析参数 -> 依次采集四个分区 -> 写出 JSON 与 Markdown。
    输入：argv - 命令行参数
    输出：进程退出码（0 成功，2 归一化失败，1 全部分区失败）
    """
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="三维基本面评价数据采集")
    parser.add_argument("--code", required=True, help="股票代码：603993 / 603993.SH / 00700 / 0700.HK / AAPL")
    parser.add_argument("--years", type=int, default=5, help="年度趋势年数（默认5）")
    parser.add_argument("--outdir", default=str(Path(__file__).resolve().parent.parent / "output"), help="输出目录")
    args = parser.parse_args(argv)

    info = normalize_code(args.code)
    if info is None:
        print(f"[error] cannot normalize code: {args.code}")
        return 2
    print(f"[info] market={info['market']} code={info['code']} em_symbol={info['em_symbol']}")

    data = {
        "meta": {
            "code": info["code"],
            "market": info["market"],
            "fetched_at": _dt.datetime.now().isoformat(timespec="seconds"),
        }
    }

    import akshare as ak
    data["meta"]["akshare_version"] = ak.__version__

    data["valuation"] = fetch_valuation(info)
    data["fundamentals"] = fetch_fundamentals(info, args.years)
    data["earnings_quality"] = fetch_earnings_quality(info, args.years)
    data["peers"] = fetch_peers(info)

    # 汇总数据缺口
    gaps = []
    for section in ("valuation", "fundamentals", "earnings_quality", "peers"):
        if isinstance(data[section], dict) and "error" in data[section]:
            gaps.append(f"{section}: {data[section]['error']}")
    data["data_gaps"] = gaps

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    json_path = outdir / f"{info['code']}_data.json"
    md_path = outdir / f"{info['code']}_data.md"
    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    write_markdown(info, data, md_path)

    print(f"[done] json -> {json_path}")
    print(f"[done] md   -> {md_path}")
    print(f"[info] data_gaps: {len(gaps)}")
    return 0 if not gaps or len(gaps) < 4 else 1


if __name__ == "__main__":
    sys.exit(main())
