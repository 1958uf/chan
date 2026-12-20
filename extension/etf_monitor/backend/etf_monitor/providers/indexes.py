"""基准指数配置：观察分组到新浪系指数日线源的映射，近似基准显式标注。

功能：定义每个指数组叠加的基准指数（akshare白名单函数、symbol与展示名），
新浪无对应指数的组用近似基准或不叠加；数据起点由源覆盖决定。
输入：无；输出：常量映射表。
"""
# 组名 -> (akshare函数名, symbol, 展示名, 数据生效起点)
# 生效起点用于剔除发布前拼接近似序列（如中证A500复用旧代码000510）。
INDEX_MAP = {
    "全部宽基": ("stock_zh_index_daily", "sh000001", "上证指数", "2010-01-01"),
    "上证50": ("stock_zh_index_daily", "sh000016", "上证50", "2010-01-01"),
    "沪深300": ("stock_zh_index_daily", "sh000300", "沪深300", "2010-01-01"),
    "中证A500": ("stock_zh_index_daily", "sh000510", "中证A500", "2024-10-08"),
    "中证500": ("stock_zh_index_daily", "sh000905", "中证500", "2010-01-01"),
    "中证1000": ("stock_zh_index_daily", "sh000852", "中证1000", "2010-01-01"),
    "中证2000": ("stock_zh_index_daily", "sh000852", "中证1000（近似基准）", "2010-01-01"),
    "创业板": ("stock_zh_index_daily", "sz399006", "创业板指", "2010-01-01"),
    "创业板50": ("stock_zh_index_daily", "sz399673", "创业板50", "2010-01-01"),
    "科创50": ("stock_zh_index_daily", "sh000688", "科创50", "2010-01-01"),
    "科创100": ("stock_zh_index_daily", "sh000698", "科创100", "2010-01-01"),
    "红利": ("stock_zh_index_daily", "sh000015", "上证红利", "2010-01-01"),
    "红利低波": ("stock_zh_index_daily", "sh000015", "上证红利（近似基准）", "2010-01-01"),
    "恒生科技": ("stock_hk_index_daily_sina", "HSTECH", "恒生科技", "2020-08-17"),
    "恒生指数": ("stock_hk_index_daily_sina", "HSI", "恒生指数", "2010-01-01"),
    "恒生中国企业": ("stock_hk_index_daily_sina", "HSCEI", "恒生中国企业", "2010-01-01"),
    "纳指100": ("index_us_stock_sina", ".NDX", "纳斯达克100", "2010-01-01"),
    "标普500": ("index_us_stock_sina", ".INX", "标普500", "2010-01-01"),
    "日经225": ("index_global_hist_sina", "日经225指数", "日经225", "2022-12-06"),
    "黄金": ("spot_hist_sge", "Au99.99", "沪金Au99.99", "2010-01-01"),
}
# 无基准指数的组（新浪无对应指数，主图仅份额与净流入）。
NO_INDEX_GROUPS = {"自由现金流"}


def index_entry(group):
    """功能：取组的基准指数配置；输入：组名；输出：(函数名,symbol,展示名,起点)或None。"""
    if group in NO_INDEX_GROUPS:
        return None
    return INDEX_MAP.get(group)
