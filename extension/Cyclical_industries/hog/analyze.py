"""生猪周期——分析入口（hog/analyze.py）。

功能：读取 hog.db → 调用 rules.py 计算信号与阶段判定 → 生成数据包
      （JSON 机器可读 + Markdown 人可读），输出到 hog/output/。
设计：阶段判定完全由 rules.py 的确定性规则计算，本脚本不做任何自由裁量；
      SKILL 层（AI）只能解释数据包内容，不能修改结论。
用法（在仓库根目录执行）：
        CONDA_NO_PLUGINS=true conda run -n chan_py311 python extension/Cyclical_industries/hog/analyze.py
输出：hog/output/hog_cycle_YYYYMMDD.json 与 .md
"""
import datetime as dt
import json
import sys
from pathlib import Path
from typing import List

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))  # 使 common/ 与 hog/ 可导入
from common.db import CycleDB  # noqa: E402
from rules import (STRUCTURAL_NOTES, STAGE_DURATIONS, THRESHOLDS,  # noqa: E402
                   compute_signals, infer_stage, leading_interpretation)

DB_PATH = _HERE / "hog.db"
OUT_DIR = _HERE / "output"

# 参与分析的指标清单（与 fetch_data.py 对应）
INDICATORS = ["sow_inventory", "pig_corn_ratio", "pig_price", "pig_price_soozhu",
              "piglet_price", "piglet_price_moa", "gilt_price", "corn_price",
              "soybean_meal_price", "fattening_feed_price", "hog_index",
              "pig_inventory", "pig_slaughter", "pork_output",
              "pig_price_moa", "pork_price_moa", "corn_price_moa",
              "soybean_meal_price_moa", "fattening_feed_price_moa"]

INDICATOR_NAMES = {
    "sow_inventory": "能繁母猪存栏（万头）", "pig_corn_ratio": "猪粮比价",
    "pig_price": "外三元生猪均价（元/kg）", "pig_price_soozhu": "出栏均价·搜猪网（元/kg）",
    "piglet_price": "仔猪价格（元/kg）", "gilt_price": "二元母猪价格（元/kg）",
    "corn_price": "玉米价格（元/吨）", "soybean_meal_price": "豆粕价格（元/吨）",
    "fattening_feed_price": "育肥猪合料（元/kg）", "hog_index": "生猪市场价格指数（点）",
    "pig_inventory": "生猪存栏（万头）", "pig_slaughter": "生猪出栏（万头）",
    "pork_output": "猪肉产量（万吨）",
    "piglet_price_moa": "仔猪价格·官方集贸周度（元/kg）",
    "pig_price_moa": "生猪价格·官方集贸周度（元/kg）",
    "pork_price_moa": "猪肉价格·官方集贸周度（元/kg）",
    "corn_price_moa": "玉米价格·官方集贸周度（元/kg）",
    "soybean_meal_price_moa": "豆粕价格·官方集贸周度（元/kg）",
    "fattening_feed_price_moa": "育肥猪配合饲料·官方周度（元/kg）",
}


def _derive_ratio(data: dict) -> List[dict]:
    """官方猪粮比序列滞后时，用 生猪价(元/kg) ÷ 玉米价(元/kg) 派生补齐。
    功能：官方猪粮比为周频，存在序列停止更新的风险；两个日频成分序列（猪价/玉米价）
          通常更新及时，按"猪粮比 = 生猪价 / 玉米价"派生官方最新日期之后的比值
    输入：data - 指标序列字典
    输出：合并序列（官方值在前 + 派生值在后），派生段以 source 字段可追溯
    口径说明：发改委口径为生猪出场价/玉米批发价，派生值用现货价近似，存在小幅
          偏差——派生段仅用于"区间/趋势"判断，不用于精确阈值附近的关键判定
    """
    official = data.get("pig_corn_ratio", [])
    pig = data.get("pig_price", [])
    corn = data.get("corn_price", [])
    if not pig or not corn:
        return official
    # 玉米按日期建索引（元/吨 → 元/kg）
    from datetime import datetime
    corn_map = {r["date"]: r["value"] / 1000.0 for r in corn}
    last_official_date = official[-1]["date"] if official else "0000-00-00"
    daily = []
    for r in pig:
        if r["date"] <= last_official_date:
            continue
        # 玉米与猪价日期可能相差一天，向前回找最近的玉米价（≤3 天）
        for back in range(0, 4):
            d = datetime.strptime(r["date"], "%Y-%m-%d").date()
            key = (d - __import__("datetime").timedelta(days=back)).isoformat()
            if key in corn_map and corn_map[key] > 0:
                daily.append({"date": r["date"],
                              "value": round(r["value"] / corn_map[key], 2)})
                break
    # 按周采样（每 ISO 周取最后一个交易日），保持与官方序列同频，
    # 避免日频点混入导致"持续周数"等按点数计算的指标失真
    from datetime import timedelta
    weekly, week_end = [], None
    for r in daily:
        d = datetime.strptime(r["date"], "%Y-%m-%d").date()
        we = d + timedelta(days=(6 - d.weekday()))  # 本周日
        if we != week_end:
            weekly.append(r)
            week_end = we
        else:
            weekly[-1] = r  # 同周覆盖为最后一日
    return official + weekly


