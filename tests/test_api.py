"""端到端测试：用 TestClient 覆盖题目要求的关键操作。

通过在导入 app 之前设置 TILE_DB_PATH 环境变量，让每个测试使用独立临时库。
并发用例只依赖 SQLite 自身事务语义，不需要额外进程。
"""

from __future__ import annotations

import sys
import threading

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TILE_DB_PATH", str(tmp_path / "test.db"))
    # 清除可能已导入的 app 模块，使其用新的环境变量重新初始化
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    from app import database, main

    database.init_db()
    with TestClient(main.app) as c:
        yield c


def _fit(tile_a, edge_a, tile_b, edge_b):
    return {
        "clue_type": "fit",
        "tile_a": tile_a,
        "edge_a": edge_a,
        "tile_b": tile_b,
        "edge_b": edge_b,
    }


def _photo(tile, row, col, up_edge):
    return {
        "clue_type": "photo",
        "tile": tile,
        "row": row,
        "col": col,
        "up_edge": up_edge,
    }


def _pos(client, tile):
    r = client.get(f"/api/tiles/{tile}/position")
    assert r.status_code == 200
    return r.json()


# ---------------------------------------------------------------- 基础拼块

def test_fit_clue_builds_relative_piece(client):
    r = client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))
    assert r.status_code == 200 and r.json()["status"] == "accepted"

    a = _pos(client, "A")
    b = _pos(client, "B")
    # 相对定位：拼块左上角归零，根砖 A 在 (0,0)，B 在 A 右边
    assert a["kind"] == "relative" and a["row"] == 0 and a["col"] == 0 and a["up_edge"] == 1
    assert b["kind"] == "relative" and b["row"] == 0 and b["col"] == 1 and b["up_edge"] == 1
    assert a["piece_id"] == b["piece_id"] == "A"


def test_rotation_orientation_is_derived(client):
    # A 的右边(2) 贴 B 的上边(1)：B 的 1 号边必须指向左，即 1 号边转到下方，
    # 因此 B 顺时针转 270°，4 号边朝上
    client.post("/api/clues/fit", json=_fit("A", 2, "B", 1))
    b = _pos(client, "B")
    assert b["up_edge"] == 4
    assert (b["row"], b["col"]) == (0, 1)

    # 再验一个：A 下边(3) 贴 C 上边(1)，C 的 1 号边指向上 -> 朝向不变
    client.post("/api/clues/fit", json=_fit("A", 3, "C", 1))
    c = _pos(client, "C")
    assert c["up_edge"] == 1
    assert (c["row"], c["col"]) == (1, 0)


def test_photo_anchors_whole_piece_absolute(client):
    client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))
    r = client.post("/api/clues/photo", json=_photo("A", 5, 7, 1))
    assert r.json()["status"] == "accepted"

    a, b = _pos(client, "A"), _pos(client, "B")
    assert a["kind"] == "absolute" and (a["row"], a["col"]) == (5, 7)
    assert b["kind"] == "absolute" and (b["row"], b["col"]) == (5, 8)


# ---------------------------------------------------------------- 冲突

def test_conflicting_fit_clue_is_rejected_and_original_kept(client):
    client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))   # B 在 A 右
    r = client.post("/api/clues/fit", json=_fit("A", 2, "C", 4))  # 同一条边再贴 C
    body = r.json()
    assert body["status"] == "conflict"
    assert body["conflict_tiles"] == ["A"]
    # C 已登记但没有格位矛盾，且 B 的原试拼保留
    assert _pos(client, "B")["col"] == 1
    c = _pos(client, "C")
    assert c["kind"] == "relative"  # 孤立砖，独立拼块


def test_same_cell_conflict_reports_both_tiles(client):
    # 两条独立拼块分别被照片锚到同一格
    client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))
    client.post("/api/clues/fit", json=_fit("X", 2, "Y", 4))
    client.post("/api/clues/photo", json=_photo("A", 1, 1, 1))
    r = client.post("/api/clues/photo", json=_photo("X", 1, 1, 1))
    body = r.json()
    assert body["status"] == "conflict"
    assert set(body["conflict_tiles"]) == {"A", "X"}
    # 被拒的照片线索没有保存
    saved = client.get("/api/clues").json()
    assert len(saved["photo_clues"]) == 1
    # X/Y 拼块仍为相对定位
    assert _pos(client, "X")["kind"] == "relative"


def test_contradictory_photos_on_same_piece(client):
    client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))
    client.post("/api/clues/photo", json=_photo("A", 1, 1, 1))
    # B 实际在 (1,2) 且 1 号边朝上，登记成别的位置必须被拒
    r = client.post("/api/clues/photo", json=_photo("B", 3, 3, 1))
    assert r.json()["status"] == "conflict"
    assert set(r.json()["conflict_tiles"]) == {"A", "B"}


