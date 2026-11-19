"""周期性行业数据库基类。

功能：为各行业子目录（hog/、chicken/ 等）提供统一的 SQLite 存取层。
设计：两张表——indicator_raw（指标原始值，按 指标+日期 唯一，重复拉取覆盖更新）
      和 fetch_log（每次拉取的运行日志，便于审计数据新鲜度）。
依赖：仅标准库 sqlite3，避免行业脚本间的环境差异。
"""
import sqlite3
from pathlib import Path
from typing import List, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS indicator_raw (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    indicator TEXT NOT NULL,          -- 指标英文键名（如 sow_inventory）
    date TEXT NOT NULL,               -- 数据日期，ISO 格式 YYYY-MM-DD
    value REAL NOT NULL,              -- 指标值
    unit TEXT DEFAULT '',             -- 单位
    source TEXT DEFAULT '',           -- 来源接口名（可追溯）
    fetched_at TEXT NOT NULL          -- 拉取时间戳
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_indicator_date
    ON indicator_raw(indicator, date);

CREATE TABLE IF NOT EXISTS fetch_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT NOT NULL,             -- 运行时间
    indicator TEXT NOT NULL,          -- 指标键名
    status TEXT NOT NULL,             -- ok / fail / empty
    rows INTEGER DEFAULT 0,           -- 本次写入行数
    msg TEXT DEFAULT ''               -- 备注（错误信息等）
);
"""


class CycleDB:
    """行业周期数据库封装。
    功能：建表、批量写入（去重覆盖）、按指标读取序列、记录拉取日志
    输入：db_path - SQLite 文件路径
    """

    def __init__(self, db_path):
        # 确保父目录存在（首次运行时自动创建）
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self):
        """关闭数据库连接。"""
        self.conn.close()

    def upsert_many(self, indicator: str, rows: List[dict], unit: str, source: str,
                    fetched_at: str) -> int:
        """批量写入某指标的 (date, value) 序列。
        功能：按 (indicator, date) 唯一约束覆盖写入，天然幂等，重复拉取不产生重复行
        输入：indicator - 指标键名；rows - [{'date': 'YYYY-MM-DD', 'value': float}]；
              unit - 单位；source - 来源接口名；fetched_at - 本次拉取时间戳
        输出：实际写入（插入或覆盖）的行数
        """
        sql = """INSERT INTO indicator_raw (indicator, date, value, unit, source, fetched_at)
                 VALUES (?, ?, ?, ?, ?, ?)
                 ON CONFLICT(indicator, date)
                 DO UPDATE SET value=excluded.value, unit=excluded.unit,
                               source=excluded.source, fetched_at=excluded.fetched_at"""
        n = 0
        for r in rows:
            if r.get("value") is None:
                continue  # 空值一律不写库（缺数据记日志，不造假）
            self.conn.execute(sql, (indicator, r["date"], float(r["value"]), unit, source, fetched_at))
            n += 1
        self.conn.commit()
        return n

    def log_fetch(self, run_at: str, indicator: str, status: str,
                  rows: int = 0, msg: str = "") -> None:
        """记录一次拉取的运行日志（审计数据新鲜度用）。
        输入：run_at - 运行时间；indicator - 指标键名；status - ok/fail/empty；
              rows - 写入行数；msg - 备注
        输出：无
        """
        self.conn.execute(
            "INSERT INTO fetch_log (run_at, indicator, status, rows, msg) VALUES (?, ?, ?, ?, ?)",
            (run_at, indicator, status, rows, msg))
        self.conn.commit()

    def series(self, indicator: str, start: Optional[str] = None) -> List[dict]:
        """读取某指标按日期升序的完整序列。
        输入：indicator - 指标键名；start - 起始日期（可选，ISO 格式）
        输出：[{'date': ..., 'value': ...}] 升序列表
        """
        if start:
            cur = self.conn.execute(
                "SELECT date, value FROM indicator_raw WHERE indicator=? AND date>=? ORDER BY date",
                (indicator, start))
        else:
            cur = self.conn.execute(
                "SELECT date, value FROM indicator_raw WHERE indicator=? ORDER BY date",
                (indicator,))
        return [{"date": r["date"], "value": r["value"]} for r in cur.fetchall()]

    def latest(self, indicator: str) -> Optional[dict]:
        """读取某指标最新一条数据。
        输出：{'date': ..., 'value': ...} 或 None（无数据）
        """
        cur = self.conn.execute(
            "SELECT date, value FROM indicator_raw WHERE indicator=? ORDER BY date DESC LIMIT 1",
            (indicator,))
        row = cur.fetchone()
        return {"date": row["date"], "value": row["value"]} if row else None

    def last_fetch(self, indicator: str) -> Optional[dict]:
        """读取某指标最近一次拉取日志（数据新鲜度审计用）。"""
        cur = self.conn.execute(
            "SELECT * FROM fetch_log WHERE indicator=? ORDER BY run_at DESC LIMIT 1",
            (indicator,))
        row = cur.fetchone()
        return dict(row) if row else None