def build_pack(allow_stale_sow: bool = False) -> dict:
    """生成完整周期判定数据包。
    输入：allow_stale_sow - 是否豁免能繁数据过期（默认严格拒绝）
    输出：数据包字典（快照 + 信号 + 阶段判定含条件明细 + 结构修正 + 阈值登记）
    """
    db = CycleDB(DB_PATH)
    try:
        data = {k: db.series(k) for k in INDICATORS}
        last_fetch = {k: db.last_fetch(k) for k in INDICATORS}
    finally:
        db.close()

    # 官方猪粮比滞后时用成分序列派生补齐（口径说明见函数注释）
    official_ratio = data.get("pig_corn_ratio", [])
    data["pig_corn_ratio"] = _derive_ratio(data)
    ratio_derived_note = None
    if len(data["pig_corn_ratio"]) > len(official_ratio):
        ratio_derived_note = (f"官方猪粮比序列截至 {official_ratio[-1]['date']}，"
                              f"其后 {len(data['pig_corn_ratio']) - len(official_ratio)} 个交易日为派生值"
                              f"（生猪价/玉米价现货口径，与发改委批发价口径存在小幅偏差）")

    today = dt.date.today()
    sig = compute_signals(data, today, allow_stale_sow=allow_stale_sow)
    stage = infer_stage(sig)
    lead = leading_interpretation(sig)
    if ratio_derived_note:
        if sig.get("ratio"):
            sig["ratio"]["derived_note"] = ratio_derived_note

    # 数据快照（每指标最新值 + 日期，供报告引用）
    snapshot = {}
    for k in INDICATORS:
        if data[k]:
            snapshot[k] = {"name": INDICATOR_NAMES[k],
                           "latest": data[k][-1]["value"],
                           "date": data[k][-1]["date"],
                           "points": len(data[k]),
                           "first_date": data[k][0]["date"]}
        else:
            snapshot[k] = {"name": INDICATOR_NAMES[k], "latest": None,
                           "note": "无数据（见 fetch_log）"}

    return {
        "pack_type": "hog_cycle",
        "generated_at": today.isoformat(),
        "allow_stale_sow": allow_stale_sow,
        "snapshot": snapshot,
        "signals": sig,
        "stage": {"name": stage["stage"], "confidence": stage["confidence"],
                  "duration_norm": STAGE_DURATIONS.get(
                      next((s for s in STAGE_DURATIONS if s in stage["stage"]), ""),
                      "—"),
                  "detail": stage["detail"],
                  "counter_evidence": stage["counter_evidence"],
                  "invalidation": stage["invalidation"],
                  "waived_note": stage.get("waived_note", ""),
                  "note": stage.get("note", "")},
        "leading_interpretation": lead,
        "structural_notes": [{"topic": t, "content": c} for t, c in STRUCTURAL_NOTES],
        "thresholds": THRESHOLDS,
        "last_fetch": {k: (v or {}).get("run_at") for k, v in last_fetch.items()},
    }