def test_two_individually_valid_but_mutually_conflicting_clues_in_one_batch(client):
    client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))
    client.post("/api/clues/fit", json=_fit("X", 2, "Y", 4))
    r = client.post(
        "/api/clues/batch",
        json={
            "clues": [
                _photo("A", 2, 2, 1),
                _photo("X", 2, 2, 1),  # 与上一条同格，各自单独都成立
            ]
        },
    )
    body = r.json()
    assert body["accepted_count"] == 1
    assert body["rejected_count"] == 1
    statuses = [item["status"] for item in body["results"]]
    assert statuses == ["accepted", "conflict"]
    saved = client.get("/api/clues").json()
    assert len(saved["photo_clues"]) == 1


# ---------------------------------------------------------------- 幂等与校验

def test_duplicate_clue_is_idempotent(client):
    first = client.post("/api/clues/fit", json=_fit("A", 2, "B", 4)).json()
    second = client.post("/api/clues/fit", json=_fit("B", 4, "A", 2)).json()
    assert first["status"] == "accepted"
    assert second["status"] == "duplicate"
    assert second["clue_id"] == first["clue_id"]
    saved = client.get("/api/clues").json()
    assert len(saved["fit_clues"]) == 1


def test_self_fit_rejected(client):
    r = client.post("/api/clues/fit", json=_fit("A", 2, "A", 4))
    assert r.json()["status"] == "invalid"


def test_edge_range_validation(client):
    r = client.post("/api/clues/fit", json=_fit("A", 5, "B", 4))
    assert r.status_code == 422


# ---------------------------------------------------------------- 撤销

def test_revoke_photo_returns_piece_to_relative(client):
    client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))
    photo = client.post("/api/clues/photo", json=_photo("A", 5, 7, 1)).json()
    assert _pos(client, "A")["kind"] == "absolute"

    r = client.post("/api/clues/revoke", json={"clue_type": "photo", "clue_id": photo["clue_id"]})
    assert r.json()["status"] == "revoked"
    a, b = _pos(client, "A"), _pos(client, "B")
    assert a["kind"] == "relative" and (a["row"], a["col"]) == (0, 0)
    assert b["kind"] == "relative" and (b["row"], b["col"]) == (0, 1)


def test_revoke_fit_clue_splits_piece(client):
    fit = client.post("/api/clues/fit", json=_fit("A", 2, "B", 4)).json()
    assert _pos(client, "A")["piece_id"] == _pos(client, "B")["piece_id"]
    client.post("/api/clues/revoke", json={"clue_type": "fit", "clue_id": fit["clue_id"]})
    assert _pos(client, "A")["piece_id"] != _pos(client, "B")["piece_id"]


def test_revoke_unknown_clue_404(client):
    r = client.post("/api/clues/revoke", json={"clue_type": "fit", "clue_id": 999})
    assert r.status_code == 404


# ---------------------------------------------------------------- 持久化

def test_data_survives_app_reload(client, tmp_path, monkeypatch):
    client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))
    client.post("/api/clues/photo", json=_photo("A", 9, 9, 3))

    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    from app import database, main

    database.init_db()
    with TestClient(main.app) as client2:
        a = client2.get("/api/tiles/A/position").json()
        assert a["kind"] == "absolute" and (a["row"], a["col"]) == (9, 9)
        assert a["up_edge"] == 3


# ---------------------------------------------------------------- 并发与快照

def _run_concurrently(n, fn):
    """同时起跑 n 个线程，返回 (barrier 保证尽量同时进入请求)。"""
    barrier = threading.Barrier(n)
    results = [None] * n
    errors = [None] * n

    def worker(i):
        try:
            barrier.wait(timeout=10)
            results[i] = fn(i)
        except BaseException as exc:  # noqa: BLE001 - 测试里显式收集线程异常
            errors[i] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(errors), errors
    return results


def test_concurrent_identical_fit_clues_saved_once(client):
    """两位修复师同时录入同一条贴合线索：只存一次，回执编号一致。"""
    results = _run_concurrently(
        8, lambda i: client.post("/api/clues/fit", json=_fit("A", 2, "B", 4)).json()
    )
    statuses = [r["status"] for r in results]
    assert statuses.count("accepted") == 1
    assert statuses.count("duplicate") == 7
    assert len({r["clue_id"] for r in results}) == 1
    assert len(client.get("/api/clues").json()["fit_clues"]) == 1


