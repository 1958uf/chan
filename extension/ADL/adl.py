# -*- coding: utf-8 -*-
"""
腾落线 ADL / 涨跌比率 ADR / 超买超卖 OBOS 命令行观察器
======================================================

公式：
    ADL(今日) = ADL(昨日) + (当日上涨家数 - 当日下跌家数)
        —— 逐日累加的曲线，看趋势、看与指数的背离（核心用法）
    ADR(N)  = N日上涨家数移动总和 / N日下跌家数移动总和
        —— 围绕 1 波动的比值，看 N 周期多空广度强弱
    OBOS(N) = N日上涨家数移动总和 - N日下跌家数移动总和
        —— N 日滚动差值
    单日涨跌比 = 当日上涨家数 / 当日下跌家数
        —— 瞬时广度，噪音大，只看当天情绪

含义（经验参考，非精确预测）：
    - 指数创新高 + ADL 同步创新高   上涨有广度支撑，趋势健康
    - 指数创新高 + ADL 未创新高     顶背离：广度衰竭，警惕诱多
    - 指数创新低 + ADL 未创新低     底背离：杀跌广度衰竭，关注修复
    - ADR > 1 近 N 日上涨家数占优；< 1 下跌家数占优
      （>1.5 超买 / <0.5 超卖为传统经验参考，A 股不能硬套）

说明：
    - ADL/ADR 只统计涨跌家数，完全不看成交量，专门监测"参与上涨的
      股票队伍规模"有没有跟上指数，不受个股成交大小影响；
    - ADL 是累加值，绝对水平取决于统计窗口起点，没有固定超买超卖阈值，
      只看趋势方向和与指数的同步性；本工具从"历史交易日数"窗口首日起累计；
    - 平盘（涨跌幅为 0）与停牌个股不计入上涨、下跌；
    - 大量一字涨停/一字跌停会令涨跌家数失真，工具统计一字板数量并提示。

数据来源（均为公开行情接口，仅供个人研究参考）：
    1. 指数/个股日K线（前复权，用于计算涨跌幅）：腾讯行情接口
    2. 中证系指数成分股（如科创50、中证500）：中证指数官网 xls 文件
    3. 国证系指数成分股（如创业板指、深证成指）：国证指数官网 xlsx 文件
    4. 市场板块全量股票列表（如上证指数=全部沪A股）：腾讯行情排行榜接口

使用方式：首次运行批量拉取成分股日K线并缓存到本地 cache 目录，
之后每日增量更新（当日收盘后同步过一次即自动跳过联网）。
"""

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from io import BytesIO
from pathlib import Path

import httpx
import xlrd
from openpyxl import load_workbook

# ----------------------------- 路径与常量 -----------------------------

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
CACHE_DIR = APP_DIR / "cache"

# 腾讯行情：日K线（前复权，含当日实时未定型K线），单次最多约400根
QQ_KLINE_URL = (
    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
)
# 腾讯行情：排行榜（用于枚举全市场股票列表，分页每页200只）
QQ_BOARD_URL = "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
# 中证指数官网：成分股 xls（如科创50、中证500）
CSINDEX_CONS_URL = (
    "https://oss-ch.csindex.com.cn/static/"
    "html/csindex/public/uploads/file/autofile/cons/{code}cons.xls"
)
# 国证指数官网：成分股 xlsx（如创业板指、深证成指）
CNINDEX_CONS_URL = "https://www.cnindex.com.cn/sample-detail/download-history"

# 收盘后K线即定型；15:05 之后视为当日数据已最终
MARKET_CLOSE_TIME = "15:05"

# ADR 信号分档阈值（传统经验参考值，A 股只做情绪提示，不能硬套）
ADR_BANDS = [
    (0.5, "广度超卖·极端弱势"),
    (0.8, "广度偏弱"),
    (1.2, "广度均衡"),
    (1.5, "广度偏强"),
    (float("inf"), "广度超买·情绪过热"),
]

# 背离判定的相对阈值（过滤千分之几级别的噪声，避免误报"创新高"）
IDX_NEW_EXTREME_EPS = 0.001  # 指数后段高/低点需超过前段 0.1% 才算有效刷新
ADL_FAIL_EPS = 0.005  # ADL 需落后前段对应值 0.5% 以上才算"未跟上"

# 一字板判定：全天最高价=最低价且涨跌幅绝对值达到该阈值（覆盖 ST 5% 及以上板）
LIMIT_ONLY_MOVE_EPS = 4.8

# 一字板失真提示阈值：一字板家数占当日有效个股比例超过该值时告警
DISTORTION_WARN_RATIO = 0.03


# ----------------------------- 配置与工具 -----------------------------


def load_config():
    """功能：读取并校验配置文件。
    输入：无（读取 config.json）。
    输出：配置字典；文件缺失或格式错误时打印提示并退出。
    """
    if not CONFIG_PATH.exists():
        print("[错误] 缺少配置文件：%s" % CONFIG_PATH)
        sys.exit(1)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (ValueError, OSError) as exc:
        print("[错误] 配置文件解析失败：%s" % exc)
        sys.exit(1)


