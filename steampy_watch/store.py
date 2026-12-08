"""SQLite 采样与状态存储。"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    appid       INTEGER NOT NULL,
    ts          INTEGER NOT NULL,
    game_id     TEXT,
    name        TEXT,
    price       REAL,
    stock       INTEGER,
    raw         TEXT
);
CREATE INDEX IF NOT EXISTS idx_samples_appid_ts ON samples(appid, ts);

CREATE TABLE IF NOT EXISTS state (
    appid           INTEGER PRIMARY KEY,
    game_id         TEXT,
    last_price      REAL,
    last_stock      INTEGER,
    consecutive     INTEGER NOT NULL DEFAULT 0,
    last_alert_ts   INTEGER NOT NULL DEFAULT 0,
    last_alert_price REAL,
    last_ok_ts      INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT
);

CREATE TABLE IF NOT EXISTS events (
    ts      INTEGER NOT NULL,
    kind    TEXT NOT NULL,
    appid   INTEGER,
    detail  TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
"""


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 监控循环、托盘回调、发信线程都会碰数据库，因此关闭线程检查并用锁串行化
        self._conn = sqlite3.connect(str(path), timeout=15, check_same_thread=False)
        self._lock = threading.Lock()
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- 采样 ----

    def add_sample(
        self,
        appid: int,
        game_id: Optional[str],
        name: str,
        price: Optional[float],
        stock: Optional[int],
        raw: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO samples(appid, ts, game_id, name, price, stock, raw)"
                " VALUES(?,?,?,?,?,?,?)",
                (appid, int(time.time()), game_id, name, price, stock, raw),
            )
            self._conn.commit()

    def lowest_since(self, appid: int, since_ts: int) -> Optional[float]:
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(price) AS p FROM samples"
                " WHERE appid=? AND ts>=? AND price IS NOT NULL"
                "   AND (stock IS NULL OR stock > 0)",
                (appid, since_ts),
            ).fetchone()
        return row["p"] if row else None

    def lowest_ever(self, appid: int) -> Optional[float]:
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(price) AS p FROM samples"
                " WHERE appid=? AND price IS NOT NULL AND (stock IS NULL OR stock > 0)",
                (appid,),
            ).fetchone()
        return row["p"] if row else None

    def record_low(self, appid: int) -> tuple[Optional[float], Optional[int]]:
        """本地统计到的最低 CDKey 价，返回 (价格, 首次出现时间)。

        排除库存为 0 的钓鱼挂单，与触发判定口径保持一致。
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT price, ts FROM samples"
                " WHERE appid=? AND price IS NOT NULL AND (stock IS NULL OR stock > 0)"
                " ORDER BY price ASC, ts ASC LIMIT 1",
                (appid,),
            ).fetchone()
        return (row["price"], row["ts"]) if row else (None, None)

    def daily_stats(self, appid: int, since_ts: int) -> list[dict]:
        """按天聚合：最低价 / 均价 / 最高价 / 采样数。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT date(ts, 'unixepoch', 'localtime') AS day,"
                "       MIN(price) AS low, AVG(price) AS avg, MAX(price) AS high,"
                "       COUNT(*) AS n"
                " FROM samples"
                " WHERE appid=? AND ts>=? AND price IS NOT NULL"
                "   AND (stock IS NULL OR stock > 0)"
                " GROUP BY day ORDER BY day",
                (appid, since_ts),
            ).fetchall()
        return [dict(r) for r in rows]

    def span(self, appid: int) -> tuple[int, Optional[int], Optional[int]]:
        """返回 (样本数, 最早时间, 最新时间)。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n, MIN(ts) AS a, MAX(ts) AS b"
                " FROM samples WHERE appid=? AND price IS NOT NULL",
                (appid,),
            ).fetchone()
        if not row or not row["n"]:
            return 0, None, None
        return int(row["n"]), row["a"], row["b"]

    def all_appids(self) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT appid FROM samples ORDER BY appid"
            ).fetchall()
        return [int(r["appid"]) for r in rows]

    # ---- 状态 ----

    def get_state(self, appid: int) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM state WHERE appid=?", (appid,)
            ).fetchone()
        if row is None:
            return {
                "appid": appid,
                "game_id": None,
                "last_price": None,
                "last_stock": None,
                "consecutive": 0,
                "last_alert_ts": 0,
                "last_alert_price": None,
                "last_ok_ts": 0,
                "last_error": None,
            }
        return dict(row)

    def save_state(self, appid: int, **fields) -> None:
        if not fields:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO state(appid) VALUES(?) ON CONFLICT(appid) DO NOTHING", (appid,)
            )
            cols = ", ".join(f"{k}=?" for k in fields)
            self._conn.execute(
                f"UPDATE state SET {cols} WHERE appid=?", (*fields.values(), appid)
            )
            self._conn.commit()

    # ---- 事件 ----

    def add_event(self, kind: str, appid: Optional[int] = None, detail: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events(ts, kind, appid, detail) VALUES(?,?,?,?)",
                (int(time.time()), kind, appid, detail),
            )
            self._conn.commit()

    def recent_events(self, limit: int = 20) -> Iterable[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT ts, kind, appid, detail FROM events ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()

    def last_event_ts(self, kind: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(ts) AS t FROM events WHERE kind=?", (kind,)
            ).fetchone()
        return int(row["t"] or 0) if row else 0
