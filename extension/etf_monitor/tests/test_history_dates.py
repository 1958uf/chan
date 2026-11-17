"""上市交易日补全与部分历史份额离线契约测试，不调用上游库、不联网。"""
from datetime import date, datetime
from io import BytesIO

import httpx
import pandas as pd
import pytest

from etf_monitor.config import Settings
from etf_monitor.models import ETF
from etf_monitor.providers.base import ProviderError, SHANGHAI
from etf_monitor.providers.catalogue import enrich_listing_dates, fetch_catalogue
from etf_monitor.providers.live import LiveProvider
from etf_monitor.providers.transport import BoundedHTTP

DAY = date(2026, 4, 2)
NOW = datetime(2026, 4, 2, 17, tzinfo=SHANGHAI)
SH = ETF(code="510300", name="沪深300ETF", exchange="sh", group="沪深300",
         catalogue_source="sse:catalogue:2026-04-02")
SZ = ETF(code="159919", name="嘉实沪深300ETF", exchange="sz", group="沪深300")
# 官方清单字段与已公开的上市日期固定样本；成立日期故意不同，不能取代上市日。
SSE_LIST = {"result": [{"fundCode": "510300", "listingDate": "20120528", "establishDate": "20120504"},
                       {"fundCode": "510050", "listingDate": "20050223"}], "pageHelp": {"total": 2}}
SZ_LIST = [{"基金代码": "159919", "基金简称": "嘉实沪深300ETF", "基金类别": "ETF",
            "上市日期": "2012-05-28", "成立日期": "2012-05-07"},
           {"基金代码": "159915", "基金简称": "创业板ETF", "基金类别": "ETF", "上市日期": "2011-12-09"}]


def workbook(rows, columns=None):
    """功能：生成固定Excel样本；输入：原始行、可选列头；输出：工作簿字节。"""
    stream = BytesIO()
    pd.DataFrame(rows, columns=columns).to_excel(stream, index=False)
    return stream.getvalue()


def provider(handler):
    """功能：注入完全离线HTTP与禁止上游运行的替身；输入：处理器；输出：真实门面。"""
    class ForbiddenRunner:
        """上游运行保护替身。"""

        def call(self, *args, **kwargs):
            """功能：拒绝上游库调用；输入：任意参数；输出：断言失败。"""
            raise AssertionError("日期和份额不应调用AKShare")

    settings = Settings(request_timeout=1, max_retries=0)
    http = BoundedHTTP(settings, client=httpx.Client(transport=httpx.MockTransport(handler)))
    return LiveProvider(settings, http=http, runner=ForbiddenRunner(), clock=lambda: NOW)


def test_listing_enrichment_batched_official_fields_preserves_metadata():
    """功能：批量补全两市官方上市日；输入：固定清单；输出：日期及可追溯字段，不改变分类。"""
    calls = []
    retained = SH.model_copy(update={"code": "510050", "listed_on": date(2005, 2, 23)})

    def handle(request):
        """功能：核对官方批量请求；输入：HTTP；输出：固定官方清单。"""
        calls.append(request)
        if request.url.host == "query.sse.com.cn":
            assert request.url.path == "/commonSoaQuery.do"
            assert request.url.params["sqlId"] == "FUND_LIST"
            assert request.url.params["pageHelp.pageSize"] == "500"
            return httpx.Response(200, json=SSE_LIST)
        assert request.url.host == "fund.szse.cn"
        assert request.url.params["CATALOGID"] == "1000_lf"
        return httpx.Response(200, content=workbook(SZ_LIST))

    live = provider(handle)
    try:
        result = enrich_listing_dates(live, [SZ, retained, SH])
    finally:
        live.close()
    assert len(calls) == 2
    assert [etf.code for etf in result] == [SZ.code, retained.code, SH.code]
    assert result[0].listed_on == result[2].listed_on == date(2012, 5, 28)
    assert result[1].model_dump() == retained.model_dump()
    assert SH.listed_on is None and SZ.listed_on is None
    for original, enriched in zip([SZ, retained, SH], result):
        assert original.model_dump(exclude={"listed_on", "catalogue_source"}) == enriched.model_dump(
            exclude={"listed_on", "catalogue_source"})
    assert "#上市日期" in result[0].catalogue_source
    assert "#listingDate" in result[2].catalogue_source
    assert result[2].catalogue_source.startswith(SH.catalogue_source + "|")