def adr_label(value):
    """功能：根据 ADR 数值给出广度强弱分档文字。
    输入：浮点数值，或 None（数据不足/下跌家数为零）。
    输出：分档描述字符串；阈值为传统经验参考值。
    """
    if value is None:
        return "数据不足"
    for upper, text in ADR_BANDS:
        if value < upper:
            return text
    return ADR_BANDS[-1][1]


def parse_float(text):
    """功能：安全地把接口字段转成浮点数。
    输入：字符串或数字（可能为 "-" 等无效占位）。
    输出：浮点数；无法解析时返回 None。
    """
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def to_symbol(code):
    """功能：把6位股票代码转换为腾讯行情代码（带交易所前缀）。
    输入：6位股票代码。
    输出：如 600519 -> "sh600519"，300750 -> "sz300750"。
    规则：6/9 开头为沪市，其余（0/3开头）为深市。仅用于股票。
    """
    return ("sh" if code[0] in ("6", "9") else "sz") + code


def to_index_symbol(code):
    """功能：把6位指数代码转换为腾讯行情代码（带交易所前缀）。
    输入：6位指数代码。
    输出：如 000001 -> "sh000001"（上证指数），399006 -> "sz399006"。
    规则：指数与股票不同，000/950 开头是中证/上证系列（沪市），
          399 开头是深证/国证系列（深市）。
    """
    return ("sz" if code.startswith("39") else "sh") + code


# ----------------------------- HTTP 客户端 -----------------------------


class Fetcher:
    """带重试的 HTTP 客户端（每线程独立连接，失败自动换新连接重试）。"""

    def __init__(self, retries=5, timeout=15):
        """功能：初始化客户端；输入：重试次数与超时秒数；输出：Fetcher 实例。"""
        self.retries = retries
        self.timeout = timeout
        # 每个工作线程持有独立客户端，避免并发换新连接时的竞态
        self._local = threading.local()
        # 请求统计：{尝试次数: 出现次数}（0 表示最终失败），用于诊断接口稳定性
        self.stats = {}
        self._stats_lock = threading.Lock()

    def _new_client(self):
        """功能：创建 HTTP 客户端；输入：无；输出：httpx.Client。"""
        return httpx.Client(
            timeout=self.timeout,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=16),
            headers={"User-Agent": "Mozilla/5.0"},
        )

    def _client(self):
        """功能：获取当前线程的客户端（懒创建）；输入：无；输出：httpx.Client。"""
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._new_client()
            self._local.client = client
        return client

    def get(self, url, params=None):
        """功能：带退避重试的 GET 请求。
        输入：URL 与查询参数。
        输出：httpx.Response；重试耗尽后抛出最后一次异常。
        """
        last_exc = None
        for attempt in range(1, self.retries + 1):
            try:
                response = self._client().get(url, params=params)
                response.raise_for_status()
                with self._stats_lock:
                    self.stats[attempt] = self.stats.get(attempt, 0) + 1
                return response
            except (httpx.HTTPError, OSError) as exc:
                last_exc = exc
                # 疑似被掐断的连接直接丢弃，下轮用全新连接重试
                try:
                    self._local.client.close()
                except Exception:
                    pass
                self._local.client = None
                time.sleep(min(0.4 * attempt, 3.0))
        with self._stats_lock:
            self.stats[0] = self.stats.get(0, 0) + 1  # 0 表示最终失败
        raise last_exc

    def get_json(self, url, params=None):
        """功能：GET 并解析 JSON；输入：URL 与参数；输出：JSON 对象。"""
        return self.get(url, params=params).json()

    def close(self):
        """功能：释放当前线程连接；输入：无；输出：无。"""
        client = getattr(self._local, "client", None)
        if client is not None:
            client.close()
            self._local.client = None


# ----------------------------- 行情数据获取 -----------------------------


def fetch_kline(fetcher, symbol, count):
    """功能：取证券（股票或指数）最近 N 根前复权日K线。
    输入：带交易所前缀的行情代码（如 "sh600519"）、K线根数。
    输出：[(日期, 收盘价, 最高价, 最低价, 成交量手, 涨跌幅%)] 列表，按日期升序；
          首根无前收盘无法算涨跌幅，已剔除；失败抛异常。
    说明：前复权口径下相邻收盘价之比即真实日涨跌幅，可正确处理除权除息；
          最高价=最低价用于识别一字涨停/跌停板。
    """
    params = {"param": "%s,day,,,%d,qfq" % (symbol, count)}
    payload = fetcher.get_json(QQ_KLINE_URL, params=params)
    node = (payload.get("data") or {}).get(symbol) or {}
    raw_rows = node.get("qfqday") or node.get("day") or []
    rows = []
    prev_close = None
    for raw in raw_rows:
        # 腾讯K线字段：[日期, 开盘, 收盘, 最高, 最低, 成交量, ...]
        if len(raw) < 6:
            continue
        date = str(raw[0])
        close = parse_float(raw[2])
        high = parse_float(raw[3])
        low = parse_float(raw[4])
        volume = parse_float(raw[5])
        if close is None or volume is None:
            continue
        if prev_close is not None and prev_close > 0:
            pct = (close / prev_close - 1.0) * 100.0
            rows.append((date, close, high, low, volume, pct))
        prev_close = close
    return rows


