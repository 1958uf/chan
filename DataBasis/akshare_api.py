"""akshare 数据源实现（纯净版）。

功能：从 akshare 获取 A 股/指数 K 线，返回 KBar。
设计：迁移自 DataAPI/AkshareAPI.py，唯一变化 yield CKLine_Unit(dict) -> yield KBar(...)，时间产出 datetime。
依赖：akshare、pandas、Common.CEnum/Common.func_util，不依赖缠论 K 线对象。
"""
from datetime import datetime
from typing import Iterable

import akshare as ak
import pandas as pd

from Common.CEnum import AUTYPE, KL_TYPE
from Common.func_util import str2float

from .kbar import KBar
from .stock_api import CStockApi


def parse_date(date_val) -> datetime:
    """解析 akshare 日期为 datetime。
    功能：兼容 pd.Timestamp、字符串（2021-09-13 / 20210913）及其他类型
    输入：date_val - 日期值
    输出：datetime（时分秒为 0）
    """
    if isinstance(date_val, pd.Timestamp):
        return datetime(date_val.year, date_val.month, date_val.day)
    if isinstance(date_val, str):
        if len(date_val) == 10:  # 2021-09-13
            year = int(date_val[:4])
            month = int(date_val[5:7])
            day = int(date_val[8:10])
        else:  # 20210913
            year = int(date_val[:4])
            month = int(date_val[4:6])
            day = int(date_val[6:8])
        return datetime(year, month, day)
    # 其他类型尝试转换
    date_str = str(date_val)[:10]
    return datetime(int(date_str[:4]), int(date_str[5:7]), int(date_str[8:10]))


class CAkshare(CStockApi):
    """使用 akshare 获取 A 股数据。
    功能：实现 CStockApi，从 akshare 拉取 K 线返回 KBar。
    """

    def __init__(self, code, k_type=KL_TYPE.K_DAY, begin_date=None, end_date=None, autype=AUTYPE.QFQ):
        super(CAkshare, self).__init__(code, k_type, begin_date, end_date, autype)

    def get_kl_data(self) -> Iterable[KBar]:
        """获取 K 线数据。
        功能：个股用新浪通道 stock_zh_a_daily（东财 stock_zh_a_hist 在本网络环境不可用，已弃用），
             指数用 stock_zh_index_daily；周线/月线由日线重采样得到
        输出：Iterable[KBar]
        """
        # 转换复权类型
        adjust_dict = {AUTYPE.QFQ: "qfq", AUTYPE.HFQ: "hfq", AUTYPE.NONE: ""}
        adjust = adjust_dict.get(self.autype, "qfq")

        # 格式化日期（新浪接口用 YYYYMMDD 字符串）
        start_date = self.begin_date.replace("-", "") if self.begin_date else "19900101"
        end_date = self.end_date.replace("-", "") if self.end_date else "20991231"

        if self.is_stock:
            # 新浪通道要求带交易所前缀的代码（如 sz000001）；
            # 若传入裸 6 位代码则自动推断前缀：6 开头为沪市，其余为深市
            if self.code.startswith(("sh", "sz")):
                symbol = self.code
            elif len(self.code) == 6 and self.code.isdigit():
                symbol = ("sh" if self.code.startswith("6") else "sz") + self.code
            else:
                raise Exception(f"akshare新浪通道无法识别的股票代码: {self.code}")
            # 列 date/open/high/low/close/volume(股)/amount(元)/turnover(换手率)
            df = ak.stock_zh_a_daily(
                symbol=symbol,
                start_date=start_date,
                end_date=end_date,
                adjust=adjust,
            )
            df = df.rename(columns={
                'date': '日期',
                'open': '开盘',
                'high': '最高',
                'low': '最低',
                'close': '收盘',
                'volume': '成交量',
                'amount': '成交额',
                'turnover': '换手率',
            })
            # 周线/月线：新浪只有日线，由日线重采样
            if self.k_type in (KL_TYPE.K_WEEK, KL_TYPE.K_MON):
                df = self.__resample(df, self.k_type)
        else:
            df = ak.stock_zh_index_daily(symbol=self.code)
            df = df.rename(columns={
                'date': '日期',
                'open': '开盘',
                'high': '最高',
                'low': '最低',
                'close': '收盘',
                'volume': '成交量',
            })
            # 新版 akshare 的 date 列是 datetime.date 对象，统一转字符串后再过滤
            df['日期'] = df['日期'].astype(str)
            if 'amount' in df.columns:
                df['成交额'] = df['amount']
            else:
                df['成交额'] = 0
            # start/end_date 为 8 位无横线格式，日期列为 10 位带横线格式，统一为带横线再比较
            start_cmp = f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}"
            end_cmp = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:]}"
            if self.k_type in (KL_TYPE.K_WEEK, KL_TYPE.K_MON):
                df = self.__resample(df, self.k_type)
            df = df[(df['日期'] >= start_cmp) & (df['日期'] <= end_cmp)]

        for _, row in df.iterrows():
            yield KBar(
                time=parse_date(row['日期']),
                open=str2float(row['开盘']),
                high=str2float(row['最高']),
                low=str2float(row['最低']),
                close=str2float(row['收盘']),
                volume=str2float(row['成交量']),
                turnover=str2float(row.get('成交额', 0)),
                turnrate=str2float(row['换手率']) if '换手率' in row else None,
            )

    def SetBasciInfo(self):
        """设置基本信息。"""
        self.name = self.code
        if self.code.startswith('sh') or self.code.startswith('sz'):
            code_num = self.code[2:]
            if code_num.startswith('000') or code_num.startswith('399'):
                self.is_stock = False
            else:
                self.is_stock = True
        else:
            self.is_stock = True

    @classmethod
    def do_init(cls):
        pass

    @classmethod
    def do_close(cls):
        pass

    @staticmethod
    def __resample(df, k_type):
        """把日线重采样为周线/月线。
        功能：新浪通道只有日线，周线/月线按 开盘取首/最高取 max/最低取 min/收盘取尾/量额求和 聚合
        输入：df - 含中文列名（日期/开盘/最高/最低/收盘/成交量/...）的日线 DataFrame；
             k_type - KL_TYPE.K_WEEK 或 KL_TYPE.K_MON
        输出：按自然周（周一）或自然月聚合后的 DataFrame（列名不变）
        """
        freq = 'W-MON' if k_type == KL_TYPE.K_WEEK else 'MS'
        df = df.copy()
        df['日期'] = df['日期'].astype(str)
        df['_dt'] = pd.to_datetime(df['日期'])
        df = df.set_index('_dt')
        agg_map = {'日期': 'first', '开盘': 'first', '最高': 'max', '最低': 'min',
                   '收盘': 'last', '成交量': 'sum'}
        for col in ('成交额', '换手率'):
            if col in df.columns:
                agg_map[col] = 'sum'
        result = df.resample(freq).agg(agg_map).dropna(subset=['收盘'])
        # 聚合行的"日期"用该周期首个交易日，保证时间单调且落在周期内
        return result.reset_index(drop=True)
