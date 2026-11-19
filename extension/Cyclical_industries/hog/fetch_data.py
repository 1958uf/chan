"""生猪周期——核心数据拉取脚本（hog/fetch_data.py）。

功能：从 akshare 权威公开接口拉取猪周期核心指标，统一落库到本目录 hog.db。
      覆盖《周期性行业全景投资观察手册》3.1 节生猪养殖的核心量化指标（可拉取部分）：
        领先：能繁母猪存栏（月/季）、仔猪价格、二元母猪价格
        同步：外三元生猪均价（含搜猪网双源交叉验证）、猪粮比价、玉米/豆粕/育肥料价格
        滞后：生猪存栏、生猪出栏、猪肉产量（季/年）
        补充：行情宝生猪市场价格指数
数据来源（均为公开权威渠道的聚合）：
        玄田数据 zhujia.zhuwang.com.cn（能繁/猪粮比等，源头为农业农村部/统计局/发改委）
        搜猪网 soozhu.com（全国均价等）、行情宝 hqb.nxin.com（指数）
设计要点：
        - 每指标独立 try/except，单指标失败不影响其他指标
        - 所有接口带重试（2 次）与请求间隔 1 秒，避免限流
        - 空值/零值一律不写库（缺数据记日志，不造假）
        - 按 (指标, 日期) 唯一写入，重复执行幂等，只更新不重复
用法（在仓库根目录执行）：
        CONDA_NO_PLUGINS=true conda run -n chan_py311 python extension/Cyclical_industries/hog/fetch_data.py
输出：hog.db 的 indicator_raw / fetch_log 表；控制台打印各指标拉取概况
"""
import datetime as dt
import sys
import time
import traceback
from pathlib import Path

import akshare as ak

# 以脚本位置锚定项目内路径（无论从哪个目录启动都正确）
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))  # 使 common/ 可导入
from common.db import CycleDB  # noqa: E402

DB_PATH = _HERE / "hog.db"
_REQUEST_GAP = 1.0   # 接口间请求间隔（秒），对数据源保持礼貌
_MAX_RETRY = 2       # 单接口最大重试次数（不含首次）


def _retry_call(fn, *args, **kwargs):
    """带重试的接口调用。
    功能：调用 akshare 接口，失败时间隔递增重试，全部失败返回 None
    输入：fn - 接口函数；args/kwargs - 接口参数
    输出：成功返回 DataFrame，失败返回 None
    """
    for attempt in range(_MAX_RETRY + 1):
        try:
            df = fn(*args, **kwargs)
            time.sleep(_REQUEST_GAP)
            if df is None:
                return None
            return df if len(df) > 0 else None
        except Exception:
            if attempt == _MAX_RETRY:
                return None
            time.sleep(_REQUEST_GAP * (attempt + 1))
    return None


def _norm_rows(df, date_col, value_col, date_fmt="%Y-%m-%d"):
    """DataFrame -> [{'date','value'}] 统一格式。
    输入：df - 数据帧；date_col/value_col - 日期与数值列名；date_fmt - 日期解析格式
    输出：行列表（日期统一为 ISO 字符串；无法解析或空值的行丢弃）
    """
    rows = []
    for _, r in df.iterrows():
        d, v = r[date_col], r[value_col]
        if v is None or d is None:
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if v == 0:
            continue  # 聚合源未更新的占位零值一律不写
        # 日期可能是 datetime.date / str / Timestamp，统一转 ISO
        if isinstance(d, dt.datetime):
            iso = d.date().isoformat()
        elif isinstance(d, dt.date):
            iso = d.isoformat()
        else:
            try:
                iso = dt.datetime.strptime(str(d), date_fmt).date().isoformat()
            except ValueError:
                continue
        rows.append({"date": iso, "value": v})
    return rows


def _parse_capacity_period(p: str):
    """解析"生猪产能"接口的混合周期字符串为月末日期。
    输入：p - 周期文本，三种形态："2023"（年度）、"2025年一季度（末）"（季度）、"2025年10月"（月度）
    输出：ISO 日期字符串（取该周期最末一天）或 None（无法解析）
    """
    p = str(p).strip()
    quarter_end = {"一": "03-31", "二": "06-30", "三": "09-30", "四": "12-31"}
    if "季度" in p:  # 季度：取季末
        year = p[:4]
        for q, md in quarter_end.items():
            if f"{q}季度" in p:
                return f"{year}-{md}"
        return None
    if "年" in p and "月" in p:  # 月度：取月末
        y, m = p.split("年")
        m = m.replace("月", "").strip()
        if not (y.isdigit() and m.isdigit()):
            return None
        y, m = int(y), int(m)
        if not (1 <= m <= 12):
            return None
        # 计算该月最后一天
        if m == 12:
            nxt = dt.date(y + 1, 1, 1)
        else:
            nxt = dt.date(y, m + 1, 1)
        return (nxt - dt.timedelta(days=1)).isoformat()
    if p.isdigit() and len(p) == 4:  # 年度：取年末
        return f"{p}-12-31"
    return None