def test_concurrent_swapped_fit_clues_are_same_clue(client):
    """对调贴合的两端（A右-B左 与 B左-A右）同时提交，也只存一次。"""
    forward = _fit("A", 2, "B", 4)
    backward = _fit("B", 4, "A", 2)

    def submit(i):
        payload = forward if i % 2 == 0 else backward
        return client.post("/api/clues/fit", json=payload).json()

    results = _run_concurrently(8, submit)
    assert [r["status"] for r in results].count("accepted") == 1
    assert len({r["clue_id"] for r in results}) == 1
    assert len(client.get("/api/clues").json()["fit_clues"]) == 1


def test_concurrent_identical_photo_clues_saved_once(client):
    results = _run_concurrently(
        8, lambda i: client.post("/api/clues/photo", json=_photo("A", 3, 3, 1)).json()
    )
    assert [r["status"] for r in results].count("accepted") == 1
    assert len({r["clue_id"] for r in results}) == 1
    assert len(client.get("/api/clues").json()["photo_clues"]) == 1


def test_concurrent_single_and_batch_entry_saved_once(client):
    """同一条线索分别从单条入口和批量入口同时提交，仍只存一次。"""
    single = _fit("A", 2, "B", 4)

    def submit(i):
        if i % 2 == 0:
            return client.post("/api/clues/fit", json=single).json()
        body = client.post("/api/clues/batch", json={"clues": [single]}).json()
        return body["results"][0]

    results = _run_concurrently(8, submit)
    assert [r["status"] for r in results].count("accepted") == 1
    assert len({r["clue_id"] for r in results}) == 1
    assert len(client.get("/api/clues").json()["fit_clues"]) == 1


def test_reader_sees_consistent_snapshot_during_batch(client):
    """批量写「接缝 + 照片」期间查询：不会出现有照片却漏掉同批接缝的半截结果。"""
    client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))

    stop = threading.Event()
    inconsistent: list[dict] = []

    def reader():
        while not stop.is_set():
            positions = client.get("/api/tiles/positions").json()["tiles"]
            by_id = {p["tile_id"]: p for p in positions}
            for tile_id, placement in by_id.items():
                if not tile_id.startswith("C"):
                    continue
                partner = by_id.get("D" + tile_id[1:])
                if partner is None:
                    # 拼块内成员与砖号登记必须一致：C 在、D 也必须在
                    inconsistent.append({tile_id: "partner missing"})
                elif placement["kind"] == "absolute":
                    # 照片生效时，同批接缝也必须已生效：D 必须同拼块且在右侧
                    if partner["piece_id"] != placement["piece_id"]:
                        inconsistent.append({tile_id: "photo without seam"})
                    elif (partner["row"], partner["col"]) != (
                        placement["row"],
                        placement["col"] + 1,
                    ):
                        inconsistent.append({tile_id: "seam geometry missing"})

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        for i in range(10):
            batch = client.post(
                "/api/clues/batch",
                json={
                    # 先写照片、后写接缝：若读写不在同一快照，查询可能只看到照片、
                    # 漏掉与它同批写入的接缝。
                    "clues": [
                        _photo(f"C{i}", i, 1, 1),
                        _fit(f"C{i}", 2, f"D{i}", 4),
                    ]
                },
            ).json()
            assert batch["rejected_count"] == 0, batch
    finally:
        stop.set()
        thread.join(timeout=30)
    assert not inconsistent, inconsistent[:5]

    c0 = _pos(client, "C0")
    assert c0["kind"] == "absolute" and (c0["row"], c0["col"]) == (0, 1)
    d0 = _pos(client, "D0")
    assert d0["piece_id"] == c0["piece_id"] and d0["col"] == 2


def test_batch_is_atomic_under_failure(client, monkeypatch):
    """批量中途异常时整批回滚：不留半批数据，也不留着试拼过的砖号。"""
    from app import service

    original = service._add_clue_in_txn
    calls = {"n": 0}

    def flaky(conn, payload):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("模拟中途失败")
        return original(conn, payload)

    monkeypatch.setattr(service, "_add_clue_in_txn", flaky)
    with pytest.raises(RuntimeError):
        client.post(
            "/api/clues/batch",
            json={"clues": [_photo("A", 1, 1, 1), _photo("B", 2, 2, 1)]},
        )
    saved = client.get("/api/clues").json()
    assert saved["photo_clues"] == []
    assert client.get("/api/tile-ids").json()["tile_ids"] == []


