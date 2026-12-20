# -*- coding: utf-8 -*-
"""
ADL 观察器核心逻辑单元测试
==========================

功能：用模拟行情数据验证 ADL/ADR/OBOS/均线的计算正确性，
      以及顶背离、底背离、健康普涨三个典型场景的检测。
输入：无（数据全部由 make_day 模拟生成）。
输出：无（unittest 断言失败即报错；全部通过打印 OK）。

运行方式（在 extension/ADL 目录下）：
    .venv\\Scripts\\python -X utf8 -m unittest test_adl -v
"""

import unittest

import adl


def make_day(date, index_close, up, down, flat=100):
    """功能：构造单日汇总数据（模拟 compute_days 的输出）。
    输入：日期、指数收盘、上涨/下跌家数、平盘家数。
    输出：单日数据字典。
    """
    return {
        "日期": date,
        "指数收盘": round(index_close, 2),
        "指数涨跌": 1.0,
        "上涨家数": up,
        "下跌家数": down,
        "平盘家数": flat,
        "有效家数": up + down + flat,
        "一字涨停": 0,
        "一字跌停": 0,
    }


class TestDecorateDays(unittest.TestCase):
    """验证 ADL / 均线 / ADR / OBOS / 单日比的计算。"""

    def setUp(self):
        """功能：构造 30 天模拟数据（前段广度强、后段广度弱）。"""
        self.days = []
        for i in range(30):
            if i < 15:
                up, down = 2200, 1400
            else:
                up, down = 1200, 2400
            self.days.append(
                make_day("2026-11-%02d" % (i + 1), 3300 + i * 10, up, down)
            )

    def test_adl_cumulative(self):
        """ADL 应等于逐日（上涨家数-下跌家数）的累加和。"""
        adl.decorate_days(self.days, 10, 10)
        expect = 0
        for i, day in enumerate(self.days):
            expect += day["上涨家数"] - day["下跌家数"]
            self.assertEqual(day["ADL"], expect, "第 %d 天 ADL 累加错误" % i)

    def test_adl_ma(self):
        """均线不足周期应为 None，满窗口后应等于前 N 个 ADL 的均值。"""
        adl.decorate_days(self.days, 10, 10)
        self.assertIsNone(self.days[8]["ADL_MA"], "不足周期应返回 None")
        expect = sum(day["ADL"] for day in self.days[:10]) / 10.0
        self.assertAlmostEqual(self.days[9]["ADL_MA"], expect, places=9)
        expect_last = sum(day["ADL"] for day in self.days[-10:]) / 10.0
        self.assertAlmostEqual(self.days[-1]["ADL_MA"], expect_last, places=9)

    def test_adr_obos_rolling(self):
        """ADR/OBOS 不足周期应为 None，满窗口后应等于前 N 日的滚动比值/差值。"""
        adl.decorate_days(self.days, 10, 10)
        self.assertIsNone(self.days[8]["ADR"])
        self.assertIsNone(self.days[8]["OBOS"])
        head = self.days[:10]
        self.assertAlmostEqual(
            self.days[9]["ADR"],
            sum(d["上涨家数"] for d in head) / sum(d["下跌家数"] for d in head),
            places=9,
        )
        self.assertEqual(
            self.days[9]["OBOS"],
            sum(d["上涨家数"] - d["下跌家数"] for d in head),
        )
        # 后段广度弱：ADR 应明显小于 1、OBOS 为负
        self.assertLess(self.days[-1]["ADR"], 1.0)
        self.assertLess(self.days[-1]["OBOS"], 0)

    def test_daily_ratio(self):
        """单日比 = 上涨/下跌；下跌家数为零时无定义。"""
        adl.decorate_days(self.days, 10, 10)
        self.assertAlmostEqual(self.days[0]["单日比"], 2200 / 1400, places=9)
        edge = [make_day("2026-11-01", 3300, 3000, 0)]
        adl.decorate_days(edge, 5, 5)
        self.assertIsNone(edge[0]["单日比"])


