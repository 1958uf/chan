"""生猪周期——官方数据自动抓取（hog/fetch_official.py）。

功能：从全国畜牧总站（nahs.org.cn，农业农村部直属官方机构）抓取两类权威数据：
      1. 季度产能：畜牧业监测统计文章 → 能繁母猪存栏（季度末值）
      2. 周度价格：畜产品和饲料集贸市场价格周报 → 仔猪/生猪/猪肉/玉米/豆粕/
         育肥猪配合饲料的全国平均价格（采集日值，元/公斤）
设计要点：
        - 只处理标题匹配固定模式的文章，提取用严格句式正则，失败整篇跳过（不猜数字）
        - 周度文章以正文"采集日为M月D日"确定数据日期（发布日仅作年份参照）
        - 按 (指标, 日期) 幂等入库；官方键与第三方键分开存（口径不同不互相覆盖）
        - 每次运行打印逐条结果并落盘日志（output/fetch_official_<日期>.log）供审计
用法（在仓库根目录执行）：
        CONDA_NO_PLUGINS=true conda run -n chan_py311 python extension/Cyclical_industries/hog/fetch_official.py
输出：写入 hog.db（source=官方·全国畜牧总站）；运行日志见 output/
"""
import datetime as dt
import re
import sys
import time
from pathlib import Path

import requests
from urllib.parse import urljoin

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
from common.db import CycleDB  # noqa: E402

DB_PATH = _HERE / "hog.db"
BASE = "https://www.nahs.org.cn/jcyj/"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
TIMEOUT = 25
GAP = 3.0  # 请求间隔（秒）：对官方站点保持礼貌

# 标题中的季度关键词 -> 季度末月日（季度产能文章）
QUARTER_MARKS = [
    ("一季度", "03-31"), ("上半年", "06-30"), ("二季度", "06-30"),
    ("前三季度", "09-30"), ("三季度", "09-30"), ("全年", "12-31"), ("年度", "12-31"),
]

# 周度价格文章：指标键名 -> (提取正则, 单位, 中文说明)
# 价格口径：全国 500 个县集贸市场和采集点的监测均价（元/公斤），与玄田的
# 出场价/批发价口径不同，因此用独立键存储，不与第三方序列混用
WEEKLY_PATTERNS = {
    "piglet_price_moa":   (r"全国仔猪平均价格([\d.]+)元/公斤", "元/kg", "仔猪价格·官方集贸（元/kg）"),
    "pig_price_moa":      (r"全国生猪平均价格([\d.]+)元/公斤", "元/kg", "生猪价格·官方集贸（元/kg）"),
    "pork_price_moa":     (r"全国猪肉平均价格([\d.]+)元/公斤", "元/kg", "猪肉价格·官方集贸（元/kg）"),
    "corn_price_moa":     (r"全国玉米平均价格([\d.]+)元/公斤", "元/kg", "玉米价格·官方集贸（元/kg）"),
    "soybean_meal_price_moa": (r"全国豆粕平均价格([\d.]+)元/公斤", "元/kg", "豆粕价格·官方集贸（元/kg）"),
    "fattening_feed_price_moa": (r"育肥猪配合饲料平均价格([\d.]+)元/公斤", "元/kg", "育肥猪配合饲料·官方（元/kg）"),
}


def _fetch(url):
    """带统一头的 GET 请求，返回 Response（编码已按页面实际编码解码）。"""
    r = requests.get(url, headers=UA, timeout=TIMEOUT, verify=False)
    r.encoding = r.apparent_encoding
    return r


def _article_body(r):
    """提取文章正文纯文本（去 script/style/标签，压缩空白）。"""
    html = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", "", r.text)
    body = re.sub(r"<[^>]+>", "", html)
    return re.sub(r"[ \t\r]+", "", body)


def _list_articles(list_url: str):
    """拉取指定栏目列表页，返回 [(url, title, 发布年月)] 列表。
    说明：标题优先取 <a title="..."> 属性——首页对子栏目文章的锚点文本是截断显示的
          （如"11月第1周畜产品和饲料集贸市..."），完整标题只在 title 属性中
    """
    from urllib.parse import urljoin
    r = _fetch(list_url)
    # 先匹配整个 <a> 标签，再分别提取 title 属性与锚点文本（title 属性优先）
    out = []
    for m in re.finditer(
            r'<a\s[^>]*href="(\.{0,2}/?(?:\w+/)?\d{6}/t\d{8}_\d+\.htm)"([^>]*)>([^<]*)</a>',
            r.text):
        href, attrs, text = m.group(1), m.group(2), m.group(3)
        tm = re.search(r'title="([^"]+)"', attrs)
        title = (tm.group(1) if tm else text).strip()
        if len(title) < 6:
            continue
        url = urljoin(list_url, href)
        ym = re.search(r"/(\d{6})/", url)
        year = int(ym.group(1)[:4]) if ym else dt.date.today().year
        out.append((url, title, year))
    return out


# ----------------------------- 季度产能（能繁母猪） -----------------------------

