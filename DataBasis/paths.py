"""市场数据路径统一定义。

功能：集中管理 market_data/ 下各类市场数据文件的默认路径。
设计：chan.db 与股票池路径原散落在 main.py / sqlite_api.py / sqlite_cache.py 三处（且为相对路径，
     依赖运行时所在目录）；现收口为本模块，路径锚定项目根目录，任何位置启动脚本均指向同一份数据。
目录结构（二级分类，避免 .db 与 .txt 混杂）：
    market_data/
    ├── kline_db/      # K 线数据库（结构化行情缓存，*.db 被 .gitignore 忽略）
    │   └── chan.db
    └── stock_pool/    # 股票池（标的名单文本）
        ├── stock_pool.txt
        ├── pool.txt
        └── check_code2name.txt
"""
from pathlib import Path

# 项目根目录（本文件位于 DataBasis/ 下，上一级即根目录）
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 市场数据根目录
MARKET_DATA_DIR = PROJECT_ROOT / "market_data"

# K 线数据库目录与默认库文件路径
KLINE_DB_DIR = MARKET_DATA_DIR / "kline_db"
KLINE_DB_PATH = str(KLINE_DB_DIR / "chan.db")

# 股票池目录与默认股票池文件路径
STOCK_POOL_DIR = MARKET_DATA_DIR / "stock_pool"
DEFAULT_STOCK_POOL_PATH = str(STOCK_POOL_DIR / "stock_pool.txt")


def ensure_market_dirs() -> None:
    """确保市场数据目录存在。
    功能：创建 market_data/kline_db 与 market_data/stock_pool 目录（如不存在）。
    输入：无
    输出：无（磁盘上创建目录，已存在则跳过）
    """
    KLINE_DB_DIR.mkdir(parents=True, exist_ok=True)
    STOCK_POOL_DIR.mkdir(parents=True, exist_ok=True)
