"""FastAPI 入口: CTD 同压温差复标核对 + 批次入账与基准档对比。"""
from __future__ import annotations

import math
import os
import threading

from fastapi import FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.batch import compare_job_results
from app.core import SegmentSeries, recheck_job
from app.schemas import (
    BatchCreateRequest,
    BatchResponse,
    CompareRequest,
    CompareResponse,
    JobSubmitRequest,
    JobSubmitResponse,
    RecheckRequest,
    RecheckResponse,
    Segment,
)
from app.store import BatchStore

DEFAULT_DB_PATH = "./ctd.db"


def _json_safe(value):
    """把 NaN/Inf 等非有限浮点替换为字符串, 保证 422 响应可序列化。"""
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _to_series(segment: Segment) -> SegmentSeries:
    return SegmentSeries(
        pressure_times=[p.t for p in segment.pressure],
        pressure_values=[p.pressure for p in segment.pressure],
        temperature_times=[p.t for p in segment.temperature],
        temperature_values=[p.temperature for p in segment.temperature],
    )


def create_app(db_path: str | None = None) -> FastAPI:
    """应用工厂; db_path 为空时取环境变量 CTD_DB_PATH, 默认 ./ctd.db。"""
    app = FastAPI(
        title="CTD 同压温差复标核对",
        version="1.1.0",
        description=(
            "接收一次作业的下放/回收两段记录(同一时钟上的压力与温度读数), "
            "对一组待核压力给出回收减下放的温差; 多次经过或缺数据时逐压力说明原因。"
            "批次接口支持建批固定核对参数、按作业号+修订号入账、"
            "以及相对基准档的温差中位数对比。"
        ),
    )

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(request, exc):
        try:
            detail = jsonable_encoder(exc.errors())
        except Exception:  # pragma: no cover - 兜底
            detail = str(exc)
        return JSONResponse(status_code=422, content={"detail": _json_safe(detail)})

    # 存储惰性创建: 仅批次接口首次使用时才打开/建库, 原核对接口不依赖数据库
    _store_lock = threading.Lock()
    _store: dict = {}

    def get_store() -> BatchStore:
        if "store" not in _store:
            with _store_lock:
                if "store" not in _store:
                    path = db_path or os.environ.get("CTD_DB_PATH", DEFAULT_DB_PATH)
                    _store["store"] = BatchStore(path)
        return _store["store"]

    @app.get("/health")
    def health():
        return {"status": "ok"}

    # ---------- 原核对接口(无状态, 照常使用) ----------

    @app.post("/api/v1/ctd/recheck", response_model=RecheckResponse)
    def recheck(req: RecheckRequest) -> RecheckResponse:
        downcast = _to_series(req.downcast)
        upcast = _to_series(req.upcast)
        try:
            results = recheck_job(
                downcast=downcast,
                upcast=upcast,
                pressures=req.pressures,
                temp_lag=req.temp_lag_seconds,
                max_gap=req.max_interp_gap_seconds,
            )
        except ValueError as exc:
            # 时间戳未严格递增等输入问题
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return RecheckResponse(
            temp_lag_seconds=req.temp_lag_seconds,
            max_interp_gap_seconds=req.max_interp_gap_seconds,
            result_count=len(results),
            results=results,
        )

    # ---------- 批次接口 ----------

    @app.post(
        "/api/v1/ctd/batches", response_model=BatchResponse, status_code=201
    )
    def create_batch(req: BatchCreateRequest) -> BatchResponse:
        # 待核压力去重并保持提交顺序, 与核对接口口径一致
        pressures = list(dict.fromkeys(req.pressures))
        batch = get_store().create_batch(
            pressures=pressures,
            temp_lag_seconds=req.temp_lag_seconds,
            max_interp_gap_seconds=req.max_interp_gap_seconds,
        )
        return BatchResponse(**batch, job_count=0)

    @app.get("/api/v1/ctd/batches/{batch_id}", response_model=BatchResponse)
    def get_batch(batch_id: str) -> BatchResponse:
        batch = get_store().get_batch(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="批次不存在")
        return BatchResponse(**batch)

    @app.post(
        "/api/v1/ctd/batches/{batch_id}/jobs", response_model=JobSubmitResponse
    )
    def submit_job(batch_id: str, req: JobSubmitRequest) -> JobSubmitResponse:
        store = get_store()
        batch = store.get_batch(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="批次不存在")
        downcast = _to_series(req.downcast)
        upcast = _to_series(req.upcast)
        try:
            # 核对在写库事务之外进行: 一份作业核对期间, 其他作业仍能入账
            results = recheck_job(
                downcast=downcast,
                upcast=upcast,
                pressures=batch["pressures"],
                temp_lag=batch["temp_lag_seconds"],
                max_gap=batch["max_interp_gap_seconds"],
            )
        except ValueError as exc:
            # 输入非法(如时间戳未严格递增): 不写入, 现行数据不变
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # 单条 UPSERT 原子入账: 只接受更高修订, 整次替换旧版
        accepted, current = store.save_job_results(
            batch_id, req.job_id, req.revision, results
        )
        return JobSubmitResponse(
            batch_id=batch_id,
            job_id=req.job_id,
            revision=req.revision,
            accepted=accepted,
            current_revision=current,
            results=results if accepted else None,
        )

    @app.post(
        "/api/v1/ctd/batches/{batch_id}/compare", response_model=CompareResponse
    )
    def compare(batch_id: str, req: CompareRequest) -> CompareResponse:
        store = get_store()
        batch = store.get_batch(batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="批次不存在")
        pressures = batch["pressures"]
        baseline = req.baseline_pressure
        if baseline not in pressures:
            raise HTTPException(
                status_code=422,
                detail=f"基准档 {baseline} 不在批次待核压力 {pressures} 内",
            )
        # 对比档去重并保持提交顺序
        comparisons = list(dict.fromkeys(req.comparison_pressures))
        unknown = [p for p in comparisons if p not in pressures]
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"对比档 {unknown} 不在批次待核压力 {pressures} 内",
            )
        if baseline in comparisons:
            raise HTTPException(
                status_code=422, detail="对比档不能包含基准档"
            )
        # 单事务快照读取已入账核对结果, 名单与统计对应同一时点, 不重读原始记录
        job_rows = store.list_job_results(batch_id)
        included, excluded, medians = compare_job_results(
            job_rows, baseline, comparisons
        )
        return CompareResponse(
            batch_id=batch_id,
            baseline_pressure=baseline,
            comparison_pressures=comparisons,
            job_count=len(job_rows),
            included_count=len(included),
            included_jobs=included,
            medians=medians,
            excluded_jobs=excluded,
        )

    return app


app = create_app()