def test_existing_dates_and_empty_list_do_not_request():
    """功能：已有日期与空标的不请求；输入：已知日期；输出：原有元数据。"""
    def handle(_):
        """功能：防止多余请求；输入：HTTP；输出：断言失败。"""
        raise AssertionError("无需补全")

    live = provider(handle)
    etf = SH.model_copy(update={"listed_on": date(2012, 5, 28)})
    try:
        assert enrich_listing_dates(live, [etf]) == [etf]
        assert enrich_listing_dates(live, []) == []
    finally:
        live.close()


@pytest.mark.parametrize("payload", [
    {"result": [{"fundCode": "510300", "establishDate": "20120504"}], "pageHelp": {"total": 1}},
    {"result": [], "pageHelp": {"total": 0}},
    {"result": [], "pageHelp": {"total": 1}},
    {"result": SSE_LIST["result"] * 2},
    {"result": SSE_LIST["result"], "pageHelp": {"total": 5001}},
    {"result": [{"fundCode": "510300", "listingDate": "2026-04-03"}]},
    {"result": [{"fundCode": "510300", "listingDate": "2026-03-28"}]},
    {"result": [{"fundCode": "510300", "listingDate": "不是日期"}]},
    {"result": [{"fundCode": "159919", "listingDate": "20120528"}]},
    {"result": None},
])
def test_unknown_or_invalid_listing_does_not_fabricate_date(payload):
    """功能：缺失、坏日期与截断保持未知；输入：固定异常清单；输出：未知状态及来源。"""
    live = provider(lambda _: httpx.Response(200, json=payload))
    try:
        result = enrich_listing_dates(live, [SH])[0]
    finally:
        live.close()
    assert result.listed_on is None
    assert "listed_on=unknown" in result.catalogue_source
    assert "listing_reason=" in result.catalogue_source


def test_exchange_failure_keeps_other_market_valid():
    """功能：单市场补全失败不丢另一市日期；输入：沪市503深市Excel；输出：未知及有效日期。"""
    def handle(request):
        """功能：模拟单市场失败；输入：HTTP；输出：固定响应。"""
        return (httpx.Response(503) if request.url.host == "query.sse.com.cn" else
                httpx.Response(200, content=workbook(SZ_LIST)))

    live = provider(handle)
    try:
        result = enrich_listing_dates(live, [SH, SZ])
    finally:
        live.close()
    assert result[0].listed_on is None and "sse:listing_dates:error" in result[0].catalogue_source
    assert result[1].listed_on == date(2012, 5, 28)


def test_share_catalogue_first_date_never_infers_listing():
    """功能：日份额首记录不是上市证据；输入：无LIST_DATE目录；输出：保持未知。"""
    payload = {"result": [{"SEC_CODE": "510300", "SEC_NAME": "沪深300ETF", "STAT_DATE": DAY.isoformat()}]}
    live = provider(lambda _: httpx.Response(200, json=payload))
    try:
        assert fetch_catalogue(live, DAY, "sh")[0].listed_on is None
    finally:
        live.close()


def test_listing_pagination_is_bounded_and_complete():
    """功能：日期清单按页完整核验；输入：501行固定分页；输出：第二页日期成功。"""
    calls = []

    def handle(request):
        """功能：返回有界分页；输入：页号；输出：固定目录。"""
        calls.append(request)
        page = int(request.url.params["pageHelp.pageNo"])
        rows = ([{"fundCode": str(580000 + i), "listingDate": "20240102"} for i in range(500)]
                if page == 1 else SSE_LIST["result"][:1])
        return httpx.Response(200, json={"result": rows, "pageHelp": {"total": 501}})

    live = provider(handle)
    try:
        assert enrich_listing_dates(live, [SH])[0].listed_on == date(2012, 5, 28)
    finally:
        live.close()
    assert len(calls) == 2


