"""SQLite 持久层。

要点：
- WAL 模式 + busy_timeout：查询（读事务）进行中，更正与录分（写事务）照常入库；
- 筛查查询在同一个读事务里取走全部候选与分数，得到查询开始时刻的一致性快照，
  该读事务一直持有到推算结束，期间并发写入不影响快照内容；
- 写操作一律 BEGIN IMMEDIATE，容量检查与插入对并发写互斥。
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager

MAX_FRONTS = 120      # 每场考试至多 120 个正面考号
MAX_BACKS = 120       # 等量（至多 120 个）背面扫描编号
MAX_CANDIDATES = 8    # 每张背面至多 8 个候选考号
MIN_REORDER_SEGMENT = 3    # 背分错行核查段至少 3 个扫描号
MAX_REORDER_SEGMENT = 30   # 至多 30 个

SCHEMA = """
CREATE TABLE IF NOT EXISTS exams (
    exam_id    TEXT PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS fronts (
    exam_id     TEXT NOT NULL REFERENCES exams(exam_id) ON DELETE CASCADE,
    exam_number TEXT NOT NULL,
    score       REAL,
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (exam_id, exam_number)
);
CREATE TABLE IF NOT EXISTS backs (
    exam_id       TEXT NOT NULL REFERENCES exams(exam_id) ON DELETE CASCADE,
    scan_id       TEXT NOT NULL,
    score         REAL,
    score_version INTEGER NOT NULL DEFAULT 1,
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (exam_id, scan_id)
);
CREATE TABLE IF NOT EXISTS candidates (
    exam_id     TEXT NOT NULL,
    scan_id     TEXT NOT NULL,
    exam_number TEXT NOT NULL,
    PRIMARY KEY (exam_id, scan_id, exam_number),
    FOREIGN KEY (exam_id, scan_id)     REFERENCES backs(exam_id, scan_id)     ON DELETE CASCADE,
    FOREIGN KEY (exam_id, exam_number) REFERENCES fronts(exam_id, exam_number) ON DELETE CASCADE
);
-- 背分错行核查改单：唯一解时落库 pending，确认后 confirmed；
-- 核查取数后段内任一背分再次入账（哪怕改回原值，score_version 也会 +1），
-- 确认时版本对不上即把该单置为 voided（旧单退回）。
CREATE TABLE IF NOT EXISTS correction_orders (
    order_id        TEXT PRIMARY KEY,
    exam_id         TEXT NOT NULL REFERENCES exams(exam_id) ON DELETE CASCADE,
    status          TEXT NOT NULL CHECK (status IN ('pending', 'confirmed', 'voided')),
    segment_scan_ids TEXT NOT NULL,
    changes         TEXT NOT NULL,
    baseline_json   TEXT NOT NULL,
    receipt_json    TEXT,
    void_reason     TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    confirmed_at    TEXT
);
"""

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


class CapacityError(Exception):
    """超过 120 个考号 / 120 个扫描编号上限。"""


class UnknownCandidateError(Exception):
    """候选考号不在已登记的正面考号之中。"""

    def __init__(self, unknown: list[str]):
        super().__init__(", ".join(unknown))
        self.unknown = unknown


class OrderStaleError(Exception):
    """确认改单时段内背分已在取数后再次入账，旧单退回。"""

    def __init__(self, reason: str, changed_scan_ids: list[str]):
        super().__init__(reason)
        self.reason = reason
        self.changed_scan_ids = changed_scan_ids


class Database:
    def __init__(self, path: str):
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            # 兼容旧库：backs 表补 score_version 列（旧行初始版本号为 1）
            columns = {
                r["name"] for r in conn.execute("PRAGMA table_info(backs)")
            }
            if "score_version" not in columns:
                conn.execute(
                    "ALTER TABLE backs ADD COLUMN score_version INTEGER NOT NULL DEFAULT 1"
                )
            conn.commit()
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    # ---------- 写操作 ----------

    def upsert_front(self, exam_id: str, exam_number: str, score: float | None) -> None:
        """登记/更新正面考号及其分数（score=None 表示只登记、暂不录分）。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO exams(exam_id) VALUES (?)", (exam_id,))
            row = conn.execute(
                "SELECT 1 FROM fronts WHERE exam_id=? AND exam_number=?",
                (exam_id, exam_number),
            ).fetchone()
            if row is None:
                cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM fronts WHERE exam_id=?", (exam_id,)
                ).fetchone()["c"]
                if cnt >= MAX_FRONTS:
                    raise CapacityError(f"每场考试至多 {MAX_FRONTS} 个正面考号")
                conn.execute(
                    "INSERT INTO fronts(exam_id, exam_number, score) VALUES (?,?,?)",
                    (exam_id, exam_number, score),
                )
            else:
                conn.execute(
                    f"UPDATE fronts SET score=?, updated_at={_NOW} "
                    "WHERE exam_id=? AND exam_number=?",
                    (score, exam_id, exam_number),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def upsert_back_score(self, exam_id: str, scan_id: str, score: float | None) -> None:
        """按扫描编号给背面录分（背面尚未登记时先登记）。

        每次提交都把 score_version 加 1——即使分数改回原值也算"再次入账"；
        若该扫描号正处于某张 pending 改单的核查段内，同一事务内立即把这些
        旧单置为 voided（退回），确认接口的版本号校验再兜底一次。
        段外录分不触碰任何改单。
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO exams(exam_id) VALUES (?)", (exam_id,))
            existed = conn.execute(
                "SELECT 1 FROM backs WHERE exam_id=? AND scan_id=?",
                (exam_id, scan_id),
            ).fetchone() is not None
            self._ensure_back(conn, exam_id, scan_id)
            conn.execute(
                f"UPDATE backs SET score=?, "
                "score_version=score_version+1, "
                f"updated_at={_NOW} "
                "WHERE exam_id=? AND scan_id=?",
                (score, exam_id, scan_id),
            )
            if existed:
                conn.execute(
                    "UPDATE correction_orders "
                    "SET status='voided', void_reason=?, "
                    f"confirmed_at={_NOW} "
                    "WHERE exam_id=? AND status='pending' AND EXISTS ("
                    "SELECT 1 FROM json_each(segment_scan_ids) WHERE value=?)",
                    (
                        f"核查取数后段内背页 {scan_id} 再次入账，旧改单退回；"
                        "请重新核查后再开改单。",
                        exam_id,
                        scan_id,
                    ),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def replace_candidates(self, exam_id: str, scan_id: str, candidates: list[str]) -> None:
        """整体替换一张背面的候选考号（填错可改，重复提交以最后一次为准）。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO exams(exam_id) VALUES (?)", (exam_id,))
            self._ensure_back(conn, exam_id, scan_id)
            unknown = [
                c for c in candidates
                if conn.execute(
                    "SELECT 1 FROM fronts WHERE exam_id=? AND exam_number=?",
                    (exam_id, c),
                ).fetchone() is None
            ]
            if unknown:
                raise UnknownCandidateError(unknown)
            conn.execute(
                "DELETE FROM candidates WHERE exam_id=? AND scan_id=?", (exam_id, scan_id)
            )
            conn.executemany(
                "INSERT INTO candidates(exam_id, scan_id, exam_number) VALUES (?,?,?)",
                [(exam_id, scan_id, c) for c in candidates],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _ensure_back(conn: sqlite3.Connection, exam_id: str, scan_id: str) -> None:
        row = conn.execute(
            "SELECT 1 FROM backs WHERE exam_id=? AND scan_id=?", (exam_id, scan_id)
        ).fetchone()
        if row is None:
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM backs WHERE exam_id=?", (exam_id,)
            ).fetchone()["c"]
            if cnt >= MAX_BACKS:
                raise CapacityError(f"每场考试至多 {MAX_BACKS} 个背面扫描编号")
            conn.execute(
                "INSERT INTO backs(exam_id, scan_id) VALUES (?,?)", (exam_id, scan_id)
            )

    def delete_exam(self, exam_id: str) -> bool:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("DELETE FROM exams WHERE exam_id=?", (exam_id,))
            conn.commit()
            return cur.rowcount > 0
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---------- 一致性快照读 ----------

    @contextmanager
    def read_snapshot(self, exam_id: str):
        """在同一读事务内取出该考试全部候选与分数；事务持有到 with 块结束。

        WAL 模式下，快照读取期间其它连接的更正/录分仍可正常提交，
        但本快照看到的内容固定为事务开始时的已提交状态。
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT exam_id FROM exams WHERE exam_id=?", (exam_id,)
            ).fetchone()
            if row is None:
                yield None
                return
            fronts = {
                r["exam_number"]: r["score"]
                for r in conn.execute(
                    "SELECT exam_number, score FROM fronts WHERE exam_id=?", (exam_id,)
                )
            }
            backs: dict[str, dict] = {}
            for r in conn.execute(
                "SELECT scan_id, score FROM backs WHERE exam_id=?", (exam_id,)
            ):
                backs[r["scan_id"]] = {"score": r["score"], "candidates": []}
            for r in conn.execute(
                "SELECT scan_id, exam_number FROM candidates WHERE exam_id=? "
                "ORDER BY scan_id, exam_number",
                (exam_id,),
            ):
                backs[r["scan_id"]]["candidates"].append(r["exam_number"])
            yield {"exam_id": exam_id, "fronts": fronts, "backs": backs}
        finally:
            conn.rollback()  # 只读事务，释放快照
            conn.close()

    def overview(self, exam_id: str) -> dict | None:
        with self.read_snapshot(exam_id) as snap:
            if snap is None:
                return None
            return {
                "exam_id": exam_id,
                "front_count": len(snap["fronts"]),
                "back_count": len(snap["backs"]),
                "fronts": [
                    {"exam_number": k, "score": snap["fronts"][k]}
                    for k in sorted(snap["fronts"])
                ],
                "backs": [
                    {
                        "scan_id": k,
                        "score": snap["backs"][k]["score"],
                        "candidates": snap["backs"][k]["candidates"],
                    }
                    for k in sorted(snap["backs"])
                ],
            }

    # ---------- 背分错行核查 / 改单 ----------

    def fetch_back_segment(
        self, exam_id: str, segment_scan_ids: list[str]
    ) -> dict | None:
        """在同一读事务内取走核查段的已入库背分与版本号（一致性快照）。

        返回 {"scan_ids", "scores", "versions"}；考试整体不存在返回 None；
        段内有未登记/缺分背页时返回带 missing/unscored 的字典，由上层校验。
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            exam = conn.execute(
                "SELECT 1 FROM exams WHERE exam_id=?", (exam_id,)
            ).fetchone()
            if exam is None:
                return None
            rows = {
                r["scan_id"]: (r["score"], r["score_version"])
                for r in conn.execute(
                    "SELECT scan_id, score, score_version FROM backs WHERE exam_id=?",
                    (exam_id,),
                )
            }
            missing: list[str] = []
            unscored: list[str] = []
            scores: list[int] = []
            versions: dict[str, int] = {}
            for scan_id in segment_scan_ids:
                row = rows.get(scan_id)
                if row is None:
                    missing.append(scan_id)
                    continue
                score, version = row
                if score is None:
                    unscored.append(scan_id)
                else:
                    scores.append(score)
                versions[scan_id] = version
            return {
                "scan_ids": list(segment_scan_ids),
                "scores": scores,
                "versions": versions,
                "missing_scan_ids": missing,
                "unscored_scan_ids": unscored,
            }
        finally:
            conn.rollback()
            conn.close()

    def create_correction_order(
        self,
        order_id: str,
        exam_id: str,
        segment_scan_ids: list[str],
        changes: list[dict],
        baseline: list[dict],
    ) -> dict:
        """唯一解落库一张 pending 改单（baseline 记录取数时刻每段内背页版本号）。"""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO correction_orders"
                "(order_id, exam_id, status, segment_scan_ids, changes, baseline_json) "
                "VALUES (?,?, 'pending', ?,?,?)",
                (
                    order_id,
                    exam_id,
                    json.dumps(segment_scan_ids, ensure_ascii=False),
                    json.dumps(changes, ensure_ascii=False),
                    json.dumps(baseline, ensure_ascii=False),
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return self.get_correction_order(order_id)

    def get_correction_order(self, order_id: str) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM correction_orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if row is None:
                return None
            return self._order_row_to_dict(row)
        finally:
            conn.close()

    def confirm_correction_order(self, order_id: str) -> dict:
        """确认改单：在一个写事务内一次改完，并把改单置为 confirmed。

        - 已 confirmed：重送只返回原回执，不再改分；
        - 已 voided：返回退回原因；
        - pending 但段内版本号与取数时不一致（段内背分被再次入账）→
          置 voided 并抛 OrderStaleError；
        - pending 且版本一致 → 逐行改分（只改确有差异的行），写回执。
        """
        conn = self._connect()
        closed = False
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM correction_orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if row is None:
                raise LookupError(order_id)
            order = self._order_row_to_dict(row)

            if order["status"] == "confirmed":
                conn.rollback()
                return order
            if order["status"] == "voided":
                conn.rollback()
                raise OrderStaleError(
                    order["void_reason"] or "改单已退回", []
                )

            baseline = json.loads(row["baseline_json"])
            changed_scan_ids: list[str] = []
            for item in baseline:
                cur = conn.execute(
                    "SELECT score_version FROM backs "
                    "WHERE exam_id=? AND scan_id=?",
                    (row["exam_id"], item["scan_id"]),
                ).fetchone()
                if cur is None or cur["score_version"] != item["score_version"]:
                    changed_scan_ids.append(item["scan_id"])

            if changed_scan_ids:
                reason = (
                    "核查取数后该段内有背分再次入账（扫描号: "
                    + ", ".join(changed_scan_ids)
                    + "），旧改单退回；请重新核查后再开改单。"
                )
                conn.execute(
                    f"UPDATE correction_orders SET status='voided', void_reason=?, "
                    f"confirmed_at={_NOW} WHERE order_id=?",
                    (reason, order_id),
                )
                conn.commit()
                conn.close()
                closed = True
                raise OrderStaleError(reason, changed_scan_ids)

            changes = json.loads(row["changes"])
            applied: list[dict] = []
            for change in changes:
                scan_id = change["scan_id"]
                cur = conn.execute(
                    "SELECT score FROM backs WHERE exam_id=? AND scan_id=?",
                    (row["exam_id"], scan_id),
                ).fetchone()
                if cur is None:
                    conn.rollback()
                    raise OrderStaleError(
                        f"背页 {scan_id} 已不存在，旧改单退回", [scan_id]
                    )
                if cur["score"] != change["to_score"]:
                    conn.execute(
                        f"UPDATE backs SET score=?, score_version=score_version+1, "
                        f"updated_at={_NOW} WHERE exam_id=? AND scan_id=?",
                        (change["to_score"], row["exam_id"], scan_id),
                    )
                applied.append(
                    {
                        "scan_id": scan_id,
                        "from_score": change["from_score"],
                        "to_score": change["to_score"],
                    }
                )

            receipt = {
                "order_id": order_id,
                "exam_id": row["exam_id"],
                "status": "confirmed",
                "applied_changes": applied,
            }
            conn.execute(
                f"UPDATE correction_orders SET status='confirmed', receipt_json=?, "
                f"confirmed_at={_NOW} WHERE order_id=?",
                (json.dumps(receipt, ensure_ascii=False), order_id),
            )
            # 同场同段的其它 pending 单基线已过期，一并退回
            conn.execute(
                "UPDATE correction_orders SET status='voided', void_reason=?, "
                f"confirmed_at={_NOW} "
                "WHERE exam_id=? AND status='pending' AND order_id<>? "
                "AND segment_scan_ids=?",
                (
                    f"改单 {order_id} 已确认改分，本单基线已过期，自动退回。",
                    row["exam_id"],
                    order_id,
                    row["segment_scan_ids"],
                ),
            )
            conn.commit()
            return self.get_correction_order(order_id)
        except Exception:
            conn.rollback()
            raise
        finally:
            if not closed:
                conn.close()

    @staticmethod
    def _order_row_to_dict(row: sqlite3.Row) -> dict:
        return {
            "order_id": row["order_id"],
            "exam_id": row["exam_id"],
            "status": row["status"],
            "segment_scan_ids": json.loads(row["segment_scan_ids"]),
            "changes": json.loads(row["changes"]),
            "baseline": json.loads(row["baseline_json"]),
            "receipt": json.loads(row["receipt_json"]) if row["receipt_json"] else None,
            "void_reason": row["void_reason"],
            "created_at": row["created_at"],
            "confirmed_at": row["confirmed_at"],
        }