def fetch_board_codes(fetcher, board_code, exchange_prefixes, code_prefixes=None):
    """功能：从腾讯排行榜分页枚举市场板块的全部股票代码。
    输入：板块代码（如 "aStock" 全部A股）、交易所前缀列表（如 ["sh"]）、
          可选的6位代码前缀过滤（如 ["600","601","603","605","688","689"]）。
    输出：6位股票代码排序列表。
    """
    codes = []
    offset, total = 0, None
    while total is None or offset < total:
        params = {
            "_appver": "11.17.0",
            "board_code": board_code,
            "sort_type": "price",
            "direct": "down",
            "offset": offset,
            "count": 200,
        }
        data = fetcher.get_json(QQ_BOARD_URL, params=params).get("data") or {}
        rank_list = data.get("rank_list") or []
        if not rank_list:
            break
        for item in rank_list:
            full_code = str(item.get("code") or "")
            # code 形如 "sh600000"，先按交易所前缀过滤
            if not any(full_code.startswith(prefix) for prefix in exchange_prefixes):
                continue
            digit = full_code[2:]
            if len(digit) != 6 or not digit.isdigit():
                continue
            if code_prefixes and not digit.startswith(tuple(code_prefixes)):
                continue
            codes.append(digit)
        total = data.get("total", 0)
        offset += 200
    return sorted(set(codes))


def fetch_csindex_cons(fetcher, index_code):
    """功能：取中证指数官网的成分股代码（科创50、中证500等）。
    输入：6位指数代码（如 000688）。
    输出：6位股票代码列表。
    """
    url = CSINDEX_CONS_URL.format(code=index_code)
    content = fetcher.get(url).content
    sheet = xlrd.open_workbook(file_contents=content).sheet_by_index(0)
    # 表头为：日期、指数代码、指数名称、英文名、品种代码、品种名称……
    codes = []
    for row_index in range(1, sheet.nrows):
        cell = sheet.cell_value(row_index, 4)  # 第5列：品种代码
        code = str(cell).split(".")[0].zfill(6)
        if code.isdigit():
            codes.append(code)
    return sorted(set(codes))


def fetch_cnindex_cons(fetcher, index_code):
    """功能：取国证指数官网的成分股代码（创业板指、深证成指等）。
    输入：6位指数代码（如 399006）。
    输出：6位股票代码列表。
    """
    response = fetcher.get(CNINDEX_CONS_URL, params={"indexcode": index_code})
    # 该文件的 dimensions 元数据不规范，read_only 模式会读出行错位，需完整加载
    sheet = load_workbook(BytesIO(response.content)).worksheets[0]
    codes = []
    for row_index, row in enumerate(sheet.iter_rows(values_only=True)):
        if row_index == 0:
            continue  # 跳过表头
        code = str(row[1]) if len(row) > 1 and row[1] else ""  # 第2列：样本代码
        code = code.split(".")[0].zfill(6)
        if code.isdigit():
            codes.append(code)
    return sorted(set(codes))


# ----------------------------- 本地缓存 -----------------------------


def read_json(path, default=None):
    """功能：读取 JSON 缓存文件；输入：路径；输出：内容或默认值。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, payload):
    """功能：原子性写入 JSON 缓存文件；输入：路径与内容；输出：无。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    tmp_path.replace(path)


# ----------------------------- 指数数据装配 -----------------------------