def fetch_capacity(db, run_at):
    """拉取"生猪产能"（能繁母猪存栏 / 生猪存栏 / 生猪出栏 / 猪肉产量）。
    说明：该接口为混合频率——年度 + 季度（四列全有）+ 月度（仅能繁有值，其余列为 0 占位）；
          拆为 4 个指标分别落库；零值占位不写库
    """
    df = _retry_call(ak.futures_hog_supply, symbol="生猪产能")
    if df is None:
        db.log_fetch(run_at, "sow_inventory", "fail", 0, "生猪产能接口拉取失败")
        return
    mapping = [("能繁母猪存栏", "sow_inventory", "万头"),
               ("生猪存栏", "pig_inventory", "万头"),
               ("生猪出栏", "pig_slaughter", "万头"),
               ("猪肉产量", "pork_output", "万吨")]
    for col, key, unit in mapping:
        rows = []
        for _, r in df.iterrows():
            iso = _parse_capacity_period(r["周期"])
            v = r.get(col)
            if iso is None or v is None:
                continue
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
            if v == 0:
                continue
            rows.append({"date": iso, "value": v})
        n = db.upsert_many(key, rows, unit, "futures_hog_supply(生猪产能)", run_at)
        db.log_fetch(run_at, key, "ok" if n else "empty", n)


def fetch_simple(db, run_at, key, unit, source, fn, date_col, value_col, *args, **kwargs):
    """通用简单序列拉取（date/value 两列结构的接口）。
    输入：key/unit/source - 指标键名/单位/来源名；fn - 接口函数；date_col/value_col - 列名
    输出：无（直接落库并记日志）
    """
    try:
        df = _retry_call(fn, *args, **kwargs)
        if df is None:
            db.log_fetch(run_at, key, "fail", 0, f"{source} 拉取失败或空数据")
            return
        rows = _norm_rows(df, date_col, value_col)
        n = db.upsert_many(key, rows, unit, source, run_at)
        db.log_fetch(run_at, key, "ok" if n else "empty", n)
    except Exception as e:
        db.log_fetch(run_at, key, "fail", 0, f"{type(e).__name__}: {str(e)[:100]}")


def main():
    """主入口：依次拉取全部指标并落库。
    输入：无（参数内置）
    输出：控制台打印每个指标的写入概况；数据写入 hog.db
    """
    run_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db = CycleDB(DB_PATH)
    print(f"生猪周期数据拉取 @ {run_at}")
    print("=" * 60)
    try:
        # 产能四指标（混合频率，单独处理）
        fetch_capacity(db, run_at)
        print("[产能] sow_inventory / pig_inventory / pig_slaughter / pork_output 完成")

        # 周频：猪粮比价（发改委预案口径的官方利润代理指标）
        fetch_simple(db, run_at, "pig_corn_ratio", "比值", "futures_hog_supply(猪粮比价)",
                     ak.futures_hog_supply, "date", "value", symbol="猪粮比价")
        print("[猪粮比] pig_corn_ratio 完成")

        # 日频：生猪价格（主源 玄田 + 交叉验证源 搜猪网）
        fetch_simple(db, run_at, "pig_price", "元/kg", "futures_hog_core(外三元)",
                     ak.futures_hog_core, "date", "value", symbol="外三元")
        fetch_simple(db, run_at, "pig_price_soozhu", "元/kg", "spot_hog_year_trend_soozhu",
                     ak.spot_hog_year_trend_soozhu, "日期", "价格")
        print("[猪价] pig_price（主源）+ pig_price_soozhu（交叉验证源）完成")

        # 日频：仔猪价格、二元母猪价格（补栏意愿的领先观察）
        fetch_simple(db, run_at, "piglet_price", "元/kg", "futures_hog_cost(仔猪价格)",
                     ak.futures_hog_cost, "date", "value", symbol="仔猪价格")
        fetch_simple(db, run_at, "gilt_price", "元/kg", "futures_hog_cost(二元母猪价格)",
                     ak.futures_hog_cost, "date", "value", symbol="二元母猪价格")
        print("[仔猪/母猪] piglet_price / gilt_price 完成")

        # 日频：饲料原料（成本侧）
        fetch_simple(db, run_at, "corn_price", "元/吨", "futures_hog_cost(玉米)",
                     ak.futures_hog_cost, "date", "value", symbol="玉米")
        fetch_simple(db, run_at, "soybean_meal_price", "元/吨", "futures_hog_cost(豆粕)",
                     ak.futures_hog_cost, "date", "value", symbol="豆粕")
        fetch_simple(db, run_at, "fattening_feed_price", "元/kg", "spot_mixed_feed_soozhu",
                     ak.spot_mixed_feed_soozhu, "日期", "价格")
        print("[饲料] corn_price / soybean_meal_price / fattening_feed_price 完成")

        # 日频：行情宝生猪市场价格指数（含市场预期信息）
        fetch_simple(db, run_at, "hog_index", "点", "index_hog_spot_price",
                     ak.index_hog_spot_price, "日期", "指数")
        print("[指数] hog_index 完成")
    except Exception:
        traceback.print_exc()
    finally:
        # 打印各指标最新一条，供快速核对
        print("=" * 60)
        for key in ["sow_inventory", "pig_corn_ratio", "pig_price", "pig_price_soozhu",
                    "piglet_price", "gilt_price", "corn_price", "soybean_meal_price",
                    "fattening_feed_price", "hog_index", "pig_inventory",
                    "pig_slaughter", "pork_output"]:
            lt = db.latest(key)
            if lt:
                print(f"  {key:24s} 最新 {lt['date']} = {lt['value']}")
            else:
                print(f"  {key:24s} （无数据）")
        db.close()


if __name__ == "__main__":
    main()
