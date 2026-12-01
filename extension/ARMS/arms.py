# -*- coding: utf-8 -*-
"""
阿姆氏指标（ARMS / TRIN）命令行观察器
====================================

公式：
    ARMS = (上涨家数 / 下跌家数) / (上涨成交量 / 下跌成交量)
         = (上涨家数 * 下跌成交量) / (下跌家数 * 上涨成交量)

含义（经验参考，非精确预测）：
    ARMS < 1   多头占优，成交量更多集中在上涨股票
    ARMS ≈ 1   多空力量大致均衡
    ARMS > 1   空头占优，下跌个股承接的成交量更大
单日波动噪音大，实战一般看均线版 MAARMS。

数据来源（均为公开行情接口，仅供个人研究参考）：
    1. 指数/个股日K线（前复权，用于计算涨跌幅与成交量）：腾讯行情接口
    2. 中证系指数成分股（如科创50、中证500）：中证指数官网 xls 文件
    3. 国证系指数成分股（如创业板指、深证成指）：国证指数官网 xlsx 文件
    4. 市场板块全量股票列表（如上证指数=全部沪A股）：腾讯行情排行榜接口

说明：
    - 上涨/下跌成交量没有现成接口，必须按指数成分股逐股取日K线后分组求和，
      因此首次运行需批量拉取并缓存到本地 cache 目录，之后每日增量更新。
    - 涨跌判定标准：当日收盘价较前收盘上涨计为上涨、下跌计为下跌，
      平盘与停牌不计入（前复权口径可正确处理除权除息）。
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

# 信号分档阈值（经验参考值，不同市场阶段并不通用，仅作情绪提示）
SIGNAL_BANDS = [
    (0.75, "资金集中上涨·情绪偏热"),
    (0.95, "多头占优"),
    (1.05, "多空均衡"),
    (1.30, "空头占优"),
    (float("inf"), "下跌放量·情绪极端(关注超卖)"),
]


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


def signal_label(value):
    """功能：根据 ARMS/MA 数值给出情绪分档文字。
    输入：浮点数值，或 None（数据不足）。
    输出：分档描述字符串；阈值为经验参考值。
    """
    if value is None:
        return "数据不足"
    for upper, text in SIGNAL_BANDS:
        if value < upper:
            return text
    return SIGNAL_BANDS[-1][1]


def format_volume(lots):
    """功能：将手数格式化为易读字符串。
    输入：成交量（单位：手）。
    输出：如 "3.52亿手"；不足 0.01 亿手时用万手表示。
    """
    if lots >= 1e8:
        return "%.2f亿手" % (lots / 1e8)
    return "%.1f万手" % (lots / 1e4)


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
    输出：[(日期, 收盘价, 成交量手, 涨跌幅%)] 列表，按日期升序；
          首根无前收盘无法算涨跌幅，已剔除；失败抛异常。
    说明：前复权口径下相邻收盘价之比即真实日涨跌幅，可正确处理除权除息。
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
        volume = parse_float(raw[5])
        if close is None or volume is None:
            continue
        if prev_close is not None and prev_close > 0:
            pct = (close / prev_close - 1.0) * 100.0
            rows.append((date, close, volume, pct))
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
    """单个指数的成分、行情缓存与 ARMS 序列装配。"""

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
        self.index_rows = []    # [(日期, 收盘, 涨跌幅)]
        self.stocks = {}        # {代码: {日期: [收盘, 成交量, 涨跌幅]}}
        self.days = []          # 每日汇总（涨跌家数、涨跌量、ARMS）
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
        输出：{日期: [收盘, 成交量手, 涨跌幅%]} 字典。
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
        data = {date: [close, volume, pct] for date, close, volume, pct in rows}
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

    # ---- 汇总与 ARMS ----

    def compute_arms(self):
        """功能：按交易日汇总涨跌家数与涨跌成交量，计算每日 ARMS。
        输入：self.calendar / self.index_rows / self.stocks。
        输出：self.days = [{日期, 指数收盘, 指数涨跌, 上涨家数, 下跌家数,
                          上涨量, 下跌量, ARMS}]，按日期升序。
        """
        # fetch_kline 返回 (日期, 收盘, 成交量, 涨跌幅) 四元组，涨跌幅在末位
        index_by_date = {row[0]: (row[1], row[3]) for row in self.index_rows}
        keep = int(self.cfg.get("历史交易日数", 120))
        dates = self.calendar[-keep:]
        self.days = []
        for date in dates:
            up_cnt = down_cnt = 0
            up_vol = down_vol = 0.0
            for rows in self.stocks.values():
                row = rows.get(date)
                if row is None:
                    continue
                _, volume, pct = row
                if pct > 0:
                    up_cnt += 1
                    up_vol += volume
                elif pct < 0:
                    down_cnt += 1
                    down_vol += volume
            # 任一方向家数或量为零时 ARMS 无定义（极端普涨/普跌日）
            if up_cnt and down_cnt and up_vol > 0 and down_vol > 0:
                arms = (up_cnt * down_vol) / (down_cnt * up_vol)
            else:
                arms = None
            close, pct = index_by_date.get(date, (None, None))
            self.days.append(
                {
                    "日期": date,
                    "指数收盘": close,
                    "指数涨跌": pct,
                    "上涨家数": up_cnt,
                    "下跌家数": down_cnt,
                    "上涨量": up_vol,
                    "下跌量": down_vol,
                    "ARMS": arms,
                }
            )

    # ---- 总入口 ----

    def load(self, force=False):
        """功能：加载/刷新指数全部数据（日历、成分、行情、ARMS）。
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
        self.compute_arms()