class TestDivergence(unittest.TestCase):
    """验证顶背离 / 底背离 / 健康普涨三场景的检测。"""

    def test_top_divergence(self):
        """权重诱多：后段指数创新高、ADL 反而更低 → 顶背离。"""
        days = []
        index = 3300.0
        for i in range(30):
            if i < 15:
                index += 8
                up, down = 2200, 1400  # 前段广度强，指数与ADL同步上行
            else:
                index += 15  # 指数加速创新高
                up, down = 1200, 2400  # 广度转弱（少数权重独拉）
            days.append(make_day("2026-11-%02d" % (i + 1), index, up, down))
        adl.decorate_days(days, 10, 10)
        result = adl.detect_divergence(days, 30)
        self.assertTrue(result["顶背离"], "应检出顶背离")
        self.assertFalse(result["底背离"])

    def test_bottom_divergence(self):
        """杀跌衰竭：后段指数创新低但广度转正、ADL 走平回升 → 底背离。
        说明：ADL 是累计值，若后段每天仍净跌（哪怕收窄），ADL 必然继续
              创新低、不构成经典底背离；真实底背离形态是广度先于指数企稳。
        """
        days = []
        index = 3400.0
        for i in range(30):
            if i < 15:
                index -= 10
                up, down = 1000, 2800  # 前段恐慌杀跌，广度极弱
            else:
                index -= 18  # 指数仍继续创新低
                up, down = 2100, 2000  # 广度已转正，ADL 走平回升
            days.append(make_day("2026-11-%02d" % (i + 1), index, up, down))
        adl.decorate_days(days, 10, 10)
        result = adl.detect_divergence(days, 30)
        self.assertTrue(result["底背离"], "应检出底背离")
        self.assertFalse(result["顶背离"])

    def test_healthy_rally(self):
        """健康普涨：指数与 ADL 同步新高 → 无背离、同步新高。"""
        days = []
        index = 3300.0
        for i in range(30):
            index += 8 if i < 15 else 12
            up, down = (2000, 1500) if i < 15 else (2300, 1300)
            days.append(make_day("2026-11-%02d" % (i + 1), index, up, down))
        adl.decorate_days(days, 10, 10)
        result = adl.detect_divergence(days, 30)
        self.assertFalse(result["顶背离"])
        self.assertTrue(result["同步新高"], "应识别为同步新高")

    def test_insufficient_data(self):
        """有效数据不足 12 天时应返回 None，不误报。"""
        days = [make_day("2026-11-%02d" % (i + 1), 3300 + i, 2000, 1500) for i in range(10)]
        adl.decorate_days(days, 5, 5)
        self.assertIsNone(adl.detect_divergence(days, 60))


class TestLabels(unittest.TestCase):
    """验证 ADR 分档标签、OBOS 格式化与代码映射。"""

    def test_adr_label(self):
        """ADR 分档边界值检查。"""
        self.assertEqual(adl.adr_label(None), "数据不足")
        self.assertEqual(adl.adr_label(0.4), "广度超卖·极端弱势")
        self.assertEqual(adl.adr_label(0.7), "广度偏弱")
        self.assertEqual(adl.adr_label(1.0), "广度均衡")
        self.assertEqual(adl.adr_label(1.4), "广度偏强")
        self.assertEqual(adl.adr_label(2.0), "广度超买·情绪过热")

    def test_format_signed(self):
        """OBOS 带符号格式化与 None 处理。"""
        self.assertEqual(adl.format_signed(6000), "+6000")
        self.assertEqual(adl.format_signed(-1200), "-1200")
        self.assertEqual(adl.format_signed(None), "   --")

    def test_to_symbol(self):
        """股票代码 → 腾讯行情代码映射（沪/深/北交所三市场）。"""
        self.assertEqual(adl.to_symbol("600519"), "sh600519")  # 沪市主板
        self.assertEqual(adl.to_symbol("688981"), "sh688981")  # 科创板
        self.assertEqual(adl.to_symbol("000001"), "sz000001")  # 深市主板
        self.assertEqual(adl.to_symbol("300750"), "sz300750")  # 创业板
        self.assertEqual(adl.to_symbol("002594"), "sz002594")  # 深市中小板
        self.assertEqual(adl.to_symbol("920002"), "bj920002")  # 北交所新代码段
        self.assertEqual(adl.to_symbol("830799"), "bj830799")  # 北交所老代码段
        self.assertEqual(adl.to_symbol("430047"), "bj430047")  # 北交所老代码段
        self.assertEqual(adl.to_symbol("870357"), "bj870357")  # 北交所老代码段

    def test_to_index_symbol(self):
        """指数代码 → 腾讯行情代码映射。"""
        self.assertEqual(adl.to_index_symbol("000001"), "sh000001")  # 上证指数
        self.assertEqual(adl.to_index_symbol("000300"), "sh000300")  # 沪深300
        self.assertEqual(adl.to_index_symbol("399006"), "sz399006")  # 创业板指


if __name__ == "__main__":
    unittest.main(verbosity=2)