def render_md(pack: dict) -> str:
    """将数据包渲染为 Markdown 数据文档。
    输入：pack - build_pack 输出
    输出：Markdown 文本（SKILL 层与人工复核共用）
    """
    lines = []
    lines.append("# 生猪周期判定数据包")
    lines.append("")
    lines.append(f"> 生成时间：{pack['generated_at']} ｜ 数据源：hog.db ｜ "
                 "结论由确定性规则计算（rules.py），AI 层只解释不判断")
    lines.append("")

    lines.append("## 一、阶段判定")
    lines.append("")
    st = pack["stage"]
    lines.append(f"- **当前阶段：{st['name']}**（置信度：{st['confidence']}）")
    if st["duration_norm"] != "—":
        lines.append(f"- 手册标准时长：{st['duration_norm']}")
    if st.get("waived_note"):
        lines.append(f"- **⚠ 数据豁免警示：{st['waived_note']}**")
    if st["note"]:
        lines.append(f"- 判定说明：{st['note']}")
    lines.append("")

    lines.append("### 条件明细")
    lines.append("")
    for stage_name, d in st["detail"].items():
        mark = "**[候选]**" if d["all_required"] else "-"
        lines.append(f"{mark} **{stage_name}**（必要 {sum(1 for c in d['required'] if c['met'])}"
                     f"/{len(d['required'])}，支持 {d['support_met']}/{len(d['support'])}）")
        for c in d["required"]:
            lines.append(f"   - 必要·{'满足' if c['met'] else '未满足'}：{c['evidence']}")
        for c in d["support"]:
            lines.append(f"   - 支持·{'满足' if c['met'] else '未满足'}：{c['evidence']}")
        lines.append("")

    if pack["leading_interpretation"]:
        lines.append("## 二、领先信号解释（能繁母猪）")
        lines.append("")
        lines.append(pack["leading_interpretation"])
        lines.append("")

    lines.append("## 三、核心数据快照")
    lines.append("")
    lines.append("| 指标 | 最新值 | 数据日期 | 序列长度 |")
    lines.append("|---|---|---|---|")
    for k, v in pack["snapshot"].items():
        if v["latest"] is not None:
            lines.append(f"| {v['name']} | {v['latest']} | {v['date']} | "
                         f"{v['points']} 点（自 {v['first_date']}） |")
        else:
            lines.append(f"| {v['name']} | 无数据 | — | — |")
    lines.append("")

    if pack["stage"]["counter_evidence"]:
        lines.append("## 四、反方证据（必须正视）")
        lines.append("")
        for c in pack["stage"]["counter_evidence"]:
            lines.append(f"- {c}")
        lines.append("")

    if pack["stage"]["invalidation"]:
        lines.append("## 五、失效条件（本判定的作废条件）")
        lines.append("")
        for c in pack["stage"]["invalidation"]:
            lines.append(f"- {c}")
        lines.append("")

    lines.append("## 六、结构性修正声明")
    lines.append("")
    for n in pack["structural_notes"]:
        lines.append(f"- **{n['topic']}**：{n['content']}")
    lines.append("")
    lines.append("## 七、阈值登记（变更须更新 rules.py 来源注释）")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(pack["thresholds"], ensure_ascii=False, indent=2))
    lines.append("```")
    return "\n".join(lines)


def main():
    """主入口：生成数据包并落盘。
    参数：--allow-stale-sow 豁免能繁数据过期（置信度封顶"低"，报告强制标注）
    """
    import argparse
    parser = argparse.ArgumentParser(description="生猪周期判定数据包生成")
    parser.add_argument("--allow-stale-sow", action="store_true",
                        help="豁免能繁数据过期（默认严格拒绝；豁免后置信度强制封顶'低'）")
    args = parser.parse_args()

    OUT_DIR.mkdir(exist_ok=True)
    pack = build_pack(allow_stale_sow=args.allow_stale_sow)
    tag = pack["generated_at"].replace("-", "") + ("_wsow" if args.allow_stale_sow else "")
    json_path = OUT_DIR / f"hog_cycle_{tag}.json"
    md_path = OUT_DIR / f"hog_cycle_{tag}.md"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(pack, f, ensure_ascii=False, indent=2, default=str)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(render_md(pack))
    print(f"数据包已生成：{json_path}")
    print(f"             {md_path}")
    print(f"阶段判定：{pack['stage']['name']}（置信度 {pack['stage']['confidence']}）")


if __name__ == "__main__":
    main()