def _quarter_end_date(title: str, pub_year: int):
    """根据文章标题与发布年份推断数据对应的季度末日期（无法判断返回 None）。"""
    m = re.search(r"(20\d{2})年", title)
    year = int(m.group(1)) if m else pub_year
    for kw, md in QUARTER_MARKS:
        if kw in title:
            return f"{year}-{md}"
    return None


def fetch_quarterly(db, run_at, out):
    """抓取季度生产文章（挂在监测预警首页/工作信息栏目），提取能繁母猪存栏入库。"""
    n = 0
    for url, title, pub_year in _list_articles(BASE):
        if not any(kw in title for kw, _ in QUARTER_MARKS):
            continue
        if not any(k in title for k in ["畜牧", "生猪", "猪"]):
            continue
        qdate = _quarter_end_date(title, pub_year)
        if not qdate:
            continue
        time.sleep(GAP)
        try:
            body = _article_body(_fetch(url))
        except Exception as e:
            out.append(f"  [跳过] {title}：抓取失败 {type(e).__name__}")
            continue
        m = re.search(r"能繁母猪存栏([\d,]+(?:\.\d+)?)万头", body)
        if not m:
            out.append(f"  [跳过] {title}：正文未找到能繁数字（不猜）")
            continue
        value = float(m.group(1).replace(",", ""))
        db.upsert_many("sow_inventory", [{"date": qdate, "value": value}],
                       "万头", f"官方·全国畜牧总站({url})", run_at)
        db.log_fetch(run_at, "sow_inventory", "ok", 1, f"官方季度抓取：{title}")
        n += 1
        out.append(f"  [季度] {qdate} 能繁 {value} 万头 ← {title}")
    out.append(f"季度产能抓取完成：{n} 条")


# ----------------------------- 周度价格（集贸市场监测） -----------------------------

def _collect_date(body: str, pub_year: int):
    """从周度文章正文提取"采集日"作为数据日期。
    输入：body - 正文纯文本；pub_year - 发布年份（采集日只写月日，年份取发布年）
    输出：ISO 日期字符串或 None（跨年场景：1 月发布的 12 月数据年份会回退一年）
    """
    m = re.search(r"采集日为(\d{1,2})月(\d{1,2})日", body)
    if not m:
        return None
    month, day = int(m.group(1)), int(m.group(2))
    year = pub_year
    # 发布在 1 月而采集日为 11/12 月 → 数据属于上一年（跨年回退）
    if month >= 11 and pub_year == dt.date.today().year and dt.date.today().month <= 2:
        year -= 1
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError:
        return None


def fetch_weekly(db, run_at, out):
    """抓取周度集贸市场价格文章（挂在价格行情子栏目），提取六项价格指标入库。"""
    n = 0
    for url, title, pub_year in _list_articles(urljoin(BASE, "jghq/")):
        if "集贸市场价格" not in title:
            continue
        time.sleep(GAP)
        try:
            body = _article_body(_fetch(url))
        except Exception as e:
            out.append(f"  [跳过] {title}：抓取失败 {type(e).__name__}")
            continue
        cdate = _collect_date(body, pub_year)
        if not cdate:
            out.append(f"  [跳过] {title}：未找到采集日（不猜日期）")
            continue
        hit = {}
        for key, (pat, unit, name) in WEEKLY_PATTERNS.items():
            m = re.search(pat, body)
            if m:
                hit[key] = float(m.group(1))
        if not hit:
            out.append(f"  [跳过] {title}：未提取到任何指标（不猜）")
            continue
        for key, value in hit.items():
            unit, name = WEEKLY_PATTERNS[key][1], WEEKLY_PATTERNS[key][2]
            db.upsert_many(key, [{"date": cdate, "value": value}], unit,
                           f"官方·全国畜牧总站({url})", run_at)
            db.log_fetch(run_at, key, "ok", 1, f"官方周度抓取：{title}")
        n += 1
        out.append(f"  [周度] {cdate} ← {title}（{len(hit)} 项指标）")
    out.append(f"周度价格抓取完成：{n} 篇文章")


def main():
    """主入口：季度产能 + 周度价格两类官方数据抓取。"""
    run_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out = [f"官方数据抓取 @ {run_at}"]
    db = CycleDB(DB_PATH)
    try:
        out.append("=== 季度产能（能繁母猪） ===")
        fetch_quarterly(db, run_at, out)
        out.append("=== 周度价格（集贸市场监测） ===")
        fetch_weekly(db, run_at, out)
        out.append("=== 入库后各官方指标最新值 ===")
        for key in ["sow_inventory"] + list(WEEKLY_PATTERNS):
            lt = db.latest(key)
            out.append(f"  {key:28s} {'最新 ' + lt['date'] + ' = ' + str(lt['value']) if lt else '（无数据）'}")
    finally:
        db.close()
    report = "\n".join(out)
    print(report)
    log_path = _HERE / "output" / f"fetch_official_{run_at[:10].replace('-', '')}.log"
    log_path.parent.mkdir(exist_ok=True)
    log_path.write_text(report, encoding="utf-8")


if __name__ == "__main__":
    main()
