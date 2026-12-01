"""补考筛查与背分错行核查服务：FastAPI 接口层。

答题卡背面考号看不清时，阅卷员照常录分：
- 正面按考号录分，背面按扫描编号录分；
- 每张背面登记至多 8 个候选考号，填错可整体改填；
- 查询传入及格线，按候选把两面一一配齐后给出每个考号的结论。

贴分时一个背面分数挪错行时，另提供背分错行核查：按原表顺序提交核查段与
原卷实查分，枚举"单分抽出再插入另一行"的全部分数表（原表不算），
无解提示、多解列分歧背页、唯一解开改单号，确认后一个事务一次改完。
"""

from __future__ import annotations

import os
import uuid
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, StrictInt, field_validator

from .db import (
    MAX_CANDIDATES,
    MAX_REORDER_SEGMENT,
    MIN_REORDER_SEGMENT,
    CapacityError,
    Database,
    OrderStaleError,
    UnknownCandidateError,
)
from .reorder import evaluate_back_reorder
from .screening import compute_screening

NameStr = Annotated[str, Path(min_length=1, max_length=64)]


# ---------- 请求 / 响应模型 ----------

class ScoreBody(BaseModel):
    score: float | None = Field(
        default=None, ge=0, description="分数；null 表示只登记、暂不录分（再次提交可更正）"
    )


class CandidatesBody(BaseModel):
    candidates: list[str] = Field(
        default_factory=list,
        max_length=MAX_CANDIDATES,
        description=f"候选考号，至多 {MAX_CANDIDATES} 个，整体替换（填错可改）",
    )


class FrontResult(BaseModel):
    exam_number: str
    verdict: Literal["passed", "makeup", "ambiguous", "pending"]
    front_score: float | None
    possible_scan_ids: list[str]
    totals_by_scan_id: dict[str, float] | None = None
    pass_evidence_scan_id: str | None = None
    fail_evidence_scan_id: str | None = None
    pending_scan_ids: list[str] | None = None
    front_score_missing: bool = False


class Summary(BaseModel):
    total: int
    passed: int
    makeup: int
    ambiguous: int
    pending: int


class ConflictInfo(BaseModel):
    reason: Literal["front_back_count_mismatch", "no_complete_matching"]
    detail: str
    front_count: int
    back_count: int
    matched_pairs: int | None = None
    unmatched_exam_numbers: list[str] = []
    unmatched_scan_ids: list[str] = []


class ScreeningResponse(BaseModel):
    exam_id: str
    passline: float
    status: Literal["ok", "conflict"]
    summary: Summary | None = None
    results: list[FrontResult] | None = None
    conflict: ConflictInfo | None = None


# ---------- 背分错行核查模型 ----------

class VerifiedScore(BaseModel):
    scan_id: str = Field(min_length=1, max_length=64, description="从原卷核实的扫描号（须在核查段内）")
    score: StrictInt = Field(ge=0, description="从原卷核实的整数背分")


class BackReorderBody(BaseModel):
    segment_scan_ids: list[str] = Field(
        min_length=MIN_REORDER_SEGMENT,
        max_length=MAX_REORDER_SEGMENT,
        description="按原表顺序排列的同场扫描号（3～30 个，互不相同，均已录整数背分）",
    )
    verified_scores: list[VerifiedScore] = Field(
        min_length=1, description="从原卷核实的扫描号与分数（至少一条）"
    )

    @field_validator("segment_scan_ids")
    @classmethod
    def _segment_no_duplicates(cls, value: list[str]) -> list[str]:
        if any(not s.strip() for s in value):
            raise ValueError("扫描号不能为空串")
        if len(set(value)) != len(value):
            raise ValueError("核查段扫描号存在重复")
        return value

    @field_validator("verified_scores")
    @classmethod
    def _verified_no_duplicates(cls, value: list["VerifiedScore"]) -> list["VerifiedScore"]:
        ids = [item.scan_id for item in value]
        if len(set(ids)) != len(ids):
            raise ValueError("实查分中同一扫描号出现多次")
        return value


class ReorderRow(BaseModel):
    scan_id: str
    stored_score: int
    candidate_score: int
    changed: bool


class CandidateTable(BaseModel):
    scores: list[int]
    rows: list[ReorderRow]


class Dispute(BaseModel):
    scan_id: str
    possible_scores: list[int]


class ReorderChange(BaseModel):
    scan_id: str
    from_score: int
    to_score: int


class BackReorderResponse(BaseModel):
    exam_id: str
    status: Literal["no_solution", "multiple", "unique"]
    message: str
    segment_scan_ids: list[str]
    stored_scores: list[int]
    verified_scores: list[VerifiedScore]
    candidate_tables: list[CandidateTable] | None = None
    disputes: list[Dispute] | None = None
    changes: list[ReorderChange] | None = None
    order_id: str | None = Field(default=None, description="唯一解时的改单号；多解/无解时为空")


