# -*- coding: utf-8 -*-
"""
一次性数据验证脚本：全市场逐股统计涨跌家数，核对 11-25 ~ 12-01 的数值。
功能：用腾讯行情接口拉取沪深京全部 A 股日K线，按日统计上涨/下跌/平盘家数。
输入：无（命令行运行，结果打印到控制台）。
输出：逐日涨跌家数表，用于和行情软件显示的全市场涨跌家数核对。
说明：验证通过后此脚本即可删除，正式逻辑由重构后的 adl.py 承担。
"""

import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, ".")
import adl  # 复用现有工具里的 Fetcher / fetch_kline / fetch_board_codes


def main():
    """功能：拉全市场个股K线并逐日统计涨跌家数；输入：无；输出：控制台表格。"""
    fetcher = adl.Fetcher()
    print("步骤1：枚举全市场股票列表（腾讯排行榜 aStock，沪深+京）…")
    codes = adl.fetch_board_codes(fetcher, "aStock", ["sh", "sz", "bj"])
    print("  共 %d 只" % len(codes))

    print("步骤2：并发拉取每只股票最近 190 根日K线（前复权）…")
    stocks = {}
    lock = threading.Lock()
    done = [0]
    failed = []

    def worker(code):
        try:
            return code, adl.fetch_kline(fetcher, adl.to_symbol(code), 190)
        except Exception:
            with lock:
                failed.append(code)
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(worker, code) for code in codes]
        for future in as_completed(futures):
            result = future.result()
            if result and result[1]:
                stocks[result[0]] = {row[0]: row for row in result[1]}
            with lock:
                done[0] += 1
                if done[0] % 500 == 0 or done[0] == len(codes):
                    print("  进度：%d/%d" % (done[0], len(codes)))
    print("  成功 %d 只，失败 %d 只" % (len(stocks), len(failed)))

    print("步骤3：核对近几个交易日的全市场涨跌家数（重点：11-27、11-30）…")
    # 收集所有出现过的交易日并取最近7个
    all_dates = set()
    for rows in stocks.values():
        all_dates.update(rows.keys())
    dates = sorted(all_dates)[-7:]
    print("  %-12s %6s %6s %6s %8s" % ("日期", "上涨", "下跌", "平盘", "涨跌比"))
    for date in dates:
        up = down = flat = 0
        for rows in stocks.values():
            row = rows.get(date)
            if row is None:
                continue
            pct = row[5]
            if pct > 0:
                up += 1
            elif pct < 0:
                down += 1
            else:
                flat += 1
        ratio = "%.2f" % (up / down) if down else "--"
        print("  %-12s %6d %6d %6d %8s" % (date, up, down, flat, ratio))
    fetcher.close()


if __name__ == "__main__":
    main()
