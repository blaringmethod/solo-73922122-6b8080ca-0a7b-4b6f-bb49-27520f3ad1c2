"""背分错行核查 / 改单确认自测。

覆盖：
- 单分挪动枚举与去重（纯函数对拍）；
- 唯一解开单、确认一次改完、重送返回原回执；
- 多解列出分歧背页及各自可能分数，补查后收敛为唯一解；
- 无解提示（含原表完全相符、实查分不可能出现等情形）；
- 取数后段内重录（即使改回原值）旧单退回；段外录分不影响确认；
- 服务重启后改单与回执照常；入参校验（3～30、重复、缺登记、缺分、非整数）。
"""

from __future__ import annotations

import itertools

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.reorder import enumerate_single_move_tables, evaluate_back_reorder


@pytest.fixture()
def client(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    app = create_app(db)
    with TestClient(app) as c:
        c.app_under_test = app
        c.db = db
        yield c


def put_back(client, exam, scan_id, score):
    return client.put(
        f"/exams/{exam}/backs/{scan_id}/score", json={"score": score}
    )


def check(client, exam, segment, verified):
    return client.post(
        f"/exams/{exam}/back-reorder-checks",
        json={"segment_scan_ids": segment, "verified_scores": verified},
    )


def confirm(client, order_id):
    return client.post(f"/correction-orders/{order_id}/confirm")


def back_scores(client, exam):
    data = client.get(f"/exams/{exam}").json()
    return {b["scan_id"]: b["score"] for b in data["backs"]}


def setup_segment(client, exam="e1", scores=(10, 20, 30, 40),
                  prefix="S"):
    scan_ids = [f"{prefix}{i + 1:02d}" for i in range(len(scores))]
    for scan_id, score in zip(scan_ids, scores):
        assert put_back(client, exam, scan_id, score).status_code == 200
    return scan_ids


# ---------- 纯函数：枚举与评估 ----------

def test_enumerate_single_move_covers_every_extract_insert():
    scores = [10, 20, 30, 40]
    tables = enumerate_single_move_tables(scores)
    # 4 个来源位置 × 3 个插入位置 = 12 个 (i,j)；不同 (i,j) 可能得到同一张表，
    # 去重后共 9 张不同分数表
    assert len(tables) == 9
    expected = set()
    n = len(scores)
    for i in range(n):
        rest = scores[:i] + scores[i + 1:]
        for j in range(n):
            if j == i:
                continue
            expected.add(tuple(rest[:j] + [scores[i]] + rest[j:]))
    assert len(expected) == 9
    assert {tuple(t) for t in tables} == expected
    assert scores not in tables  # 原表不算
    # 每张表都是原分值的一个排列（同一批分数，只是位置挪动）
    for table in tables:
        assert sorted(table) == sorted(scores)
    # 每张表相对原表至少有一处不同，且改动可由一次单分挪动产生
    for table in tables:
        assert table != scores
        # 除被挪动的区间外，其余位置的值与相对顺序保持不变：
        # 必然存在一个值，删掉它后在另一位置插回即得该表
        assert any(
            (rest := scores[:i] + scores[i + 1:])
            and tuple(rest[:j] + [scores[i]] + rest[j:]) == tuple(table)
            for i in range(n) for j in range(n) if j != i
        )


def test_enumerate_deduplicates_equal_scores():
    # 有相同分值时不同 (i,j) 可能产生同一张表，须去重
    scores = [5, 5, 8]
    tables = enumerate_single_move_tables(scores)
    keys = [tuple(t) for t in tables]
    assert len(keys) == len(set(keys))
    assert len(tables) == 2  # [5,8,5] 与 [8,5,5]
    assert [5, 5, 8] not in tables


def test_evaluate_unique_multiple_no_solution():
    scan_ids = ["S01", "S02", "S03", "S04"]
    stored = [10, 20, 30, 40]

    # 只核实 S02=10 → 三张相符分数表
    res = evaluate_back_reorder(scan_ids, stored, [("S02", 10)])
    assert res["status"] == "multiple"
    dispute_ids = {d["scan_id"] for d in res["disputes"]}
    # S02 已被实查分固定为 10，不列入分歧；其余背页均有分歧
    assert dispute_ids == {"S01", "S03", "S04"}
    dispute = {d["scan_id"]: d["possible_scores"] for d in res["disputes"]}
    assert dispute["S01"] == [20, 30, 40]
    assert dispute["S03"] == [20, 30]
    assert dispute["S04"] == [30, 40]
    # 多解时每个候选表都必须满足全部实查分
    for table in res["candidate_tables"]:
        by_id = {row["scan_id"]: row["candidate_score"] for row in table["rows"]}
        assert by_id["S02"] == 10

    # 补一条 S01=20 收敛为唯一解：抽 S01 的 10 插到 S02 位置
    res = evaluate_back_reorder(scan_ids, stored, [("S02", 10), ("S01", 20)])
    assert res["status"] == "unique"
    assert res["candidate_tables"][0]["scores"] == [20, 10, 30, 40]
    assert {(c["scan_id"], c["from_score"], c["to_score"]) for c in res["changes"]} == {
        ("S01", 10, 20), ("S02", 20, 10),
    }

    # 实查分不可能由单分挪动产生 → 无解
    res = evaluate_back_reorder(scan_ids, stored, [("S01", 99)])
    assert res["status"] == "no_solution"

    # 实查分与原表完全相符 → 原表不算错行解，无解
    res = evaluate_back_reorder(
        scan_ids, stored, [(s, v) for s, v in zip(scan_ids, stored)]
    )
    assert res["status"] == "no_solution"


def test_brute_force_agreement():
    # 对拍：评估结果与"枚举全部单分挪动 + 排列过滤"的朴素实现一致
    def brute(scan_ids, stored, verified):
        n = len(stored)
        kept: set[tuple[int, ...]] = set()
        original = tuple(stored)
        for i in range(n):
            rest = stored[:i] + stored[i + 1:]
            for j in range(n):
                if j == i:
                    continue
                cand = tuple(rest[:j] + [stored[i]] + rest[j:])
                if cand == original:
                    continue  # 原表不算错行解
                if all(cand[scan_ids.index(s)] == v for s, v in verified):
                    kept.add(cand)
        return kept

    rng = pytest.importorskip("random")
    random = rng.Random(20261201)
    for case in range(200):
        n = random.randint(3, 8)
        stored = [random.randint(0, 9) for _ in range(n)]
        scan_ids = [f"S{k}" for k in range(n)]
        k = random.randint(1, n)
        verified = random.sample(list(zip(scan_ids, stored)), k)
        got = evaluate_back_reorder(scan_ids, stored, verified)
        expected = brute(scan_ids, stored, verified)
        if not expected:
            assert got["status"] == "no_solution"
        elif len(expected) == 1:
            assert got["status"] == "unique"
            assert tuple(got["candidate_tables"][0]["scores"]) == next(iter(expected))
        else:
            assert got["status"] == "multiple"
            assert {tuple(t["scores"]) for t in got["candidate_tables"]} == expected


# ---------- 接口：唯一解开单 + 确认 ----------

def test_unique_check_creates_order_and_confirm_applies_atomically(client):
    scan_ids = setup_segment(client)
    resp = check(client, "e1", scan_ids, [
        {"scan_id": "S02", "score": 10},
        {"scan_id": "S01", "score": 20},
    ])
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "unique"
    assert payload["order_id"].startswith("BO-")
    assert {c["scan_id"] for c in payload["changes"]} == {"S01", "S02"}
    # 开单本身不改分
    assert back_scores(client, "e1") == {"S01": 10, "S02": 20, "S03": 30, "S04": 40}

    order_id = payload["order_id"]
    # 改单处于 pending
    order = client.get(f"/correction-orders/{order_id}").json()
    assert order["status"] == "pending"

    # 确认：一次改完
    confirmed = confirm(client, order_id).json()
    assert confirmed["status"] == "confirmed"
    assert confirmed["receipt"]["applied_changes"] == payload["changes"]
    assert back_scores(client, "e1") == {"S01": 20, "S02": 10, "S03": 30, "S04": 40}

    # 重送已确认的单：只返回原回执，不重复改分
    again = confirm(client, order_id)
    assert again.status_code == 200
    assert again.json()["receipt"]["order_id"] == order_id
    assert back_scores(client, "e1") == {"S01": 20, "S02": 10, "S03": 30, "S04": 40}


def test_multiple_check_lists_disputes_and_converges_after_recheck(client):
    scan_ids = setup_segment(client, exam="e2")
    resp = check(client, "e2", scan_ids, [{"scan_id": "S02", "score": 10}])
    payload = resp.json()
    assert resp.status_code == 200
    assert payload["status"] == "multiple"
    assert payload.get("order_id") is None
    dispute = {d["scan_id"]: d["possible_scores"] for d in payload["disputes"]}
    # S02 已被实查分固定为 10，不在分歧清单中
    assert "S02" not in dispute
    assert dispute["S01"] == [20, 30, 40]
    assert dispute["S03"] == [20, 30]
    assert dispute["S04"] == [30, 40]
    # 每张候选表都含原表顺序之外的改动且满足实查分
    assert len(payload["candidate_tables"]) >= 2
    for table in payload["candidate_tables"]:
        assert any(row["changed"] for row in table["rows"])
        rows = {r["scan_id"]: r["candidate_score"] for r in table["rows"]}
        assert rows["S02"] == 10

    # 补查 S01=20 后再核查 → 唯一解开单
    resp2 = check(client, "e2", scan_ids, [
        {"scan_id": "S02", "score": 10},
        {"scan_id": "S01", "score": 20},
    ])
    assert resp2.json()["status"] == "unique"
    order_id = resp2.json()["order_id"]
    assert confirm(client, order_id).status_code == 200
    assert back_scores(client, "e2")["S01"] == 20


def test_no_solution_returns_message_without_order(client):
    scan_ids = setup_segment(client, exam="e3")
    resp = check(client, "e3", scan_ids, [{"scan_id": "S01", "score": 99}])
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "no_solution"
    assert payload.get("order_id") is None
    assert "找不到" in payload["message"]

    # 实查分与原表完全一致：原表不算 → 同样无解
    resp2 = check(client, "e3", scan_ids, [
        {"scan_id": s, "score": v}
        for s, v in zip(scan_ids, [10, 20, 30, 40])
    ])
    assert resp2.json()["status"] == "no_solution"
    assert back_scores(client, "e3") == {"S01": 10, "S02": 20, "S03": 30, "S04": 40}


# ---------- 旧单退回 / 段外不影响 ----------

def test_order_voided_when_segment_back_reposted_even_same_value(client):
    scan_ids = setup_segment(client, exam="e4")
    order_id = check(client, "e4", scan_ids, [
        {"scan_id": "S02", "score": 10},
        {"scan_id": "S01", "score": 20},
    ]).json()["order_id"]

    # 取数后段内 S03 再次入账，且改回原值（版本号仍 +1）
    assert put_back(client, "e4", "S03", 30).status_code == 200

    # 重录即刻退回，不必等到确认
    pre = client.get(f"/correction-orders/{order_id}").json()
    assert pre["status"] == "voided"
    assert "S03" in pre["void_reason"]

    resp = confirm(client, order_id)
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["changed_scan_ids"] == [] or "S03" in detail["message"]

    order = client.get(f"/correction-orders/{order_id}").json()
    assert order["status"] == "voided"
    assert "S03" in order["void_reason"]
    # 退回单不能再确认
    assert confirm(client, order_id).status_code == 409
    # 分数未被改动
    assert back_scores(client, "e4")["S03"] == 30

    # 重新核查开新单 → 可正常确认
    new_order = check(client, "e4", scan_ids, [
        {"scan_id": "S02", "score": 10},
        {"scan_id": "S01", "score": 20},
    ]).json()["order_id"]
    assert confirm(client, new_order).status_code == 200
    assert back_scores(client, "e4")["S01"] == 20


def test_outside_segment_repost_does_not_affect_confirmation(client):
    scan_ids = setup_segment(client, exam="e5")
    put_back(client, "e5", "S99", 77)  # 段外背页
    order_id = check(client, "e5", scan_ids, [
        {"scan_id": "S02", "score": 10},
        {"scan_id": "S01", "score": 20},
    ]).json()["order_id"]

    # 段外录分（含更正）不影响确认，也不退单
    put_back(client, "e5", "S99", 78)
    assert client.get(f"/correction-orders/{order_id}").json()["status"] == "pending"
    assert confirm(client, order_id).status_code == 200
    assert back_scores(client, "e5")["S99"] == 78


def test_check_while_investigation_still_allows_scoring(client):
    # 查错行期间段内背页仍可录分：先录一条再核查，取的是最新已入库背分
    scan_ids = setup_segment(client, exam="e6")
    put_back(client, "e6", "S03", 35)  # 录入更正
    resp = check(client, "e6", scan_ids, [{"scan_id": "S01", "score": 10}])
    assert resp.json()["stored_scores"] == [10, 20, 35, 40]


# ---------- 重启持久化 ----------

def test_orders_survive_service_restart(tmp_path):
    db_path = str(tmp_path / "restart.db")
    app = create_app(Database(db_path))
    with TestClient(app) as c1:
        scan_ids = setup_segment(c1, "e7")
        order_id = check(c1, "e7", scan_ids, [
            {"scan_id": "S02", "score": 10},
            {"scan_id": "S01", "score": 20},
        ]).json()["order_id"]
    # 模拟服务重启：新建应用与连接，SQLite 文件不变
    app2 = create_app(Database(db_path))
    with TestClient(app2) as c2:
        order = c2.get(f"/correction-orders/{order_id}").json()
        assert order["status"] == "pending"
        confirmed = confirm(c2, order_id).json()
        assert confirmed["status"] == "confirmed"
        assert back_scores(c2, "e7") == {
            "S01": 20, "S02": 10, "S03": 30, "S04": 40}
    # 再重启：重送已确认单只返回原回执
    app3 = create_app(Database(db_path))
    with TestClient(app3) as c3:
        again = confirm(c3, order_id)
        assert again.status_code == 200
        assert again.json()["receipt"]["order_id"] == order_id


# ---------- 入参校验 ----------

def test_validation_errors(client):
    scan_ids = setup_segment(client, exam="e8")

    # 段长 < 3
    resp = check(client, "e8", ["S01", "S02"], [{"scan_id": "S01", "score": 10}])
    assert resp.status_code == 422

    # 段长 > 30
    long_segment = [f"L{i:02d}" for i in range(31)]
    resp = check(client, "e8", long_segment,
                 [{"scan_id": "L00", "score": 1}])
    assert resp.status_code == 422

    # 段内扫描号重复
    resp = check(client, "e8", ["S01", "S01", "S02"],
                 [{"scan_id": "S01", "score": 10}])
    assert resp.status_code == 422

    # 实查分扫描号不在段内
    resp = check(client, "e8", scan_ids, [{"scan_id": "S09", "score": 10}])
    assert resp.status_code == 422
    assert "S09" in resp.json()["detail"]

    # 实查分重复
    resp = check(client, "e8", scan_ids, [
        {"scan_id": "S01", "score": 10},
        {"scan_id": "S01", "score": 11},
    ])
    assert resp.status_code == 422

    # 空实查分
    resp = check(client, "e8", scan_ids, [])
    assert resp.status_code == 422

    # 分数必须是整数（5.0 这种 JSON 小数也不收）
    resp = check(client, "e8", scan_ids, [{"scan_id": "S01", "score": 5.5}])
    assert resp.status_code == 422
    resp = check(client, "e8", scan_ids, [{"scan_id": "S01", "score": 5.0}])
    assert resp.status_code == 422

    # 段内有未登记扫描号
    resp = check(client, "e8", ["S01", "S02", "NOPE"],
                 [{"scan_id": "S01", "score": 10}])
    assert resp.status_code == 422
    assert "NOPE" in resp.json()["detail"]

    # 考试不存在
    resp = check(client, "ghost", scan_ids, [{"scan_id": "S01", "score": 10}])
    assert resp.status_code == 404

    # 改单号不存在
    assert confirm(client, "BO-NOPE").status_code == 404
    assert client.get("/correction-orders/BO-NOPE").status_code == 404


def test_unscored_back_in_segment_rejected(client):
    put_back(client, "e9", "T01", 1)
    put_back(client, "e9", "T02", 2)
    put_back(client, "e9", "T03", None)  # 只登记未录分
    resp = check(client, "e9", ["T01", "T02", "T03"],
                 [{"scan_id": "T01", "score": 1}])
    assert resp.status_code == 422
    assert "T03" in resp.json()["detail"]


def test_thirty_scan_ids_accepted(client):
    # 30 个为允许的上限
    scan_ids = [f"P{i:02d}" for i in range(30)]
    for i, scan_id in enumerate(scan_ids):
        put_back(client, "e10", scan_id, i + 1)
    resp = check(client, "e10", scan_ids, [{"scan_id": scan_ids[0], "score": 1}])
    assert resp.status_code == 200
    assert resp.json()["status"] in {"multiple", "unique", "no_solution"}


def test_delete_exam_cascades_orders(client):
    scan_ids = setup_segment(client, exam="e11")
    order_id = check(client, "e11", scan_ids, [
        {"scan_id": "S02", "score": 10},
        {"scan_id": "S01", "score": 20},
    ]).json()["order_id"]
    assert client.delete("/exams/e11").status_code == 200
    assert client.get(f"/correction-orders/{order_id}").status_code == 404


def test_order_voided_when_segment_back_reposted_with_new_value(client):
    scan_ids = setup_segment(client, exam="e4b")
    order_id = check(client, "e4b", scan_ids, [
        {"scan_id": "S02", "score": 10},
        {"scan_id": "S01", "score": 20},
    ]).json()["order_id"]

    # 段内背分改成另一个值 → 同样即刻退回
    put_back(client, "e4b", "S02", 99)
    order = client.get(f"/correction-orders/{order_id}").json()
    assert order["status"] == "voided"
    assert "S02" in order["void_reason"]
    assert confirm(client, order_id).status_code == 409


def test_duplicate_order_ids_are_distinct_and_both_usable(client):
    # 同一核查可重复开单：每张 pending 单独立管理
    scan_ids = setup_segment(client, exam="e12")
    body = {
        "segment_scan_ids": scan_ids,
        "verified_scores": [
            {"scan_id": "S02", "score": 10},
            {"scan_id": "S01", "score": 20},
        ],
    }
    o1 = client.post("/exams/e12/back-reorder-checks", json=body).json()["order_id"]
    o2 = client.post("/exams/e12/back-reorder-checks", json=body).json()["order_id"]
    assert o1 != o2
    assert confirm(client, o1).status_code == 200
    # 第一张确认改了分；第二张基线版本已过期 → 退回
    resp = confirm(client, o2)
    assert resp.status_code == 409
    assert client.get(f"/correction-orders/{o2}").json()["status"] == "voided"


def test_concurrent_confirmation_only_one_order_wins(client):
    import threading

    scan_ids = setup_segment(client, exam="e13")
    body = {
        "segment_scan_ids": scan_ids,
        "verified_scores": [
            {"scan_id": "S02", "score": 10},
            {"scan_id": "S01", "score": 20},
        ],
    }
    o1 = client.post("/exams/e13/back-reorder-checks", json=body).json()["order_id"]
    o2 = client.post("/exams/e13/back-reorder-checks", json=body).json()["order_id"]
    statuses: dict[str, int] = {}

    def worker(oid: str):
        statuses[oid] = confirm(client, oid).status_code

    t1 = threading.Thread(target=worker, args=(o1,))
    t2 = threading.Thread(target=worker, args=(o2,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert sorted(statuses.values()) == [200, 409]
    # 分数只被改一次，结果确定
    assert back_scores(client, "e13") == {
        "S01": 20, "S02": 10, "S03": 30, "S04": 40}
    final = {
        client.get(f"/correction-orders/{oid}").json()["status"]
        for oid in (o1, o2)
    }
    assert final == {"confirmed", "voided"}


def test_bool_and_float_verified_scores_rejected(client):
    scan_ids = setup_segment(client, exam="e14")
    # 布尔值不能混作整数分
    resp = check(client, "e14", scan_ids, [{"scan_id": "S01", "score": True}])
    assert resp.status_code == 422
    # 5.0 这种 JSON 小数同样不收（必须是整数类型）
    resp = check(client, "e14", scan_ids, [{"scan_id": "S01", "score": 5.0}])
    assert resp.status_code == 422
