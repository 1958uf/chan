"""生猪周期——官方数据人工导入工具（hog/import_manual.py）。

功能：当第三方聚合源（玄田/搜猪）断供或滞后时，将人工从官方渠道摘录的数据点
      导入 hog.db，与自动拉取的数据共用同一张表（source 字段区分来源，官方值
      按 (指标, 日期) 唯一约束自然覆盖同日期的转载值）。
数据来源要求：只接受官方渠道摘录——全国畜牧总站（nahs.org.cn）、农业农村部
      畜牧兽医局、国家统计局、发改委价格监测中心；每行必须在 CSV 中注明来源。
输入：CSV 文件（默认本目录 manual_data.csv），UTF-8，表头与示例：
        indicator,date,value,unit,source
        sow_inventory,2026-09-30,3602,万头,官方·全国畜牧总站2026Q3季报文章
用法（在仓库根目录执行）：
        CONDA_NO_PLUGINS=true conda run -n chan_py311 python extension/Cyclical_industries/hog/import_manual.py
输出：导入行数与各指标最新值；数据写入 hog.db（可幂等重复执行）
"""
import csv
import datetime as dt
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
from common.db import CycleDB  # noqa: E402

DB_PATH = _HERE / "hog.db"
CSV_PATH = _HERE / "manual_data.csv"

# 允许导入的指标白名单（防止拼写错误污染数据库）
ALLOWED_INDICATORS = {
    "sow_inventory", "pig_corn_ratio", "pig_price", "piglet_price", "gilt_price",
    "corn_price", "soybean_meal_price", "fattening_feed_price", "hog_index",
    "pig_inventory", "pig_slaughter", "pork_output",
}


def main():
    """主入口：读取 CSV 并导入官方数据点。"""
    if not CSV_PATH.exists():
        print(f"未找到 {CSV_PATH}")
        return
    db = CycleDB(DB_PATH)
    run_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    n_ok, n_skip = 0, 0
    with open(CSV_PATH, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            ind = (row.get("indicator") or "").strip()
            date = (row.get("date") or "").strip()
            try:
                value = float(row.get("value"))
            except (TypeError, ValueError):
                print(f"  [跳过] {row} 值非法")
                n_skip += 1
                continue
            if ind not in ALLOWED_INDICATORS:
                print(f"  [跳过] 指标 {ind} 不在白名单")
                n_skip += 1
                continue
            source = (row.get("source") or "人工·官方渠道").strip()
            unit = (row.get("unit") or "").strip()
            db.upsert_many(ind, [{"date": date, "value": value}], unit, source, run_at)
            db.log_fetch(run_at, ind, "ok", 1, f"人工导入：{source}")
            n_ok += 1
            print(f"  [导入] {ind} @ {date} = {value}（{source}）")
    print(f"完成：导入 {n_ok} 条，跳过 {n_skip} 条")
    for key in ["sow_inventory", "pig_corn_ratio", "pig_price"]:
        lt = db.latest(key)
        if lt:
            print(f"  {key:20s} 最新 {lt['date']} = {lt['value']}")
    db.close()


if __name__ == "__main__":
    main()