def test_partial_retains_valid_records_and_strict_still_rejects_missing():
    """功能：部分无数据保留有效记录；输入：沪市有效深市空表；输出：缺失代码，严格接口拒绝。"""
    payload = {"result": [{"SEC_CODE": SH.code, "STAT_DATE": DAY.isoformat(), "TOT_VOL": "100.25"}]}
    empty = workbook([], ["日期", "基金代码", "基金规模(份)"])

    def handle(request):
        """功能：模拟两市部分数据；输入：HTTP；输出：沪市JSON及深市空Excel。"""
        return (httpx.Response(200, json=payload) if request.url.host == "query.sse.com.cn" else
                httpx.Response(200, content=empty))

    live = provider(handle)
    try:
        result = live.shares_partial(DAY, DAY, [SH, SZ])
        assert result["missing_codes"] == [SZ.code]
        assert len(result["records"]) == 1
        assert result["records"][0].shares == 1002500
        assert result["records"][0].quality == "valid"
        with pytest.raises(ProviderError, match="部分ETF"):
            live.shares(DAY, DAY, [SH, SZ])
    finally:
        live.close()


@pytest.mark.parametrize("etfs,expected", [([SH], [SH.code]), ([SH.model_copy(update={"enabled": False})], []), ([], [])])
def test_partial_explicit_empty_window(etfs, expected):
    """功能：空窗显式返回不造零；输入：空日份额与标的；输出：records空、缺失代码。"""
    live = provider(lambda _: httpx.Response(200, json={"result": []}))
    try:
        assert live.shares_partial(DAY, DAY, etfs) == {"records": [], "missing_codes": expected}
        with pytest.raises(ProviderError) as error:
            live.shares(DAY, DAY, etfs)
        assert error.value.status == "empty"
    finally:
        live.close()


@pytest.mark.parametrize("exchange", ["sh", "sz"])
def test_prelisting_records_excluded_and_listing_day_included(exchange):
    """功能：上市前份额不作上市历史，上市当天可用；输入：两日样本；输出：仅上市日记录。"""
    etf = (SH if exchange == "sh" else SZ).model_copy(update={"listed_on": DAY})
    start = date(2026, 4, 1)

    def handle(request):
        """功能：按交易所返回固定前后日期；输入：HTTP；输出：两种份额表。"""
        if exchange == "sh":
            return httpx.Response(200, json={"result": [{"SEC_CODE": etf.code,
                "STAT_DATE": request.url.params["STAT_DATE"], "TOT_VOL": "2"}]})
        days = [start, DAY] if request.url.params["txtEnd"] == DAY.isoformat() else [start]
        return httpx.Response(200, content=workbook([
            {"基金代码": etf.code, "日期": day.isoformat(), "基金规模(份)": 20000} for day in days]))

    live = provider(handle)
    try:
        result = live.shares_partial(start, DAY, [etf])
        assert result["missing_codes"] == []
        assert [r.trade_date for r in result["records"]] == [DAY]
        assert result["records"][0].shares == 20000
        assert live.shares_partial(start, start, [etf]) == {"records": [], "missing_codes": [etf.code]}
        with pytest.raises(ProviderError) as error:
            live.shares(start, start, [etf])
        assert error.value.status == "empty"
    finally:
        live.close()


@pytest.mark.parametrize("payload", [
    {"result": [{"SEC_CODE": SH.code, "STAT_DATE": "2026-04-01", "TOT_VOL": "1"}]},
    {"result": [{"SEC_CODE": SH.code, "STAT_DATE": DAY.isoformat(), "TOT_VOL": "nan"}]},
    {"result": [{"SEC_CODE": SH.code, "STAT_DATE": DAY.isoformat(), "TOT_VOL": "1份"}]},
    {"result": [{"SEC_CODE": SH.code, "STAT_DATE": DAY.isoformat(), "TOT_VOL": -1}]},
    {"result": [{"SEC_CODE": SH.code, "STAT_DATE": DAY.isoformat(), "TOT_VOL": 1},
                {"SEC_CODE": SH.code, "STAT_DATE": DAY.isoformat(), "TOT_VOL": 2}]},
    {"result": [], "pageHelp": {"total": 2}},
])
def test_partial_does_not_relax_date_unit_conflict_or_truncation(payload):
    """功能：部分模式仍拒绝坏日期单位冲突截断；输入：坏JSON；输出：来源异常。"""
    live = provider(lambda _: httpx.Response(200, json=payload))
    try:
        with pytest.raises(ProviderError):
            live.shares_partial(DAY, DAY, [SH])
    finally:
        live.close()


