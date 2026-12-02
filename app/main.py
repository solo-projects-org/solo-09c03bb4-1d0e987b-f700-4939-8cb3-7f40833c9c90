"""FastAPI 复核接口。

路由总览
--------
GET    /health                                  健康检查
POST   /api/batches                             建批（表号至多 20 个）
GET    /api/batches                             批次列表
GET    /api/batches/{batch_id}                  批次详情（轮次 + 最近判定）
POST   /api/batches/{batch_id}/rounds           按轮补报 / 换报（同号即换报）
GET    /api/batches/{batch_id}/rounds            已生效轮次报告
GET    /api/batches/{batch_id}/rounds/history    轮次变更流水（补报/换报/删除）
GET    /api/batches/{batch_id}/judgments        最近生效判定（可 ?version= 看历史）
GET    /api/batches/{batch_id}/judgment-versions 判定版本列表
POST   /api/batches/{batch_id}/recompute        按当前报告重新复核
DELETE /api/batches/{batch_id}/rounds/{round_no} 删除一轮并重算

整批互证核查（leave-one-out：哪些轮的未应答数能由其他轮独立核实）
POST   /api/batches/{batch_id}/cross-checks          发起整批核查（可指定 version）
GET    /api/batches/{batch_id}/cross-checks          核查记录列表（含各版核查状态）
GET    /api/batches/{batch_id}/cross-checks/current  现行生效版的核查结果（未核查则 404 明示）
GET    /api/batches/{batch_id}/cross-checks/versions/{version}  按判定版号回查核查结果
GET    /api/batches/{batch_id}/cross-checks/{check_id} 按核查记录 id 取整份结果
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import __version__, config, service
from .schemas import BatchCreate, CrossCheckRequest, RoundReportIn


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 启动即确保 schema 就绪（Docker 卷首次挂载时也会自动建库）
    service.init_db(config.DB_PATH)
    yield


app = FastAPI(
    title="老试台复核接口",
    description=(
        "老试台每轮只留接入表号与未应答台数；本服务用全局不变的表应答状态"
        "枚举所有符合各轮计数的情形，状态恒一致才确认应答/未应答，否则列待单测。"
        "报告与判定在同一事务生效；无解或保存失败时整笔退回。"
    ),
    version=__version__,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# --------------------------------------------------------------------------- #
# 异常处理：统一错误体 {"detail": {"code", "message", ...}}
# --------------------------------------------------------------------------- #


@app.exception_handler(service.NotFoundError)
async def not_found_handler(_request, exc: service.NotFoundError):
    return JSONResponse(
        status_code=404,
        content={"detail": {"code": "NOT_FOUND", "message": str(exc)}},
    )


@app.exception_handler(service.CrossCheckNotFound)
async def cross_check_not_found_handler(_request, exc: service.CrossCheckNotFound):
    return JSONResponse(status_code=404, content={"detail": exc.detail})


@app.exception_handler(service.RequestValidationError)
async def validation_handler(_request, exc: service.RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": {"code": "VALIDATION_ERROR", "message": str(exc)}},
    )


@app.exception_handler(service.InfeasibleSubmission)
async def infeasible_handler(_request, exc: service.InfeasibleSubmission):
    return JSONResponse(status_code=409, content={"detail": exc.detail})


@app.exception_handler(service.PublishConflict)
async def conflict_handler(_request, exc: service.PublishConflict):
    return JSONResponse(
        status_code=503,
        content={
            "detail": {
                "code": "CONCURRENT_CONFLICT",
                "message": str(exc),
                "retryable": True,
            }
        },
    )


@app.exception_handler(sqlite3.Error)
async def sqlite_error_handler(_request, exc: sqlite3.Error):
    # 任何保存失败都已在 service 事务中 ROLLBACK，已生效数据不受影响
    return JSONResponse(
        status_code=500,
        content={
            "detail": {
                "code": "SAVE_FAILED",
                "message": f"数据库保存失败，本笔提交已退回，沿用已生效报告和判定: {exc}",
            }
        },
    )


# --------------------------------------------------------------------------- #
# 基础
# --------------------------------------------------------------------------- #


@app.get("/health", tags=["system"])
def health():
    return {
        "status": "ok",
        "service": "meter-review",
        "version": __version__,
        "db_path": str(config.DB_PATH),
        "max_meters": config.MAX_METERS,
    }


@app.get("/", tags=["system"])
def root():
    return {
        "service": "meter-review",
        "version": __version__,
        "docs": "/docs",
        "health": "/health",
        "endpoints": [
            "POST /api/batches",
            "GET /api/batches",
            "GET /api/batches/{batch_id}",
            "POST /api/batches/{batch_id}/rounds",
            "GET /api/batches/{batch_id}/rounds",
            "GET /api/batches/{batch_id}/rounds/history",
            "GET /api/batches/{batch_id}/judgments",
            "GET /api/batches/{batch_id}/judgment-versions",
            "POST /api/batches/{batch_id}/recompute",
            "DELETE /api/batches/{batch_id}/rounds/{round_no}",
            "POST /api/batches/{batch_id}/cross-checks",
            "GET /api/batches/{batch_id}/cross-checks",
            "GET /api/batches/{batch_id}/cross-checks/current",
            "GET /api/batches/{batch_id}/cross-checks/versions/{version}",
            "GET /api/batches/{batch_id}/cross-checks/{check_id}",
        ],
    }


# --------------------------------------------------------------------------- #
# 批次
# --------------------------------------------------------------------------- #


@app.post("/api/batches", status_code=201, tags=["batches"])
def create_batch(body: BatchCreate):
    return service.create_batch(body.name, body.meter_ids)


@app.get("/api/batches", tags=["batches"])
def list_batches():
    return {"batches": service.list_batches()}


@app.get("/api/batches/{batch_id}", tags=["batches"])
def get_batch(batch_id: str):
    return service.get_batch(batch_id)


# --------------------------------------------------------------------------- #
# 轮次报告：补报 / 换报
# --------------------------------------------------------------------------- #


@app.post("/api/batches/{batch_id}/rounds", tags=["rounds"])
def submit_round(batch_id: str, body: RoundReportIn):
    # round_no 已存在 -> service 内识别为换报；不存在 -> 补报
    return service.submit_round(
        batch_id,
        round_no=body.round_no,
        connected_meter_ids=body.connected_meter_ids,
        non_response_count=body.non_response_count,
        note=body.note,
    )


@app.get("/api/batches/{batch_id}/rounds", tags=["rounds"])
def list_rounds(batch_id: str):
    return {"batch_id": batch_id, "rounds": service.list_rounds(batch_id)}


@app.get("/api/batches/{batch_id}/rounds/history", tags=["rounds"])
def list_round_history(batch_id: str):
    return {"batch_id": batch_id, "history": service.list_round_history(batch_id)}


@app.delete("/api/batches/{batch_id}/rounds/{round_no}", tags=["rounds"])
def delete_round(batch_id: str, round_no: int):
    return service.delete_round(batch_id, round_no)


# --------------------------------------------------------------------------- #
# 判定
# --------------------------------------------------------------------------- #


@app.get("/api/batches/{batch_id}/judgments", tags=["judgments"])
def get_judgments(
    batch_id: str,
    version: Optional[int] = Query(default=None, ge=1, description="历史判定版本；缺省取最近生效"),
):
    return service.get_judgments(batch_id, version)


@app.get("/api/batches/{batch_id}/judgment-versions", tags=["judgments"])
def list_judgment_versions(batch_id: str):
    return {"batch_id": batch_id, "versions": service.list_judgment_versions(batch_id)}


@app.post("/api/batches/{batch_id}/recompute", tags=["judgments"])
def recompute(batch_id: str):
    return service.recompute_batch(batch_id)


# --------------------------------------------------------------------------- #
# 整批互证核查（leave-one-out）
# --------------------------------------------------------------------------- #


@app.post("/api/batches/{batch_id}/cross-checks", tags=["cross-checks"])
def create_cross_check(
    batch_id: str,
    payload: Optional[CrossCheckRequest] = None,
    version: Optional[int] = Query(
        default=None,
        ge=1,
        description="判定版号；也可放在 JSON 请求体 {\"version\": N} 中。"
        "省略时取核查开始时的生效版。",
    ),
):
    """发起整批核查并整份保存结果。

    可通过 JSON 体 ``{"version": N}`` 或查询参数 ``?version=N`` 指定判定版；
    两者都给时以请求体为准。
    """
    requested = version
    if payload is not None and payload.version is not None:
        requested = payload.version
    return service.create_cross_check(batch_id, requested)


@app.get("/api/batches/{batch_id}/cross-checks", tags=["cross-checks"])
def list_cross_checks(batch_id: str):
    return service.list_cross_checks(batch_id)


# 注意：/current 与 /versions/{version} 必须在 /{check_id} 之前注册，
# 否则 "current" 会被当作 check_id 捕获。
@app.get("/api/batches/{batch_id}/cross-checks/current", tags=["cross-checks"])
def get_current_cross_check(batch_id: str):
    return service.get_current_cross_check(batch_id)


@app.get(
    "/api/batches/{batch_id}/cross-checks/versions/{version}",
    tags=["cross-checks"],
)
def get_version_cross_check(batch_id: str, version: int):
    return service.get_cross_check_for_version(batch_id, version)


@app.get("/api/batches/{batch_id}/cross-checks/{check_id}", tags=["cross-checks"])
def get_cross_check(batch_id: str, check_id: str):
    return service.get_cross_check(batch_id, check_id)