class IndexData:
    """单个指数的成分、行情缓存与每日涨跌家数装配。"""

    def __init__(self, fetcher, cfg, index_cfg):
        """功能：初始化；输入：Fetcher、全局配置、指数配置；输出：实例。"""
        self.fetcher = fetcher
        self.cfg = cfg
        self.index_cfg = index_cfg
        self.key = index_cfg["代码"]
        self.hist_dir = CACHE_DIR / ("hist_%s" % self.key)
        self.cons_path = CACHE_DIR / ("cons_%s.json" % self.key)
        self.meta_path = self.hist_dir / "meta.json"
        # 单次请求的K线根数：覆盖历史窗口并留余量（腾讯单次上限约400根）
        self.kline_count = min(400, int(cfg.get("历史交易日数", 120)) + 60)
        # 运行期数据
        self.calendar = []      # 交易日列表（升序）
        self.index_rows = []    # [(日期, 收盘, 最高, 最低, 成交量, 涨跌幅)]
        self.stocks = {}        # {代码: {日期: [收盘, 最高, 最低, 成交量, 涨跌幅]}}
        self.days = []          # 每日汇总（涨跌家数、一字板数量等）
        self.constituents = []

    # ---- 成分股 ----

    def load_constituents(self, force=False):
        """功能：获取指数成分股代码，带缓存（成分股按月调整，缓存数天后刷新）。
        输入：force=True 时强制重新下载。
        输出：成分股代码列表；下载失败时回退使用过期缓存。
        """
        cached = read_json(self.cons_path)
        ttl_days = int(self.cfg.get("成分股缓存天数", 7))
        if (
            not force
            and cached
            and cached.get("代码")
            and (datetime.now() - datetime.strptime(cached["日期"], "%Y-%m-%d")).days < ttl_days
        ):
            self.constituents = cached["代码"]
            return self.constituents

        itype = self.index_cfg.get("类型")
        try:
            if itype == "中证成分":
                codes = fetch_csindex_cons(self.fetcher, self.index_cfg["指数代码"])
            elif itype == "国证成分":
                codes = fetch_cnindex_cons(self.fetcher, self.index_cfg["指数代码"])
            elif itype == "市场板块":
                codes = fetch_board_codes(
                    self.fetcher,
                    self.index_cfg["板块代码"],
                    self.index_cfg["交易所前缀"],
                    self.index_cfg.get("代码前缀"),
                )
            else:
                raise RuntimeError("未知指数类型：%s" % itype)
        except Exception as exc:
            # 网络失败但有旧缓存时降级使用旧名单，保证工具可用
            if cached and cached.get("代码"):
                print("[提示] 成分股下载失败（%s），使用 %s 的缓存名单" % (exc, cached["日期"]))
                self.constituents = cached["代码"]
                return self.constituents
            raise

        if not codes:
            raise RuntimeError("成分股列表为空")
        write_json(self.cons_path, {"日期": datetime.now().strftime("%Y-%m-%d"), "代码": codes})
        self.constituents = codes
        return codes

    # ---- 个股行情缓存 ----

    def _stock_path(self, code):
        """功能：个股缓存文件路径；输入：股票代码；输出：Path。"""
        return self.hist_dir / ("%s.json" % code)

    def _need_refresh(self):
        """功能：判断当日是否还需要联网刷新个股行情。
        输入：无（读取 meta.json 的 last_sync）。
        输出：True 表示需要刷新；规则：当日收盘后同步过一次即跳过，
              盘中同步过也跳过（输入 r 可强制刷新）。
        """
        meta = read_json(self.meta_path)
        if not meta or not meta.get("last_sync"):
            return True
        try:
            last = datetime.strptime(meta["last_sync"], "%Y-%m-%d %H:%M")
        except ValueError:
            return True
        now = datetime.now()
        if last.date() != now.date():
            return True
        close = datetime.strptime(
            "%s %s" % (now.strftime("%Y-%m-%d"), MARKET_CLOSE_TIME), "%Y-%m-%d %H:%M"
        )
        if now >= close:
            return last < close
        return False

    def _update_one_stock(self, code, last_date):
        """功能：刷新单只股票的日K线缓存（整段重取，幂等可重跑）。
        输入：股票代码、交易日历最后日期。
        输出：{日期: [收盘, 最高, 最低, 成交量手, 涨跌幅%]} 字典。
        说明：单次请求取最近 kline_count 根，覆盖整个缓存窗口，
              直接整段替换缓存，无增量合并的接缝问题；已最新则跳过请求。
        """
        path = self._stock_path(code)
        cached = read_json(path)
        if cached and max(cached.keys()) >= last_date:
            return cached
        rows = fetch_kline(self.fetcher, to_symbol(code), self.kline_count)
        if not rows:
            return cached or {}
        data = {date: [close, high, low, volume, pct] for date, close, high, low, volume, pct in rows}
        write_json(path, data)
        return data

    def update_stocks(self, force=False):
        """功能：批量更新全部成分股行情缓存（并发+进度显示+失败串行补拉）。
        输入：force=True 时无视当日已同步标记强制刷新。
        输出：无（结果写入 self.stocks）。
        """
        if not force and not self._need_refresh():
            # 直接读本地缓存（当日已同步过）
            self.stocks = {}
            for code in self.constituents:
                data = read_json(self._stock_path(code), default={})
                if data:
                    self.stocks[code] = data
            return

        last_date = self.calendar[-1]
        todo = list(self.constituents)
        workers = max(1, int(self.cfg.get("并发请求数", 6)))
        lock = threading.Lock()
        done_count = [0]
        failed = []

        def worker(code):
            """功能：单只股票更新任务；输入：代码；输出：(代码, 数据) 或 None。"""
            try:
                return code, self._update_one_stock(code, last_date)
            except Exception:
                with lock:
                    failed.append(code)
                return None

        print("正在更新 %d 只成分股行情（首次运行较慢，请耐心等待）…" % len(todo))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker, code) for code in todo]
            for future in as_completed(futures):
                result = future.result()
                if result:
                    self.stocks[result[0]] = result[1]
                with lock:
                    done_count[0] += 1
                    if done_count[0] % 50 == 0 or done_count[0] == len(todo):
                        print(
                            "\r  进度：%d/%d" % (done_count[0], len(todo)),
                            end="",
                            flush=True,
                        )
        print()
        if failed:
            # 失败多为偶发断连，串行补拉一轮通常即可恢复
            print("[提示] %d 只股票首次更新失败，正在串行补拉…" % len(failed))
            still_failed = []
            for code in failed:
                try:
                    self.stocks[code] = self._update_one_stock(code, last_date)
                except Exception:
                    still_failed.append(code)
            if still_failed:
                print("[提示] %d 只股票补拉仍失败（停牌或网络原因），已跳过" % len(still_failed))
        write_json(
            self.meta_path,
            {"last_sync": datetime.now().strftime("%Y-%m-%d %H:%M")},
        )

    # ---- 汇总每日涨跌家数 ----

    def compute_days(self):
        """功能：按交易日汇总上涨/下跌/平盘家数与一字板数量。
        输入：self.calendar / self.index_rows / self.stocks。
        输出：self.days = [{日期, 指数收盘, 指数涨跌, 上涨家数, 下跌家数,
                          平盘家数, 有效家数, 一字涨停, 一字跌停}]，按日期升序。
        说明：涨跌判定用前复权收盘价对前收盘；平盘与缺数据不计入涨跌；
              ADL/ADR 经典口径只看家数不看成交量；
              一字板=全天最高价=最低价且涨跌幅绝对值≥4.8%（近似口径，
              用于评估涨跌家数是否失真，不追求精确）。
        """
        # fetch_kline 返回 (日期, 收盘, 最高, 最低, 成交量, 涨跌幅) 六元组
        index_by_date = {row[0]: (row[1], row[5]) for row in self.index_rows}
        keep = int(self.cfg.get("历史交易日数", 120))
        dates = self.calendar[-keep:]
        self.days = []
        for date in dates:
            up_cnt = down_cnt = flat_cnt = limit_up = limit_down = 0
            for rows in self.stocks.values():
                row = rows.get(date)
                if row is None:
                    continue
                close, high, low, _, pct = row
                if pct > 0:
                    up_cnt += 1
                    # 一字涨停：全天只有一个成交价且涨幅达到阈值
                    if high is not None and low is not None and high == low and pct >= LIMIT_ONLY_MOVE_EPS:
                        limit_up += 1
                elif pct < 0:
                    down_cnt += 1
                    if high is not None and low is not None and high == low and pct <= -LIMIT_ONLY_MOVE_EPS:
                        limit_down += 1
                else:
                    flat_cnt += 1
            close, pct = index_by_date.get(date, (None, None))
            self.days.append(
                {
                    "日期": date,
                    "指数收盘": close,
                    "指数涨跌": pct,
                    "上涨家数": up_cnt,
                    "下跌家数": down_cnt,
                    "平盘家数": flat_cnt,
                    "有效家数": up_cnt + down_cnt + flat_cnt,
                    "一字涨停": limit_up,
                    "一字跌停": limit_down,
                }
            )

    # ---- 总入口 ----

    def load(self, force=False):
        """功能：加载/刷新指数全部数据（日历、成分、行情、每日汇总）。
        输入：force=True 强制联网刷新。
        输出：无（结果保存在实例属性中）；失败抛异常。
        """
        self.index_rows = fetch_kline(
            self.fetcher,
            to_index_symbol(self.index_cfg["指数代码"]),
            self.kline_count,
        )
        if not self.index_rows:
            raise RuntimeError("指数日K线返回为空：%s" % self.index_cfg["指数代码"])
        self.calendar = [row[0] for row in self.index_rows]
        self.load_constituents(force=force)
        self.update_stocks(force=force)
        self.compute_days()


