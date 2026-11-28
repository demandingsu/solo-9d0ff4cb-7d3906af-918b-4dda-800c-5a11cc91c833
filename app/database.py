"""SQLite 持久化层：砖号、贴合线索、照片线索。

并发约定
--------
* 数据库使用 WAL 模式：读事务不阻塞写事务，写事务也不阻塞读事务。
* 写操作显式包在 ``write_transaction``（``BEGIN IMMEDIATE``）里，写者之间串行；
  “查重 -> 插入 -> 试拼 -> 必要时回退”因此是一个原子步骤，不会两个人同时插入同一条线索。
* 读操作显式包在 ``read_transaction``（``BEGIN``）里，砖号、贴合线索、照片线索
  来自同一时点的快照，不会出现“读到新照片、却漏掉与它同批写入的接缝”。
* 连接处于 autocommit 模式（``isolation_level=None``），事务边界由上面两个上下文管理器
  明确控制；连接关闭前若有未提交事务，一律回滚，绝不留下半批数据。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator, Optional

from .solver import FitClue, PhotoClue, fit_endpoint_key

DEFAULT_DB_PATH = os.environ.get(
    "TILE_DB_PATH", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "tiles.db")
)

# 写事务串行等待上限：足够覆盖一次批量试拼，又不至于让请求长时间挂起。
BUSY_TIMEOUT_MS = 10_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tiles (
    tile_id   TEXT PRIMARY KEY,
    note      TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS fit_clues (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    tile_a    TEXT NOT NULL,
    edge_a    INTEGER NOT NULL CHECK (edge_a BETWEEN 1 AND 4),
    tile_b    TEXT NOT NULL,
    edge_b    INTEGER NOT NULL CHECK (edge_b BETWEEN 1 AND 4),
    endpoint_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS photo_clues (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    tile      TEXT NOT NULL,
    row       INTEGER NOT NULL,
    col       INTEGER NOT NULL,
    up_edge   INTEGER NOT NULL CHECK (up_edge BETWEEN 1 AND 4),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(tile, row, col, up_edge)
);
"""


def get_db_path() -> str:
    return DEFAULT_DB_PATH


@contextmanager
def connect(db_path: Optional[str] = None) -> Iterator[sqlite3.Connection]:
    """打开一个 autocommit 连接；事务由 read_transaction / write_transaction 显式管理。"""
    path = db_path or DEFAULT_DB_PATH
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    # check_same_thread=False：FastAPI 的同步依赖与同步端点可能落在不同线程池线程，
    # 但每个请求独占一个连接，不存在同一连接被两个请求同时使用的情况。
    conn = sqlite3.connect(
        path,
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    try:
        yield conn
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


@contextmanager
def read_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """只读快照事务：块内所有 SELECT 看到同一时点已提交的数据。"""
    conn.execute("BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """写事务：BEGIN IMMEDIATE 让写者串行，避免“先查后插”的竞态。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def init_db(db_path: Optional[str] = None) -> None:
    with connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(_SCHEMA)


# ---------------------------------------------------------------- 砖号

def register_tiles(conn: sqlite3.Connection, tile_ids: list[str], note: Optional[str] = None) -> list[str]:
    """登记砖号，已存在的跳过，返回本次新登记的砖号（保持入参顺序去重）。

    使用 INSERT OR IGNORE：并发登记同一砖号时不会因主键冲突报错。
    """
    created: list[str] = []
    for tile_id in dict.fromkeys(tile_ids):  # 去重保序
        cur = conn.execute(
            "INSERT OR IGNORE INTO tiles (tile_id, note) VALUES (?, ?)", (tile_id, note)
        )
        if cur.rowcount > 0:
            created.append(tile_id)
    return created


def all_tile_ids(conn: sqlite3.Connection) -> set[str]:
    return {row["tile_id"] for row in conn.execute("SELECT tile_id FROM tiles")}


# ------------------------------------------------------------- 贴合线索

def find_fit_clue_by_endpoints(
    conn: sqlite3.Connection, tile_a: str, edge_a: int, tile_b: str, edge_b: int
) -> Optional[sqlite3.Row]:
    key = repr(fit_endpoint_key(tile_a, edge_a, tile_b, edge_b))
    return conn.execute(
        "SELECT * FROM fit_clues WHERE endpoint_key = ?", (key,)
    ).fetchone()


def insert_fit_clue(
    conn: sqlite3.Connection, tile_a: str, edge_a: int, tile_b: str, edge_b: int
) -> int:
    key = repr(fit_endpoint_key(tile_a, edge_a, tile_b, edge_b))
    cur = conn.execute(
        "INSERT INTO fit_clues (tile_a, edge_a, tile_b, edge_b, endpoint_key)"
        " VALUES (?, ?, ?, ?, ?)",
        (tile_a, edge_a, tile_b, edge_b, key),
    )
    return int(cur.lastrowid)


def delete_fit_clue(conn: sqlite3.Connection, clue_id: int) -> bool:
    cur = conn.execute("DELETE FROM fit_clues WHERE id = ?", (clue_id,))
    return cur.rowcount > 0


def load_fit_clues(conn: sqlite3.Connection) -> list[FitClue]:
    rows = conn.execute("SELECT * FROM fit_clues ORDER BY id").fetchall()
    return [
        FitClue(
            id=row["id"],
            tile_a=row["tile_a"],
            edge_a=row["edge_a"],
            tile_b=row["tile_b"],
            edge_b=row["edge_b"],
        )
        for row in rows
    ]


# ------------------------------------------------------------- 照片线索

def find_photo_clue(
    conn: sqlite3.Connection, tile: str, row: int, col: int, up_edge: int
) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM photo_clues WHERE tile = ? AND row = ? AND col = ? AND up_edge = ?",
        (tile, row, col, up_edge),
    ).fetchone()


def insert_photo_clue(
    conn: sqlite3.Connection, tile: str, row: int, col: int, up_edge: int
) -> int:
    cur = conn.execute(
        "INSERT INTO photo_clues (tile, row, col, up_edge) VALUES (?, ?, ?, ?)",
        (tile, row, col, up_edge),
    )
    return int(cur.lastrowid)


def delete_photo_clue(conn: sqlite3.Connection, clue_id: int) -> bool:
    cur = conn.execute("DELETE FROM photo_clues WHERE id = ?", (clue_id,))
    return cur.rowcount > 0


def load_photo_clues(conn: sqlite3.Connection) -> list[PhotoClue]:
    rows = conn.execute("SELECT * FROM photo_clues ORDER BY id").fetchall()
    return [
        PhotoClue(
            id=row["id"],
            tile=row["tile"],
            row=row["row"],
            col=row["col"],
            up_edge=row["up_edge"],
        )
        for row in rows
    ]


def list_clues(conn: sqlite3.Connection) -> dict:
    """列出已保存线索；调用方应放在 read_transaction 内以保证两张表同一快照。"""
    fit_rows = conn.execute("SELECT * FROM fit_clues ORDER BY id").fetchall()
    photo_rows = conn.execute("SELECT * FROM photo_clues ORDER BY id").fetchall()
    return {
        "fit_clues": [dict(row) for row in fit_rows],
        "photo_clues": [dict(row) for row in photo_rows],
    }