def compute_ma(arms_list, window):
    """功能：计算 ARMS 的滚动均线（跳过无定义日）。
    输入：ARMS 值列表（含 None）、均线周期 N。
    输出：与输入等长的均线列表（不足 N 个有效值处为 None）。
    """
    result = [None] * len(arms_list)
    values = []
    for i, value in enumerate(arms_list):
        if value is not None:
            values.append(value)
            if len(values) > window:
                values.pop(0)
        if len(values) == window:
            result[i] = sum(values) / window
    return result


# ----------------------------- 展示 -----------------------------


def render(app):
    """功能：渲染当前状态的完整界面（标题、概览、明细表、命令提示）。
    输入：App 实例（含配置、当前指数数据、模式）。
    输出：无（直接打印到控制台）。
    """
    index_cfg = app.current["cfg"]
    data = app.current["data"]
    mode = app.mode
    window = app.ma_window
    cfg = app.cfg

    bar = "=" * 78
    line = "-" * 78
    print()
    print(bar)
    print("  阿姆氏指标 ARMS (TRIN) 观察器        数据仅供参考，不构成投资建议")
    mode_text = "均线ARMS (MA%d)" % window if mode == "均线" else "纯ARMS"
    print("  指数：%s (%s)    模式：%s" % (index_cfg["名称"], index_cfg["代码"], mode_text))
    if not data.days:
        print("[错误] 暂无数据")
        return

    last_day = data.days[-1]
    ma_series = compute_ma([d["ARMS"] for d in data.days], window)
    last_arms = last_day["ARMS"]
    last_ma = ma_series[-1]
    close = last_day["指数收盘"]
    pct = last_day["指数涨跌"]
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
            "%.2f" % close if close is not None else "--",
            (" (%+.2f%%)" % pct) if pct is not None else "",
        )
    )
    ref_value = last_ma if mode == "均线" else last_arms
    print(
        "  最新ARMS：%s    MA%d：%s    情绪判断：%s"
        % (
            "%.3f" % last_arms if last_arms is not None else "--",
            window,
            "%.3f" % last_ma if last_ma is not None else "--",
            signal_label(ref_value),
        )
    )
    print("  判断依据：%s" % ("MA均线值" if mode == "均线" else "当日ARMS值"))
    print(bar)

    # 明细表：纯ARMS模式不显示均线列
    show_days = data.days[-int(cfg.get("显示天数", 15)):]
    show_ma = ma_series[-len(show_days):]
    header = (
        "  日期         指数收盘   涨跌%   上涨   下跌   上涨量    下跌量    ARMS"
    )
    if mode == "均线":
        header += "   MA%d    信号" % window
    else:
        header += "   信号"
    print(header)
    print(line)
    for day, ma_value in zip(show_days, show_ma):
        ref = ma_value if mode == "均线" else day["ARMS"]
        arms_text = "%.3f" % day["ARMS"] if day["ARMS"] is not None else "  -- "
        row = (
            "  %-12s %8s %7s %5d %6d %8s %8s  %s"
            % (
                day["日期"],
                "%.2f" % day["指数收盘"] if day["指数收盘"] is not None else "--",
                "%+.2f" % day["指数涨跌"] if day["指数涨跌"] is not None else "--",
                day["上涨家数"],
                day["下跌家数"],
                format_volume(day["上涨量"]),
                format_volume(day["下跌量"]),
                arms_text,
            )
        )
        if mode == "均线":
            ma_text = "%.3f" % ma_value if ma_value is not None else "  -- "
            row += "   %s   %s" % (ma_text, signal_label(ref))
        else:
            row += "   %s" % signal_label(ref)
        print(row)
    print(line)
    print("  提示：ARMS<1多头占优 / >1空头占优；单边趋势中会长期钝化，请结合形态量能使用")
    print("  命令：a=纯ARMS  m=均线ARMS(m 5可改周期)  数字/代码=切换指数  r=强制刷新  q=退出  h=帮助")


def print_help(app):
    """功能：打印交互命令帮助；输入：App 实例；输出：无。"""
    print()
    print("可用命令：")
    print("  <回车>     重新显示（使用本地缓存，不联网）")
    print("  a          切换到纯ARMS模式")
    print("  m          切换到均线ARMS模式")
    print("  m 5        切换均线模式并指定周期（如 m 5 / m 20）")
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
    """交互式主程序：管理配置、指数切换、模式切换与输入循环。"""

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
        self.mode = "均线" if self.cfg.get("默认模式", "均线") == "均线" else "纯"
        self.ma_window = int(self.cfg.get("默认均线周期", 10))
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
                raw = input("\n请输入命令（h=帮助，q=退出）: ").strip()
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
            elif cmd == "a":
                self.mode = "纯"
                if self.current["data"]:
                    render(self)
            elif cmd == "m":
                self.mode = "均线"
                if len(parts) > 1:
                    try:
                        self.ma_window = max(2, min(60, int(parts[1])))
                    except ValueError:
                        print("[提示] 周期格式不正确，示例：m 5")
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

        ctypes.windll.kernel32.SetConsoleTitleW("ARMS阿姆氏指标观察器")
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