@pytest.mark.parametrize("columns,rows", [
    (["日期", "基金代码", "基金规模(万份)"], [[DAY.isoformat(), SZ.code, 1]]),
    (["日期", "基金代码", "基金规模(份)"], [["2026-04-01", SZ.code, 1]]),
    (["日期", "基金代码", "基金规模(份)"], [[DAY.isoformat(), SZ.code, "NaN"]]),
])
def test_partial_szse_wrong_unit_date_and_missing_value_rejected(columns, rows):
    """功能：深市部分模式严格校验单位日期；输入：坏Excel；输出：来源异常。"""
    live = provider(lambda _: httpx.Response(200, content=workbook(rows, columns)))
    try:
        with pytest.raises(ProviderError) as error:
            live.shares_partial(DAY, DAY, [SZ])
        assert error.value.source == "szse:shares"
    finally:
        live.close()


@pytest.mark.parametrize("listed", [None, "2026-04-03", "不是日期"])
def test_szse_missing_or_bad_listing_returns_unknown(listed):
    """功能：深市无上市字段不能改用成立日；输入：固定Excel；输出：未知元数据。"""
    row = {**SZ_LIST[0], "上市日期": listed}
    live = provider(lambda _: httpx.Response(200, content=workbook([row])))
    try:
        etf = enrich_listing_dates(live, [SZ])[0]
        assert etf.listed_on is None
        assert "listed_on=unknown" in etf.catalogue_source
    finally:
        live.close()


def test_listing_lifecycle_conflict_remains_unknown():
    """功能：上市日与退出日冲突不绕过模型约束；输入：退出较早标的；输出：未知。"""
    etf = SH.model_copy(update={"delisted_on": date(2012, 5, 1)})
    live = provider(lambda _: httpx.Response(200, json=SSE_LIST))
    try:
        result = enrich_listing_dates(live, [etf])[0]
        assert result.listed_on is None
        assert "退出日期冲突" in result.catalogue_source
    finally:
        live.close()


@pytest.mark.parametrize("exchange", ["sh", "sz"])
def test_prelisting_filter_never_hides_invalid_units(exchange):
    """功能：上市前坏数据仍拒绝；输入：上市前无效份额；输出：来源错误而非空成功。"""
    etf = (SH if exchange == "sh" else SZ).model_copy(update={"listed_on": DAY})
    start = date(2026, 4, 1)
    payload = {"result": [{"SEC_CODE": etf.code, "STAT_DATE": start.isoformat(), "TOT_VOL": "NaN"}]}
    content = workbook([{"基金代码": etf.code, "日期": start.isoformat(), "基金规模(份)": "NaN"}])
    live = provider(lambda _: (httpx.Response(200, json=payload) if exchange == "sh" else
                               httpx.Response(200, content=content)))
    try:
        with pytest.raises(ProviderError):
            live.shares_partial(start, start, [etf])
    finally:
        live.close()


def test_partial_deduplicates_and_preserves_range_guard():
    """功能：部分模式去重且仍拒绝未来范围；输入：重复及未来请求；输出：单记录及校验异常。"""
    row = {"SEC_CODE": SH.code, "STAT_DATE": DAY.isoformat(), "TOT_VOL": 1}
    live = provider(lambda _: httpx.Response(200, json={"result": [row, row]}))
    try:
        assert len(live.shares_partial(DAY, DAY, [SH])["records"]) == 1
        with pytest.raises(ProviderError) as error:
            live.shares_partial(DAY, date(2026, 4, 3), [SH])
        assert error.value.source == "validation"
    finally:
        live.close()