# ----------------------------- 指标计算（纯函数） -----------------------------


def decorate_days(days, adl_ma_window, sub_window):
    """功能：在每日汇总上补算 ADL、ADL均线、单日涨跌比、ADR、OBOS。
    输入：days 列表（按日期升序）、ADL均线周期、ADR/OBOS 周期 N。
    输出：无（就地写入键：单日比 / ADL / ADL_MA / ADR / OBOS）。
    说明：ADL 从列表首日起累计——绝对水平取决于统计窗口起点，
          只能看趋势与背离，不可跨窗口比较绝对值。
    """
    # 单日涨跌比（瞬时广度，波动大，只在概览行显示当天情绪）
    for day in days:
        down = day["下跌家数"]
        day["单日比"] = (day["上涨家数"] / down) if down else None
    # ADL 逐日累加
    total = 0
    for day in days:
        total += day["上涨家数"] - day["下跌家数"]
        day["ADL"] = total
    # ADL 均线（ADL 恒有定义，直接滚动平均）
    ma_values = [None] * len(days)
    window_sum = 0
    for i, day in enumerate(days):
        window_sum += day["ADL"]
        if i >= adl_ma_window:
            window_sum -= days[i - adl_ma_window]["ADL"]
        if i >= adl_ma_window - 1:
            ma_values[i] = window_sum / adl_ma_window
    for day, ma_value in zip(days, ma_values):
        day["ADL_MA"] = ma_value
    # ADR / OBOS：N 日上涨家数与下跌家数的滚动总和
    up_list = [day["上涨家数"] for day in days]
    down_list = [day["下跌家数"] for day in days]
    sum_up = sum_down = 0
    for i, day in enumerate(days):
        sum_up += up_list[i]
        sum_down += down_list[i]
        if i >= sub_window:
            sum_up -= up_list[i - sub_window]
            sum_down -= down_list[i - sub_window]
        if i >= sub_window - 1:
            day["ADR"] = (sum_up / sum_down) if sum_down > 0 else None
            day["OBOS"] = sum_up - sum_down
        else:
            day["ADR"] = None
            day["OBOS"] = None