def test_position_query_keeps_one_snapshot_when_writer_commits_mid_read(
    client, monkeypatch
):
    """查询读到一半时有别人提交「接缝 + 照片」：整次查询仍用同一时点数据。

    钩子挂在照片线索读取之前（此时砖号与接缝已读）。若查询不是同一快照，
    就会用上新照片、却漏掉和它一起提交的接缝。
    """
    import os

    from app import database as db
    from app import service

    client.post("/api/tiles", json={"tile_ids": ["A", "B", "C", "D"]})
    client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))

    original_loader = db.load_photo_clues
    fired = {"done": False}

    def loader(conn):
        if not fired["done"]:
            fired["done"] = True
            # 模拟另一位修复师用另一条连接一次性提交一批：
            # 先写「照片」，再写与它同批的「接缝」。
            with db.connect(os.environ["TILE_DB_PATH"]) as writer:
                with db.write_transaction(writer):
                    db.insert_photo_clue(writer, "A", 7, 7, 1)
                    db.insert_fit_clue(writer, "C", 2, "D", 4)
        return original_loader(conn)

    monkeypatch.setattr(service.db, "load_photo_clues", loader)
    tiles = {p["tile_id"]: p for p in client.get("/api/tiles/positions").json()["tiles"]}

    assert fired["done"]
    # 同一快照：要么整批都看不到，要么整批都看到；不能出现「照片已生效、
    # 同批接缝还没生效」——C、D 若分开，A 也必须是 relative。
    a, c_tile, d_tile = tiles["A"], tiles["C"], tiles["D"]
    assert (c_tile["piece_id"] == d_tile["piece_id"]) == (a["kind"] == "absolute")
    # 提交已经落库，下一次查询看到完整的一批。
    after = {p["tile_id"]: p for p in client.get("/api/tiles/positions").json()["tiles"]}
    assert after["A"]["kind"] == "absolute" and (after["A"]["row"], after["A"]["col"]) == (7, 7)
    assert after["D"]["piece_id"] == after["C"]["piece_id"]
    assert (after["D"]["row"], after["D"]["col"]) == (0, 1)


def test_reader_uses_last_committed_state_while_writer_in_progress(client):
    """别人还在试拼（写事务未提交）时，查询仍按已生效线索给出完整砖位。"""
    import os

    from app import database as db

    client.post("/api/clues/fit", json=_fit("A", 2, "B", 4))

    writer = db.connect(os.environ["TILE_DB_PATH"])
    conn = writer.__enter__()
    try:
        conn.execute("BEGIN IMMEDIATE")
        db.register_tiles(conn, ["C", "D"])
        db.insert_photo_clue(conn, "C", 7, 7, 1)
        db.insert_fit_clue(conn, "C", 2, "D", 4)
        assert conn.in_transaction

        # 未提交的整批对查询完全不可见，也不会把查询卡住。
        tiles = {p["tile_id"]: p for p in client.get("/api/tiles/positions").json()["tiles"]}
        assert set(tiles) == {"A", "B"}
        assert tiles["A"]["kind"] == "relative"
        assert (tiles["B"]["row"], tiles["B"]["col"]) == (0, 1)
        assert client.get("/api/clues").json()["photo_clues"] == []

        conn.execute("COMMIT")
    finally:
        writer.__exit__(None, None, None)

    after = {p["tile_id"]: p for p in client.get("/api/tiles/positions").json()["tiles"]}
    assert after["C"]["kind"] == "absolute"
    assert after["D"]["piece_id"] == after["C"]["piece_id"]


def test_duplicate_inside_one_batch_keeps_single_id(client):
    result = client.post(
        "/api/clues/batch",
        json={"clues": [_fit("A", 2, "B", 4), _fit("B", 4, "A", 2)]},
    ).json()
    first, second = result["results"]
    assert first["status"] == "accepted"
    assert second["status"] == "duplicate"
    assert first["clue_id"] == second["clue_id"]
    assert len(client.get("/api/clues").json()["fit_clues"]) == 1


def test_batch_tries_in_order_and_reports_each_conflict(client):
    """批量按顺序试拼：先成立的收下，冲突的逐条退回，后续不冲突的继续收。"""
    result = client.post(
        "/api/clues/batch",
        json={
            "clues": [
                _fit("A", 2, "B", 4),   # A 的 2 号边先给了 B
                _fit("A", 2, "C", 4),   # 冲突：同一条边再贴 C
                _photo("A", 0, 0, 1),   # 与 A/B 拼块不冲突，收下
                _photo("C", 0, 0, 1),   # 与 A 拼块同格冲突，退回
            ]
        },
    ).json()
    assert [r["status"] for r in result["results"]] == [
        "accepted",
        "conflict",
        "accepted",
        "conflict",
    ]
    assert result["accepted_count"] == 2 and result["rejected_count"] == 2
    assert result["results"][1]["conflict_tiles"] == ["A"]
    saved = client.get("/api/clues").json()
    assert len(saved["fit_clues"]) == 1
    assert len(saved["photo_clues"]) == 1
    assert _pos(client, "A")["kind"] == "absolute"
    assert _pos(client, "C")["kind"] == "relative"