class OrderReceipt(BaseModel):
    order_id: str
    exam_id: str
    status: str
    applied_changes: list[ReorderChange]


class CorrectionOrderResponse(BaseModel):
    order_id: str
    exam_id: str
    status: Literal["pending", "confirmed", "voided"]
    segment_scan_ids: list[str]
    changes: list[ReorderChange]
    receipt: OrderReceipt | None = None
    void_reason: str | None = None
    created_at: str
    confirmed_at: str | None = None


# ---------- 应用工厂 ----------

def create_app(db: Database) -> FastAPI:
    app = FastAPI(
        title="补考筛查与背分错行核查服务",
        version="1.1.0",
        description=(
            "答题卡背面考号不清时的补考筛查：正面按考号录分、背面按扫描编号录分，"
            "按候选考号把两面一一配齐，依据及格线给出 通过/补考/歧义/待录 结论。\n\n"
            "另提供背分错行核查：贴分时一个背面分数挪错行时，按原表顺序提交核查段与"
            "原卷实查分，枚举“单分抽出再插入另一行”的全部分数表，给出无解/多解/唯一解，"
            "唯一解时开改单号，确认后一次性改单。"
        ),
    )
    app.state.db = db
    # 测试钩子：快照读取之后、推算之前调用（默认空），用于验证快照隔离。
    app.state.after_snapshot_hook = None

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse(url="/docs")

    @app.get("/health", tags=["meta"])
    def health():
        return {"status": "ok"}

    @app.put("/exams/{exam_id}/fronts/{exam_number}", tags=["entry"])
    def put_front(
        body: ScoreBody,
        exam_id: NameStr,
        exam_number: NameStr,
    ):
        """登记正面考号并按考号录分（重复提交即更正；score=null 只登记不录分）。"""
        try:
            db.upsert_front(exam_id, exam_number, body.score)
        except CapacityError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return {"exam_id": exam_id, "exam_number": exam_number, "score": body.score}

    @app.put("/exams/{exam_id}/backs/{scan_id}/score", tags=["entry"])
    def put_back_score(
        body: ScoreBody,
        exam_id: NameStr,
        scan_id: NameStr,
    ):
        """按扫描编号给背面录分（重复提交即更正）。"""
        try:
            db.upsert_back_score(exam_id, scan_id, body.score)
        except CapacityError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return {"exam_id": exam_id, "scan_id": scan_id, "score": body.score}

    @app.put("/exams/{exam_id}/backs/{scan_id}/candidates", tags=["entry"])
    def put_back_candidates(
        body: CandidatesBody,
        exam_id: NameStr,
        scan_id: NameStr,
    ):
        """整体替换一张背面的候选考号（至多 8 个，须为已登记的正面考号）。"""
        if len(set(body.candidates)) != len(body.candidates):
            raise HTTPException(status_code=422, detail="候选考号存在重复")
        try:
            db.replace_candidates(exam_id, scan_id, body.candidates)
        except CapacityError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except UnknownCandidateError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"候选考号未登记为正面考号: {', '.join(exc.unknown)}",
            )
        return {
            "exam_id": exam_id,
            "scan_id": scan_id,
            "candidates": body.candidates,
        }

    @app.get("/exams/{exam_id}", tags=["query"])
    def get_exam(exam_id: NameStr):
        """查看一场考试当前已登记的全部数据（核对用）。"""
        data = db.overview(exam_id)
        if data is None:
            raise HTTPException(status_code=404, detail="考试不存在")
        return data

    @app.delete("/exams/{exam_id}", tags=["query"])
    def delete_exam(exam_id: NameStr):
        """清空一场考试（演示/重录用）。"""
        if not db.delete_exam(exam_id):
            raise HTTPException(status_code=404, detail="考试不存在")
        return {"deleted": exam_id}

    @app.get(
        "/exams/{exam_id}/screening",
        response_model=ScreeningResponse,
        response_model_exclude_none=True,
        tags=["query"],
    )
    def screening(
        request: Request,
        exam_id: NameStr,
        passline: float = Query(ge=0, description="及格线（总分 >= 及格线 为及格）"),
    ):
        """补考筛查：使用查询开始时刻的同一份已提交候选与分数推算。

        推算期间的候选更正与录分照常入库，但不影响本次结果。
        """
        with db.read_snapshot(exam_id) as snap:
            if snap is None:
                raise HTTPException(status_code=404, detail="考试不存在")
            hook = request.app.state.after_snapshot_hook
            if hook is not None:
                hook()
            return compute_screening(snap, passline)

    @app.post(
        "/exams/{exam_id}/back-reorder-checks",
        response_model=BackReorderResponse,
        response_model_exclude_none=True,
        tags=["back-reorder"],
    )
    def back_reorder_check(exam_id: NameStr, body: BackReorderBody):
        """背分错行核查。

        教务员按原表顺序填同场 3～30 个不同扫描号（均已有整数背分），
        再填从原卷核实的扫描号和分数。系统从同一份已入库背分出发，只枚举
        "抽出一个分数插入另一行、其余分数相对顺序不变"得到的不同分数表
        （原表不算），只保留与实查分相符的：

        - 无解 → `no_solution`，提示补查；
        - 多解 → `multiple`，列出仍有分歧的背页及各自可能的分数；
        - 唯一解 → `unique`，列出改分项并返回改单号 `order_id`，
          凭改单号调确认接口一次改完。

        查错行时段内背页仍可照常录分；取数后段内任一背分再次入账，
        即使改回原值，确认时旧单也会被退回。段外录分不影响确认。
        """
        segment = body.segment_scan_ids
        segment_set = set(segment)
        outside = [item.scan_id for item in body.verified_scores
                   if item.scan_id not in segment_set]
        if outside:
            raise HTTPException(
                status_code=422,
                detail="实查分扫描号不在核查段内: " + ", ".join(outside),
            )

        segment_data = db.fetch_back_segment(exam_id, segment)
        if segment_data is None:
            raise HTTPException(status_code=404, detail="考试不存在")
        if segment_data["missing_scan_ids"] or segment_data["unscored_scan_ids"]:
            problems = []
            if segment_data["missing_scan_ids"]:
                problems.append(
                    "未登记扫描号: " + ", ".join(segment_data["missing_scan_ids"])
                )
            if segment_data["unscored_scan_ids"]:
                problems.append(
                    "未录背分扫描号: " + ", ".join(segment_data["unscored_scan_ids"])
                )
            raise HTTPException(status_code=422, detail="；".join(problems))

        stored_scores = [_as_int(score) for score in segment_data["scores"]]
        verified = [(item.scan_id, item.score) for item in body.verified_scores]
        result = evaluate_back_reorder(segment, stored_scores, verified)

        response = {"exam_id": exam_id, **result}
        if result["status"] == "unique":
            baseline = [
                {
                    "scan_id": scan_id,
                    "score": stored_scores[k],
                    "score_version": segment_data["versions"][scan_id],
                }
                for k, scan_id in enumerate(segment)
            ]
            order_id = f"BO-{uuid.uuid4().hex[:12].upper()}"
            db.create_correction_order(
                order_id=order_id,
                exam_id=exam_id,
                segment_scan_ids=segment,
                changes=result["changes"],
                baseline=baseline,
            )
            response["order_id"] = order_id
        return response

    @app.post(
        "/correction-orders/{order_id}/confirm",
        response_model=CorrectionOrderResponse,
        response_model_exclude_none=True,
        tags=["back-reorder"],
    )
    def confirm_correction_order(order_id: NameStr):
        """确认改单：一个事务内一次改完所有改分项。

        - pending 且段内背分未再入账 → 改分并返回回执；
        - 取数后段内有背分再次入账（含改回原值）→ 旧单退回（409，voided），
          需重新核查开单；
        - 已确认的单重送 → 只返回原回执，不重复改分；
        - 改单状态持久化在 SQLite，服务重启后照常确认/查询。
        """
        try:
            order = db.confirm_correction_order(order_id)
        except LookupError:
            raise HTTPException(status_code=404, detail="改单号不存在")
        except OrderStaleError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": exc.reason,
                    "changed_scan_ids": exc.changed_scan_ids,
                },
            )
        return order

    @app.get(
        "/correction-orders/{order_id}",
        response_model=CorrectionOrderResponse,
        response_model_exclude_none=True,
        tags=["back-reorder"],
    )
    def get_correction_order(order_id: NameStr):
        """查询改单状态（pending / confirmed / voided）与回执。"""
        order = db.get_correction_order(order_id)
        if order is None:
            raise HTTPException(status_code=404, detail="改单号不存在")
        return order

    return app


def _as_int(value: float) -> int:
    """已入库背分必须是整数才允许进入错行核查（非整数视为入参问题）。"""
    if not float(value).is_integer():
        raise HTTPException(
            status_code=422,
            detail=f"背分 {value} 不是整数，背分错行核查仅支持整数背分",
        )
    return int(value)


def _default_db_path() -> str:
    return os.environ.get("APP_DB", os.path.join("data", "screening.db"))


app = create_app(Database(_default_db_path()))