def detect_divergence(days, lookback):
    """功能：检测指数与 ADL 的高点/低点背离（顶背离=诱多风险，底背离=杀跌衰竭）。
    输入：days（已含 ADL 键，按日期升序）、背离观察窗口交易日数。
    输出：检测结果字典；有效数据不足时返回 None。
    方法：把窗口等分为前后两段，比较两段的指数高（低）点及对应日期的 ADL：
          后段指数高点有效创新高而 ADL 反而更低 → 顶背离；
          后段指数低点有效创新低而 ADL 反而更高 → 底背离。
          阈值用于过滤噪声，避免把不到 0.1% 的刷新当成"创新高"。
    """
    window = [
        day for day in days[-lookback:]
        if day.get("ADL") is not None and day["指数收盘"] is not None
    ]
    if len(window) < 12:
        return None
    mid = len(window) // 2
    first, second = window[:mid], window[mid:]

    hi1 = max(first, key=lambda day: day["指数收盘"])   # 前段指数最高点
    hi2 = max(second, key=lambda day: day["指数收盘"])  # 后段指数最高点
    lo1 = min(first, key=lambda day: day["指数收盘"])   # 前段指数最低点
    lo2 = min(second, key=lambda day: day["指数收盘"])  # 后段指数最低点

    # 高点方向检查（顶背离）
    idx_high_up = hi2["指数收盘"] > hi1["指数收盘"] * (1 + IDX_NEW_EXTREME_EPS)
    adl_high_fail = hi2["ADL"] < hi1["ADL"] * (1 - ADL_FAIL_EPS)
    top_divergence = idx_high_up and adl_high_fail
    # 低点方向检查（底背离）
    idx_low_down = lo2["指数收盘"] < lo1["指数收盘"] * (1 - IDX_NEW_EXTREME_EPS)
    adl_low_fail = lo2["ADL"] > lo1["ADL"] * (1 + ADL_FAIL_EPS)
    bottom_divergence = idx_low_down and adl_low_fail

    # 综合结论（两种背离并存说明窗口内宽幅震荡，信号矛盾）
    if top_divergence and bottom_divergence:
        verdict = "△ 顶背离与底背离并存：宽幅震荡、信号矛盾，仅供参考"
    elif top_divergence:
        verdict = "▲ 顶背离：指数创新高而ADL未跟上，上涨广度衰竭，警惕诱多"
    elif bottom_divergence:
        verdict = "▼ 底背离：指数创新低而ADL未跟上，下跌广度衰竭，关注修复"
    elif idx_high_up and not adl_high_fail:
        verdict = "○ 无明显背离：指数与ADL同步创新高，上涨有广度支撑"
    elif idx_low_down and not adl_low_fail:
        verdict = "○ 无明显背离：指数与ADL同步走低，下跌广度同步（弱势延续）"
    else:
        verdict = "○ 无明显背离：近段高/低点均未有效刷新"

    return {
        "前段高点": hi1,
        "后段高点": hi2,
        "前段低点": lo1,
        "后段低点": lo2,
        "顶背离": top_divergence,
        "底背离": bottom_divergence,
        "同步新高": idx_high_up and not adl_high_fail,
        "结论": verdict,
    }


# ----------------------------- 展示 -----------------------------


def format_signed(value):
    """功能：把 OBOS 差值格式化为带符号字符串。
    输入：整数或 None。
    输出：如 "+6000" / "-1200"；None 时输出 "--"。
    """
    if value is None:
        return "   --"
    return "%+d" % value


