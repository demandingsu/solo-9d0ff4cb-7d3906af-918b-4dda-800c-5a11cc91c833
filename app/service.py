"""业务编排层：录入/撤销线索，试拼冲突时回滚新线索、保留原试拼。

并发与一致性
------------
* 每次录入（单条或整批）都在一个 ``BEGIN IMMEDIATE`` 写事务里完成
  “查重 -> 登记砖号 -> 插入 -> 全量试拼 -> 冲突回退”。写者之间串行，
  所以同一条线索无论从单条入口还是批量入口同时提交，都只会保存一次；
  后到者拿到 ``duplicate``，并且回执里的 ``clue_id`` 与先到者相同。
* 批量录入是**一个**写事务：要么整批已接收的线索一起生效，要么（异常时）
  一起回滚；批量内部仍按顺序逐条试拼，冲突的逐条退回。
  批量尚未提交时，其他请求只能看到它开始前已生效的线索。
* 每次查询都在一个只读快照事务里读取砖号、贴合线索和照片线索，
  三者来自同一时点，不会出现“用上新照片却漏掉同批接缝”的混合结果。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Optional

from . import database as db
from .solver import ConflictError, Solution, solve


@dataclass
class ClueResult:
    status: str            # "accepted" | "duplicate" | "conflict" | "invalid" | "revoked" | "not_found"
    clue_type: str         # "fit" | "photo"
    clue_id: Optional[int] = None
    conflict_tiles: Optional[list[str]] = None
    reason: Optional[str] = None

    def as_dict(self) -> dict[str, Any]:
        out = {"status": self.status, "clue_type": self.clue_type}
        if self.clue_id is not None:
            out["clue_id"] = self.clue_id
        if self.conflict_tiles is not None:
            out["conflict_tiles"] = self.conflict_tiles
        if self.reason is not None:
            out["reason"] = self.reason
        return out


def _rebuild_and_solve(conn: sqlite3.Connection) -> Solution:
    tiles = db.all_tile_ids(conn)
    fit_clues = db.load_fit_clues(conn)
    photo_clues = db.load_photo_clues(conn)
    return solve(tiles, fit_clues, photo_clues)


def _ensure_tiles(conn: sqlite3.Connection, tile_ids: list[str]) -> None:
    db.register_tiles(conn, tile_ids)


# ---------------------------------------------------------------- 写入（需在写事务内调用）

def _add_fit_clue_in_txn(
    conn: sqlite3.Connection,
    tile_a: str,
    edge_a: int,
    tile_b: str,
    edge_b: int,
) -> ClueResult:
    if tile_a == tile_b:
        return ClueResult(
            "invalid", "fit", reason="一条贴合线索的两块砖必须不同", conflict_tiles=[tile_a]
        )
    # 重复线索（无向规范化后相同，首尾对调或两砖对调都算同一条）幂等处理。
    # 写事务已由 BEGIN IMMEDIATE 串行化，这里查到就一定是已提交的既有线索。
    existing = db.find_fit_clue_by_endpoints(conn, tile_a, edge_a, tile_b, edge_b)
    if existing is not None:
        return ClueResult("duplicate", "fit", clue_id=existing["id"])

    _ensure_tiles(conn, [tile_a, tile_b])
    try:
        new_id = db.insert_fit_clue(conn, tile_a, edge_a, tile_b, edge_b)
    except sqlite3.IntegrityError:
        # 双保险：唯一约束兜底时，回读既有线索，仍按重复处理并给出同一个编号。
        existing = db.find_fit_clue_by_endpoints(conn, tile_a, edge_a, tile_b, edge_b)
        if existing is not None:
            return ClueResult("duplicate", "fit", clue_id=existing["id"])
        raise
    try:
        _rebuild_and_solve(conn)
    except ConflictError as exc:
        # 退回新线索，保留原试拼（砖号登记仍保留：砖确实出现过）。
        db.delete_fit_clue(conn, new_id)
        return ClueResult("conflict", "fit", conflict_tiles=exc.conflict_tiles, reason=exc.reason)
    return ClueResult("accepted", "fit", clue_id=new_id)


def _add_photo_clue_in_txn(
    conn: sqlite3.Connection,
    tile: str,
    row: int,
    col: int,
    up_edge: int,
) -> ClueResult:
    existing = db.find_photo_clue(conn, tile, row, col, up_edge)
    if existing is not None:
        return ClueResult("duplicate", "photo", clue_id=existing["id"])

    _ensure_tiles(conn, [tile])
    try:
        new_id = db.insert_photo_clue(conn, tile, row, col, up_edge)
    except sqlite3.IntegrityError:
        existing = db.find_photo_clue(conn, tile, row, col, up_edge)
        if existing is not None:
            return ClueResult("duplicate", "photo", clue_id=existing["id"])
        raise
    try:
        _rebuild_and_solve(conn)
    except ConflictError as exc:
        db.delete_photo_clue(conn, new_id)
        return ClueResult("conflict", "photo", conflict_tiles=exc.conflict_tiles, reason=exc.reason)
    return ClueResult("accepted", "photo", clue_id=new_id)


def _add_clue_in_txn(conn: sqlite3.Connection, payload: dict[str, Any]) -> ClueResult:
    """按 payload 的类型分派；调用方必须已经开启写事务。"""
    clue_type = payload.get("clue_type")
    try:
        if clue_type == "fit":
            return _add_fit_clue_in_txn(
                conn,
                str(payload["tile_a"]),
                int(payload["edge_a"]),
                str(payload["tile_b"]),
                int(payload["edge_b"]),
            )
        if clue_type == "photo":
            return _add_photo_clue_in_txn(
                conn,
                str(payload["tile"]),
                int(payload["row"]),
                int(payload["col"]),
                int(payload["up_edge"]),
            )
    except KeyError as exc:
        return ClueResult(
            "invalid", str(clue_type or "unknown"), reason=f"缺少字段 {exc}"
        )
    except (TypeError, ValueError) as exc:
        return ClueResult(
            "invalid", str(clue_type or "unknown"), reason=f"字段取值非法：{exc}"
        )
    return ClueResult(
        "invalid", str(clue_type or "unknown"), reason="clue_type 必须是 fit 或 photo"
    )


# ---------------------------------------------------------------- 写入（对外入口）

def add_fit_clue(
    conn: sqlite3.Connection,
    tile_a: str,
    edge_a: int,
    tile_b: str,
    edge_b: int,
) -> ClueResult:
    with db.write_transaction(conn):
        return _add_fit_clue_in_txn(conn, tile_a, edge_a, tile_b, edge_b)


def add_photo_clue(
    conn: sqlite3.Connection,
    tile: str,
    row: int,
    col: int,
    up_edge: int,
) -> ClueResult:
    with db.write_transaction(conn):
        return _add_photo_clue_in_txn(conn, tile, row, col, up_edge)


def add_clue(conn: sqlite3.Connection, payload: dict[str, Any]) -> ClueResult:
    """统一入口：按 payload 的类型分派。"""
    with db.write_transaction(conn):
        return _add_clue_in_txn(conn, payload)


def add_clues(conn: sqlite3.Connection, payloads: list[dict[str, Any]]) -> list[ClueResult]:
    """批量录入：整批一个写事务，逐条试拼，冲突的退回，其余照常接收。

    后一条线索能看到同批前面已接收线索的效果，所以“各自成立却互相冲突”
    时只收先成立的一条；冲突条目不写库，继续试下一条。
    """
    results: list[ClueResult] = []
    with db.write_transaction(conn):
        for payload in payloads:
            results.append(_add_clue_in_txn(conn, payload))
    return results


def revoke_clue(conn: sqlite3.Connection, clue_type: str, clue_id: int) -> ClueResult:
    if clue_type not in ("fit", "photo"):
        return ClueResult("invalid", str(clue_type), reason="clue_type 必须是 fit 或 photo")
    with db.write_transaction(conn):
        if clue_type == "fit":
            ok = db.delete_fit_clue(conn, clue_id)
        else:
            ok = db.delete_photo_clue(conn, clue_id)
        if not ok:
            return ClueResult("not_found", clue_type, reason=f"{clue_type} 线索 id={clue_id} 不存在")
        # 撤销后重新求解；库内只剩曾经成立的线索，理论上不会冲突。
        _rebuild_and_solve(conn)
    return ClueResult("revoked", clue_type, clue_id=clue_id)


# ---------------------------------------------------------------- 查询（只读快照）

def current_solution(conn: sqlite3.Connection) -> dict[str, Any]:
    """按同一时点已提交的砖号、贴合线索、照片线索计算完整砖位。"""
    with db.read_transaction(conn):
        solution = _rebuild_and_solve(conn)
        pieces = sorted(solution.pieces.values(), key=lambda p: p["piece_id"])
        return {"tiles": solution.as_list(), "pieces": pieces}


def all_clues(conn: sqlite3.Connection) -> dict:
    with db.read_transaction(conn):
        return db.list_clues(conn)
