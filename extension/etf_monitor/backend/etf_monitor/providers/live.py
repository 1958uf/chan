"""真实数据门面。

独立实现规范化与校验；交易所字段名称和接口用途参考MIT许可AKShare文档，
AKShare仅作为隔离依赖调用，没有复制大库或Resonance代码。所有单位在边界转换。
"""
from datetime import date, datetime, time, timedelta
from io import BytesIO
from decimal import Decimal
import json
import re
from time import sleep
from zipfile import BadZipFile

from ..models import ShareRecord, QuoteRecord, BarRecord, MarketRecord, NavRecord
from .base import ProviderError, SHANGHAI, number, parse_date, parse_time, require_rows
from .transport import AKRunner, BoundedHTTP

HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.sse.com.cn/"}
EM_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com/"}
THS_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://fund.10jqka.com.cn/"}
NAV_PAGE_SIZE = 20
NAV_THROTTLE_SECONDS = 0.3


class LiveProvider:
    """真实采集门面，保留交易日期、来源和质量，任何失败均显式异常。"""

    def __init__(self, settings, *, http=None, runner=None, clock=None):
        """功能：注入设置及测试替身；输入：Settings；输出：真实采集实例。"""
        self.settings = settings
        self.http = http or BoundedHTTP(settings)
        self.runner = runner or AKRunner(settings)
        self.clock = clock or (lambda: datetime.now(SHANGHAI))

    def _range(self, start, end):
        """功能：限制历史采集范围；输入：起止日期；输出：无，非法范围抛异常。"""
        if start > end or (end - start).days + 1 > self.settings.max_backfill_days:
            raise ProviderError("validation", "日期顺序错误或超过max_backfill_days")
        if end > self.clock().astimezone(SHANGHAI).date():
            raise ProviderError("validation", "禁止请求未来日期")

    def _meta(self, source, quality="valid"):
        """功能：生成来源元数据；输入：来源和质量；输出：模型公共字段。"""
        return {"source": source, "fetched_at": self.clock(), "quality": quality}

    def shares(self, start: date, end: date, etfs) -> list[ShareRecord]:
        """功能：采集沪深历史日份额；输入：日期范围、ETF列表；输出：份单位记录。"""
        result = self._shares(start, end, etfs)
        require_rows(result["records"], "exchange:shares")
        if result["missing_codes"]:
            raise ProviderError("exchange:shares", "部分ETF在指定范围无份额记录，不能标记完整成功")
        return result["records"]

    def shares_partial(self, start: date, end: date, etfs) -> dict:
        """功能：保留有效的部分日份额；输入：日期范围、ETF列表；输出：records和missing_codes。

        missing_codes 为启用标的中整个请求窗没有记录的有序代码列表（包括上市前空窗），
        不代表逐交易日完整性。全空返回空列表及缺失代码，不将无记录伪造为零；
        网络、日期、单位、分页及冲突异常仍抛出，不静默吞掉数据源错误。
        """
        return self._shares(start, end, etfs)

    def _shares(self, start: date, end: date, etfs) -> dict:
        """功能：共用严格份额解析；输入：起止日期与标的；输出：去重记录及整窗缺失代码。

        上市前份额可能是成立后待上市份额，不进入上市交易日历史；先核日期及数值再过滤，
        既不把首份额日当上市日，也不通过生命周期过滤掩盖错误快照或单位。
        """
        self._range(start, end)
        selected = {e.code: e for e in etfs if e.enabled}
        records = []
        if any(e.exchange == "sh" for e in selected.values()):
            current = start
            while current <= end:
                payload = self.http.json("sse:shares", "https://query.sse.com.cn/commonQuery.do", params={
                    "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
                    "STAT_DATE": current.isoformat(), "isPagination": "true",
                    "pageHelp.pageSize": "10000", "pageHelp.pageNo": "1",
                }, headers=HEADERS)
                if not isinstance(payload, dict) or not isinstance(payload.get("result"), list):
                    raise ProviderError("sse:shares", "缺少result数组")
                try:
                    total = int(payload.get("pageHelp", {}).get("total", len(payload["result"])))
                    if total > len(payload["result"]):
                        raise ProviderError("sse:shares", "交易所返回被截断，不能作为完整日份额")
                    for row in payload["result"]:
                        code = str(row.get("SEC_CODE", "")).zfill(6)
                        if code not in selected or selected[code].exchange != "sh":
                            continue
                        actual = parse_date(row["STAT_DATE"])
                        if actual != current:
                            raise ValueError("统计日期与请求不符，拒绝最新快照冒充历史")
                        raw_shares = number(row["TOT_VOL"])
                        record = ShareRecord(code=code, trade_date=actual,
                            shares=float(Decimal(str(raw_shares)) * 10000), **self._meta("sse:shares"))
                        if selected[code].listed_on is None or actual >= selected[code].listed_on:
                            records.append(record)
                except (ValueError, KeyError, TypeError) as exc:
                    raise ProviderError("sse:shares", f"日份额格式错误: {exc}") from exc
                current += timedelta(days=1)
        if any(e.exchange == "sz" for e in selected.values()):
            current = start
            # 深交所单次最多六个月，使用180天闭区间避免跨月边界歧义。
            while current <= end:
                stop = min(current + timedelta(days=179), end)
                response = self.http.get("szse:shares", "https://www.szse.cn/api/report/ShowReport", params={
                    "SHOWTYPE": "xlsx", "CATALOGID": "scsj_fund_jjgm", "TABKEY": "tab1",
                    "txtStart": current.isoformat(), "txtEnd": stop.isoformat(), "jjlb": "ETF",
                }, headers={**HEADERS, "Referer": "https://www.szse.cn/market/fund/volume/etf/index.html"})
                try:
                    import pandas as pd
                    frame = pd.read_excel(BytesIO(response.content), dtype={"基金代码": str}, engine="openpyxl")
                    required = {"日期", "基金代码", "基金规模(份)"}
                    if not required.issubset(frame.columns):
                        raise ValueError("深市日频表字段缺失")
                    for row in frame.dropna(how="all").to_dict("records"):
                        raw = str(row["基金代码"]).strip()
                        if not re.fullmatch(r"\d{1,6}(?:\.0)?", raw):
                            continue  # 交易所表尾说明不是记录。
                        code = str(int(float(raw))).zfill(6)
                        if code not in selected or selected[code].exchange != "sz":
                            continue
                        actual = parse_date(row["日期"])
                        if not current <= actual <= stop:
                            raise ValueError("深市历史返回日期不匹配")
                        record = ShareRecord(code=code, trade_date=actual,
                            shares=number(row["基金规模(份)"]), **self._meta("szse:shares"))
                        if selected[code].listed_on is None or actual >= selected[code].listed_on:
                            records.append(record)
                except (ValueError, KeyError, TypeError, ImportError, BadZipFile, OSError) as exc:
                    raise ProviderError("szse:shares", f"日份额Excel格式错误: {exc}") from exc
                current = stop + timedelta(days=1)
        records = self._deduplicate(records, "trade_date", "exchange:shares")
        return {"records": records, "missing_codes": sorted(set(selected) - {record.code for record in records})}

    def _deduplicate(self, records, field, source):
        """功能：拒绝同日冲突并消除重复；输入：记录、时间字段；输出：有序记录。"""
        result = {}
        for record in records:
            key = (record.code, getattr(record, field))
            previous = result.get(key)
            if previous and previous.model_dump(exclude={"fetched_at"}) != record.model_dump(exclude={"fetched_at"}):
                raise ProviderError(source, "同一标的同一日期出现冲突记录")
            result[key] = record
        return [result[key] for key in sorted(result)]

    def quotes(self, etfs) -> list[QuoteRecord]:
        """功能：腾讯HTTPS行情；输入：观察池；输出：带真实源标识快照。
        说明：原东财主源（含IOPV/溢价）已因网络不可达移除；腾讯源无IOPV，quality=partial。
        """
        active = [etf for etf in etfs if etf.enabled]
        symbols = ",".join(etf.exchange + etf.code for etf in active)
        response = self.http.get("tencent:quotes", "https://qt.gtimg.cn/q=" + symbols)
        try:
            text = response.content.decode("gb18030", errors="strict")
        except UnicodeError as exc:
            raise ProviderError("tencent:quotes", "行情编码错误") from exc
        wanted = {etf.code for etf in active}
        rows = []
        try:
            for match in re.finditer(r'v_(?:sh|sz)(\d{6})="([^"]+)"', text):
                code, values = match.group(1), match.group(2).split("~")
                if code not in wanted:
                    continue
                if len(values) < 38 or values[2] != code:
                    raise ValueError("腾讯行情字段不完整或身份不匹配")
                stamp = datetime.strptime(values[30], "%Y%m%d%H%M%S").replace(tzinfo=SHANGHAI)
                if stamp > self.clock() + timedelta(seconds=5):
                    raise ValueError("腾讯源时间在未来")
                # 腾讯源没有已核验IOPV，quality=partial，premium缺失不编造。
                rows.append(QuoteRecord(code=code, quote_time=stamp,
                    price=number(values[3], positive=True), previous_close=number(values[4], positive=True),
                    volume=number(values[6]) * 100, amount=number(values[37]) * 10000,
                    **self._meta("tencent:quotes", "partial")))
            if {row.code for row in rows} != wanted:
                raise ValueError("腾讯行情返回标的缺失")
        except (ValueError, IndexError, UnicodeError) as exc:
            raise ProviderError("tencent:quotes", f"行情格式错误: {exc}") from exc
        return require_rows(rows, "tencent:quotes")

    def bars(self, etf, start, end, interval="day") -> list[BarRecord]:
        """功能：读取不复权日/分钟线（新浪通道）；输入：ETF、日期及day/1m/5m；输出：BarRecord。
        说明：原东财 fund_etf_hist_em/fund_etf_hist_min_em 已因网络不可达移除；
             日线用 fund_etf_hist_sina（全量历史，客户端过滤区间），分钟用 stock_zh_a_minute；
             新浪成交量单位为份、金额为元，无需手转份转换。
        """
        self._range(start, end)
        if interval not in {"day", "1m", "5m"}:
            raise ProviderError("validation", "interval只能为day/1m/5m")
        if interval == "day":
            rows = self.runner.call("fund_etf_hist_sina", symbol=etf.exchange + etf.code)
        else:
            rows = self.runner.call("stock_zh_a_minute", symbol=etf.exchange + etf.code,
                                    period=interval[:-1], adjust="")
        records = []
        try:
            for row in rows:
                stamp = (datetime.combine(parse_date(row["date"]), time(15), SHANGHAI)
                         if interval == "day" else parse_time(row["day"]))
                if not start <= stamp.date() <= end:
                    continue
                if stamp > self.clock():
                    continue
                prices = {name: number(row[label], positive=True) for name, label in
                          (("open", "open"), ("high", "high"), ("low", "low"), ("close", "close"))}
                if prices["low"] > min(prices["open"], prices["close"]) or prices["high"] < max(prices["open"], prices["close"]):
                    raise ValueError("OHLC价格关系不合法")
                records.append(BarRecord(code=etf.code, time=stamp, interval=interval, **prices,
                    volume=number(row.get("volume"), optional=True),
                    amount=number(row.get("amount"), optional=True), **self._meta("sina:bars")))
        except (ValueError, KeyError, TypeError) as exc:
            raise ProviderError("sina:bars", f"K线格式错误: {exc}") from exc
        return self._deduplicate(require_rows(records, "sina:bars"), "time", "sina:bars")

    def calendar(self, start, end) -> list[date]:
        """功能：采集真实交易日历；输入：日期边界；输出：交易日列表，拒绝越过源覆盖期。"""
        self._range(start, end)
        rows = self.runner.call("tool_trade_date_hist_sina")
        try:
            days = sorted({parse_date(row["trade_date"]) for row in rows})
        except (ValueError, KeyError, TypeError) as exc:
            raise ProviderError("sina:calendar", "交易日历格式错误") from exc
        if not days or end > days[-1] and not (days[-1].weekday() == 4 and (end - days[-1]).days <= 2):
            raise ProviderError("sina:calendar", "交易日历未覆盖请求结束日期，不能推断休市")
        return require_rows([day for day in days if start <= day <= end], "sina:calendar")

    # 持有人自动采集已随东财数据源移除；历史数据与人工导入(/api/holders/import)仍可用。

    def navs(self, etf, start, end) -> list[NavRecord]:
        """功能：采集单只ETF历史单位净值（东财基金净值）；输入：ETF与日期范围；输出：元单位净值记录。

        交易所官网无结构化净值接口，净值由基金公司披露、东财聚合转载；每页固定20条，
        按startDate/endDate过滤，节流防封。累计净值不入库（仅单位净值参与净流入计算）。
        """
        # 净值回填需要数年历史，不沿用份额的366日上限，独立放宽到3660日。
        if start > end or (end - start).days + 1 > 3660:
            raise ProviderError("validation", "净值日期顺序错误或超过3660日上限")
        if end > self.clock().astimezone(SHANGHAI).date():
            raise ProviderError("validation", "禁止请求未来日期")
        records, page, fetched = [], 1, 0
        while True:
            payload = self.http.json("eastmoney:navs", "https://api.fund.eastmoney.com/f10/lsjz", params={
                "fundCode": etf.code, "pageIndex": page, "pageSize": NAV_PAGE_SIZE,
                "startDate": start.isoformat(), "endDate": end.isoformat(),
            }, headers=EM_HEADERS)
            try:
                rows = (payload.get("Data") or {}).get("LSJZList") or []
                total = int(payload.get("TotalCount") or 0)
                if not isinstance(rows, list) or total < 0 or total > 100000:
                    raise ValueError("东财净值返回结构非法")
                for row in rows:
                    day = parse_date(row["FSRQ"])
                    if not start <= day <= end or day > self.clock().date():
                        continue  # 分页跨区间边界行直接过滤。
                    records.append(NavRecord(code=etf.code, trade_date=day,
                                             nav=number(row["DWJZ"], positive=True),
                                             **self._meta("eastmoney:navs")))
                fetched += len(rows)
                if not rows or fetched >= total or page >= 5000:
                    break
                page += 1
                sleep(NAV_THROTTLE_SECONDS)
            except (ValueError, KeyError, TypeError) as exc:
                raise ProviderError("eastmoney:navs", f"东财净值格式错误: {exc}") from exc
        return self._deduplicate(require_rows(records, "eastmoney:navs"), "trade_date", "eastmoney:navs")

    def navs_snapshot(self) -> dict:
        """功能：一次请求同花顺全市场ETF最新净值；输入：无；输出：代码到(净值,日期,名称)映射。

        仅最新一日（无历史），用作东财日更的交叉校验与兜底源；跨境标的通常为T-1净值。
        """
        response = self.http.get("ths:navs",
            "https://fund.10jqka.com.cn/data/Net/info/ETF_rate_desc_0_0_1_9999_0_0_0_jsonp_g.html",
            headers=THS_HEADERS)
        try:
            payload = json.loads(response.text[2:-1])
            rows = payload["data"]["data"]
            if not isinstance(rows, dict) or not rows:
                raise ValueError("同花顺净值快照结构非法")
            result = {}
            for key, row in rows.items():
                code = str(row.get("code") or "").zfill(6)
                nav_text, day_text = str(row.get("newnet") or ""), str(row.get("newdate") or "")
                if not re.fullmatch(r"\d{6}", code) or not nav_text or not day_text:
                    continue  # 非ETF或字段缺失的行不进快照。
                result[code] = (number(nav_text, positive=True), parse_date(day_text), str(row.get("name") or ""))
            return require_rows(result, "ths:navs")
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise ProviderError("ths:navs", f"同花顺净值快照格式错误: {exc}") from exc

    def index_bars(self, group, start, end) -> list:
        """功能：采集组的基准指数日线；输入：组名与区间；输出：IndexRecord列表。

        新浪系akshare白名单函数一次返回全历史，客户端按区间过滤；近似基准与
        生效起点由indexes.py配置声明，发布前的拼接序列剔除。
        """
        from .indexes import index_entry
        entry = index_entry(group)
        if entry is None:
            raise ProviderError("validation", f"{group}无基准指数配置")
        function, symbol, display, effective = entry
        from datetime import date as _date
        effective_day = _date.fromisoformat(effective)
        rows = self.runner.call(function, symbol=symbol)
        records = []
        try:
            for row in rows:
                day = parse_date(row["date"])
                if not start <= day <= end or day < effective_day:
                    continue
                close = number(row["close"], positive=True)
                # 指数源带OHLC则存全量；现货类源（如沪金）仅收盘价，蜡烛退化为平烛。
                open_ = number(row.get("open"), positive=True, optional=True) if "open" in row else None
                high = number(row.get("high"), positive=True, optional=True) if "high" in row else None
                low = number(row.get("low"), positive=True, optional=True) if "low" in row else None
                from ..models import IndexRecord
                records.append(IndexRecord(code=group, trade_date=day, close=close,
                                           open=open_, high=high, low=low, **self._meta("sina:index")))
        except (ValueError, KeyError, TypeError) as exc:
            raise ProviderError("sina:index", f"指数日线格式错误: {exc}") from exc
        return self._deduplicate(require_rows(records, "sina:index"), "trade_date", "sina:index")

    def market(self, start, end) -> list[MarketRecord]:
        """功能：采集沪深股票成交额与融资余额；输入：日期；输出：双方完整相加的元指标。"""
        self._range(start, end)
        days = self.calendar(start, end)
        result = []
        payload = self.http.json("sse:margin", "https://query.sse.com.cn/marketdata/tradedata/queryMargin.do",
            params={"beginDate": start.strftime("%Y%m%d"), "endDate": end.strftime("%Y%m%d"),
                    "isPagination": "true", "pageHelp.pageSize": "5000", "pageHelp.pageNo": "1",
                    "tabType": "", "stockCode": ""}, headers=HEADERS)
        try:
            margin_rows = payload["result"]
            if not isinstance(margin_rows, list):
                raise ValueError("沪市融资result不是数组")
            total = int(payload.get("pageHelp", {}).get("total", len(margin_rows)))
            if total > len(margin_rows):
                raise ValueError("沪市融资响应截断")
            sh_margin = {}
            for row in margin_rows:
                actual = parse_date(row["opDate"])
                if not start <= actual <= end or actual in sh_margin:
                    raise ValueError("沪市融资源日期范围错误或重复")
                sh_margin[actual] = number(row["rzye"])
            for day in days:
                sh_turnover = self.http.json("sse:turnover", "https://query.sse.com.cn/commonQuery.do",
                    params={"sqlId": "COMMON_SSE_SJ_GPSJ_CJGK_MRGK_C", "PRODUCT_CODE": "01,02,03,11,17",
                            "type": "inParams", "SEARCH_DATE": day.isoformat()}, headers=HEADERS)
                rows = sh_turnover["result"]
                if not isinstance(rows, list) or not rows or any(parse_date(r["TRADE_DATE"]) != day for r in rows):
                    raise ValueError("沪市成交源日期错误/多日期")
                stocks = [r for r in rows if str(r.get("PRODUCT_CODE")) == "17"]
                if len(stocks) != 1:
                    raise ValueError("沪市股票成交汇总不唯一")
                sh_value = float(Decimal(str(number(stocks[0]["TRADE_AMT"]))) * 100000000)
                sz_turnover = self._sz_market_table("1803_sczm", day, "txtQueryDate")
                stock_rows = [r for r in sz_turnover["data"] if str(r.get("lbmc", "")).strip() == "股票"]
                if len(stock_rows) != 1:
                    raise ValueError("深市股票成交汇总不唯一")
                sz_value = amount_from_metadata(stock_rows[0]["cjje"], sz_turnover["metadata"]["cols"]["cjje"])
                sz_margin = self._sz_market_table("1837_xxpl", day, "txtDate")
                if len(sz_margin["data"]) != 1:
                    raise ValueError("深市融资汇总不唯一，不能取第一条")
                margin = amount_from_metadata(sz_margin["data"][0]["jrrzye"], sz_margin["metadata"]["cols"]["jrrzye"])
                result.append(MarketRecord(trade_date=day, metric="turnover", value=sh_value + sz_value,
                    **self._meta("sse+szse:turnover")))
                result.append(MarketRecord(trade_date=day, metric="margin",
                    value=sh_margin[day] + margin, **self._meta("sse+szse:margin")))
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise ProviderError("sse+szse:market", f"市场源日期/单位不完整或错误: {exc}") from exc
        return require_rows(result, "sse+szse:market")

    def _sz_market_table(self, catalog, day, date_parameter):
        """功能：核验深市原始报告元信息日期；输入：固定报告ID、日期；输出：唯一tab1报告表。"""
        payload = self.http.json("szse:market", "https://www.szse.cn/api/report/ShowReport/data",
            params={"SHOWTYPE": "JSON", "CATALOGID": catalog, date_parameter: day.isoformat()},
            headers={**HEADERS, "Referer": "https://www.szse.cn/"})
        if not isinstance(payload, list):
            raise ValueError("深市市场报告不是数组")
        tables = [table for table in payload if table.get("metadata", {}).get("tabkey") == "tab1"]
        if len(tables) != 1:
            raise ValueError("深市tab1报告不唯一")
        table = tables[0]
        metadata = table["metadata"]
        if metadata.get("catalogid") != catalog or parse_date(metadata["subname"]) != day:
            raise ValueError("深市源统计日期与请求不符，拒绝旧报告冒充今日")
        if table.get("error") or not isinstance(table.get("data"), list):
            raise ValueError("深市报告错误或无data数组")
        for row in table["data"]:
            for key in ("日期", "trade_date", "TRADE_DATE", "opDate"):
                if key in row and parse_date(row[key]) != day:
                    raise ValueError("深市行日期与元信息冲突/多日期")
        return table

    def close(self):
        """功能：关闭网络连接；输入：无；输出：无。"""
        self.http.close()


def amount_from_metadata(value, label):
    """功能：按原始列头明确金额单位转元；输入：值与列头；输出：元金额，未知单位拒绝。"""
    if "亿元" in label:
        multiplier = 100000000
    elif "万元" in label:
        multiplier = 10000
    elif re.search(r"[（(]元[）)]", label):
        multiplier = 1
    else:
        raise ValueError("金额单位未知，不沿用AKShare历史文档假定元")
    return float(Decimal(str(number(value))) * multiplier)