def render(app):
    """功能：渲染当前状态的完整界面（概览、背离检查、明细表、命令提示）。
    输入：App 实例（含配置、当前指数数据、各周期参数）。
    输出：无（直接打印到控制台）。
    """
    index_cfg = app.current["cfg"]
    data = app.current["data"]
    cfg = app.cfg
    ma_window = app.adl_ma_window
    sub_window = app.sub_window
    lookback = app.divergence_lookback

    bar = "=" * 100
    line = "-" * 100
    print()
    print(bar)
    print("  腾落线 ADL / 涨跌比率 ADR 观察器        数据仅供参考，不构成投资建议")
    print(
        "  指数：%s (%s)    ADL均线：MA%d    ADR/OBOS周期：N=%d    背离窗口：%d日"
        % (index_cfg["名称"], index_cfg["代码"], ma_window, sub_window, lookback)
    )
    if not data.days:
        print("[错误] 暂无数据")
        return

    # 指标计算（每次渲染按当前周期参数现算，交互改周期即时生效）
    decorate_days(data.days, ma_window, sub_window)
    last_day = data.days[-1]

    # 盘中提示：数据日为今日且当前处于交易时段，说明是实时未定型数据
    now = datetime.now()
    is_trading_time = (
        now.weekday() < 5 and "09:15" <= now.strftime("%H:%M") <= "15:00"
    )
    intraday_mark = "（盘中实时，输入r刷新）" if (
        is_trading_time and last_day["日期"] == now.strftime("%Y-%m-%d")
    ) else ""
    print(
        "  数据日期：%s%s    成分股：%d 只    指数：%s%s"
        % (
            last_day["日期"],
            intraday_mark,
            len(data.constituents),
            "%.2f" % last_day["指数收盘"] if last_day["指数收盘"] is not None else "--",
            (" (%+.2f%%)" % last_day["指数涨跌"]) if last_day["指数涨跌"] is not None else "",
        )
    )
    print(
        "  今日广度：上涨 %d  下跌 %d  平盘 %d    单日涨跌比 %s"
        % (
            last_day["上涨家数"],
            last_day["下跌家数"],
            last_day["平盘家数"],
            "%.2f" % last_day["单日比"] if last_day["单日比"] is not None else "--",
        )
    )

    # 概览行：ADL、ADL均线方向、ADR、OBOS
    last_adl = last_day["ADL"]
    last_ma = last_day["ADL_MA"]
    if last_ma is not None and last_adl is not None:
        ma_trend = "ADL在均线上方·中期广度向上" if last_adl >= last_ma else "ADL在均线下方·中期广度走弱"
    else:
        ma_trend = "数据不足"
    print(
        "  最新ADL：%+d    MA%d：%+.0f（%s）    ADR%d：%s（%s）    OBOS%d：%s"
        % (
            last_adl,
            ma_window,
            last_ma if last_ma is not None else 0,
            ma_trend,
            sub_window,
            "%.2f" % last_day["ADR"] if last_day["ADR"] is not None else "--",
            adr_label(last_day["ADR"]),
            sub_window,
            format_signed(last_day["OBOS"]),
        )
    )
    print(bar)

    # 背离检查（ADL 的核心用法：与指数对比看背离）
    result = detect_divergence(data.days, lookback)
    if result is None:
        print("  背离检查：历史数据不足（至少需要 12 个有效交易日）")
    else:
        print("  近%d日背离检查（窗口等分前后两段对比）：" % lookback)
        print(
            "    高点：前段 %s (%s, ADL %+d) → 后段 %s (%s, ADL %+d)"
            % (
                "%.2f" % result["前段高点"]["指数收盘"],
                result["前段高点"]["日期"][5:],
                result["前段高点"]["ADL"],
                "%.2f" % result["后段高点"]["指数收盘"],
                result["后段高点"]["日期"][5:],
                result["后段高点"]["ADL"],
            )
        )
        print(
            "    低点：前段 %s (%s, ADL %+d) → 后段 %s (%s, ADL %+d)"
            % (
                "%.2f" % result["前段低点"]["指数收盘"],
                result["前段低点"]["日期"][5:],
                result["前段低点"]["ADL"],
                "%.2f" % result["后段低点"]["指数收盘"],
                result["后段低点"]["日期"][5:],
                result["后段低点"]["ADL"],
            )
        )
        print("    %s" % result["结论"])
    print(bar)

    # 明细表（单日涨跌比波动大，只在概览行显示，不占表格列）
    show_days = data.days[-int(cfg.get("显示天数", 15)):]
    header = (
        "  日期         指数收盘   涨跌%%   上涨   下跌     ADL   MA%-4d ADR%-4d OBOS%-5d 广度信号"
        % (ma_window, sub_window, sub_window)
    )
    print(header)
    print(line)
    for day in show_days:
        adl_text = "%+d" % day["ADL"]
        ma_text = "%+.0f" % day["ADL_MA"] if day["ADL_MA"] is not None else "  --"
        adr_text = "%.2f" % day["ADR"] if day["ADR"] is not None else " --"
        print(
            "  %-12s %8s %7s %5d %6d %7s %7s %6s %8s  %s"
            % (
                day["日期"],
                "%.2f" % day["指数收盘"] if day["指数收盘"] is not None else "--",
                "%+.2f" % day["指数涨跌"] if day["指数涨跌"] is not None else "--",
                day["上涨家数"],
                day["下跌家数"],
                adl_text,
                ma_text,
                adr_text,
                format_signed(day["OBOS"]),
                adr_label(day["ADR"]),
            )
        )
    print(line)

    # 一字板失真提示（涨跌家数被一字板扭曲时提醒）
    valid = last_day["有效家数"]
    limit_total = last_day["一字涨停"] + last_day["一字跌停"]
    if valid and limit_total / valid >= DISTORTION_WARN_RATIO:
        print(
            "  [提示] 今日一字板 %d 只（涨停 %d / 跌停 %d，占比 %.1f%%），"
            "涨跌家数可能失真，信号仅供参考"
            % (limit_total, last_day["一字涨停"], last_day["一字跌停"], limit_total * 100.0 / valid)
        )
    print("  提示：ADL只看家数、看趋势与背离（无固定阈值）；ADR>1多头广度强、<1空头广度强；单边行情中会钝化")
    print("  命令：n 10=ADR/OBOS周期  m 10=ADL均线  v 60=背离窗口  数字/代码=切换指数  r=刷新  q=退出  h=帮助")


def print_help(app):
    """功能：打印交互命令帮助；输入：App 实例；输出：无。"""
    print()
    print("可用命令：")
    print("  <回车>     重新显示（使用本地缓存，不联网）")
    print("  n 14       修改 ADR / OBOS 周期（如 n 10 / n 14）")
    print("  m 20       修改 ADL 均线周期（如 m 5 / m 20）")
    print("  v 90       修改背离观察窗口（交易日数，如 v 60 / v 90）")
    print("  数字       按序号切换指数（如下）")
    print("  指数代码   输入代码切换指数（如 sh000688）")
    print("  d 20       修改显示天数（如 d 20）")
    print("  r          强制联网刷新（忽略当日缓存）")
    print("  q          退出")
    print()
    print("已配置指数：")
    for i, item in enumerate(app.index_list, 1):
        mark = " <-当前" if item["代码"] == app.current_key else ""
        print("  %d. %s (%s) [%s]%s" % (i, item["名称"], item["代码"], item["类型"], mark))


# ----------------------------- 主程序 -----------------------------


class App:
    """交互式主程序：管理配置、指数切换、周期参数与输入循环。"""

    def __init__(self):
        """功能：加载配置并初始化状态；输入：无；输出：App 实例。"""
        self.cfg = load_config()
        self.index_list = self.cfg.get("指数列表") or []
        if not self.index_list:
            print("[错误] config.json 中未配置任何指数")
            sys.exit(1)
        self.index_map = {item["代码"]: item for item in self.index_list}
        self.current_key = self.cfg.get("默认指数") or self.index_list[0]["代码"]
        if self.current_key not in self.index_map:
            self.current_key = self.index_list[0]["代码"]
        # 交互参数：ADL均线周期 / ADR与OBOS共用周期 / 背离观察窗口
        self.adl_ma_window = int(self.cfg.get("默认ADL均线周期", 10))
        self.sub_window = int(self.cfg.get("默认ADR周期", 10))
        self.divergence_lookback = int(self.cfg.get("默认背离窗口", 60))
        self.current = {"cfg": None, "data": None}
        self.fetcher = Fetcher()

    def switch_index(self, key):
        """功能：切换并加载指定指数；输入：指数代码；输出：成功与否。"""
        cfg = self.index_map.get(key)
        if cfg is None:
            return False
        self.current_key = key
        self._load_current()
        return True

    def _load_current(self, force=False):
        """功能：加载当前指数数据并渲染界面。
        输入：force=True 时强制联网刷新。
        输出：无。
        """
        cfg = self.index_map[self.current_key]
        print("[加载] %s (%s)…" % (cfg["名称"], cfg["代码"]))
        data = IndexData(self.fetcher, self.cfg, cfg)
        try:
            data.load(force=force)
        except Exception as exc:
            print("[错误] 数据加载失败：%s" % exc)
            print("       请检查网络后重试（输入 r 强制刷新），或输入 q 退出。")
            return
        self.current = {"cfg": cfg, "data": data}
        render(self)

    def run(self):
        """功能：主输入循环；输入：无；输出：无（Ctrl+C 或 q 退出）。"""
        self._load_current()
        while True:
            try:
                # lstrip 去除管道输入可能携带的 BOM 字符（交互输入不会有）
                raw = input("\n请输入命令（h=帮助，q=退出）: ").strip().lstrip("﻿")
            except (EOFError, KeyboardInterrupt):
                print("\n再见！")
                break
            if not raw:
                if self.current["data"]:
                    render(self)
                continue
            parts = raw.split()
            cmd = parts[0].lower()
            if cmd in ("q", "quit", "exit"):
                print("再见！")
                break
            elif cmd == "h" or cmd == "?":
                print_help(self)
            elif cmd == "n":
                # ADR / OBOS 周期
                if len(parts) > 1:
                    try:
                        self.sub_window = max(2, min(120, int(parts[1])))
                        print("[提示] ADR/OBOS 周期已改为 %d" % self.sub_window)
                    except ValueError:
                        print("[提示] 周期格式不正确，示例：n 10")
                if self.current["data"]:
                    render(self)
            elif cmd == "m":
                # ADL 均线周期
                if len(parts) > 1:
                    try:
                        self.adl_ma_window = max(2, min(120, int(parts[1])))
                        print("[提示] ADL 均线周期已改为 %d" % self.adl_ma_window)
                    except ValueError:
                        print("[提示] 周期格式不正确，示例：m 10")
                if self.current["data"]:
                    render(self)
            elif cmd == "v":
                # 背离观察窗口
                if len(parts) > 1:
                    try:
                        self.divergence_lookback = max(12, min(240, int(parts[1])))
                        print("[提示] 背离观察窗口已改为 %d 日" % self.divergence_lookback)
                    except ValueError:
                        print("[提示] 窗口格式不正确，示例：v 60")
                if self.current["data"]:
                    render(self)
            elif cmd == "d":
                if len(parts) > 1:
                    try:
                        days = max(5, min(120, int(parts[1])))
                        self.cfg["显示天数"] = days
                        print("[提示] 显示天数已改为 %d" % days)
                    except ValueError:
                        print("[提示] 天数格式不正确，示例：d 20")
                if self.current["data"]:
                    render(self)
            elif cmd == "r":
                self._load_current(force=True)
            elif cmd.isdigit():
                # 数字按序号切换指数
                index_num = int(cmd)
                if 1 <= index_num <= len(self.index_list):
                    self.switch_index(self.index_list[index_num - 1]["代码"])
                else:
                    print("[提示] 序号超出范围，请输入 h 查看指数列表")
            elif raw in self.index_map:
                self.switch_index(raw)
            else:
                print("[提示] 无法识别的命令：%s（输入 h 查看帮助）" % raw)


def set_console_title():
    """功能：设置 Windows 控制台窗口中文标题。
    输入：无。
    输出：无（非 Windows 平台静默跳过）。
    说明：启动批处理为避免编码问题只含 ASCII，中文标题由此处设置。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetConsoleTitleW("ADL腾落线观察器")
    except Exception:
        pass  # 标题设置失败不影响功能


def main():
    """功能：程序入口；输入：无；输出：无。"""
    set_console_title()
    try:
        App().run()
    except Exception as exc:  # 兜底：避免窗口闪退
        print("[错误] 程序异常退出：%s" % exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
