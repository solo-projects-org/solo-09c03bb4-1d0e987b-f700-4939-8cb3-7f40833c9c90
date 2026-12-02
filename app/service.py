"""业务服务层：批次 / 轮次报告 / 判定版本的读写与事务边界。

并发与一致性策略
------------------
1. 求解（CPU 枚举，最多 2^20）在**写事务之外**完成，不持有 SQLite 写锁，
   因此一批在重算时，同批其他轮次的换报/补报仍可快速提交。
2. 发布时用 ``BEGIN IMMEDIATE`` 取写锁，并比对读取时的
   ``batches.current_version``：若期间已有别的提交生效，则放弃本次结果、
   基于最新已生效报告重新求解后重试（乐观并发 + 重试）。
3. 版本守卫通过后，在**同一个事务**里写入轮次报告（含历史）、新判定版本
   与全部判定行，并推进 ``current_version`` 指针；报告与判定要么一起生效，
   要么一起回滚。
4. 若合并约束无解，或任何保存步骤失败，事务 ROLLBACK，本笔提交不留痕迹，
   查询继续读到上一个已生效版本的报告与判定。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from . import config, crosscheck, solver
from .db import connect, init_db  # noqa: F401  (init_db 供 main 启动调用)


# --------------------------------------------------------------------------- #
# 异常
# --------------------------------------------------------------------------- #


class ServiceError(Exception):
    """服务层基础异常。"""


class NotFoundError(ServiceError):
    pass


class RequestValidationError(ServiceError):
    pass


class InfeasibleSubmission(ServiceError):
    """新报告与已生效轮次合起来不存在可行状态；本笔提交应退回。"""

    def __init__(self, message: str, *, detail: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.detail = detail or {"code": "NO_SOLUTION", "message": message}


class PublishConflict(ServiceError):
    """多次乐观重试后仍与并发提交冲突。"""


class CrossCheckNotFound(ServiceError):
    """指定版号存在，但该版尚未保存过整批核查结果。"""

    def __init__(self, message: str, *, detail: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.detail = detail or {"code": "CROSS_CHECK_NOT_FOUND", "message": message}


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_batch_id() -> str:
    return "batch_" + uuid.uuid4().hex[:16]


def normalize_meter_ids(
    values: Sequence[str],
    *,
    field_name: str = "表号",
    allow_empty: bool = False,
) -> list[str]:
    """清洗并校验表号列表：去空白、去空、查重、限长、限数量。"""
    if not isinstance(values, (list, tuple)):
        raise RequestValidationError(f"{field_name}必须是数组")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise RequestValidationError(f"{field_name}必须是字符串")
        meter_id = raw.strip()
        if not meter_id:
            raise RequestValidationError(f"{field_name}不能为空")
        if len(meter_id) > config.MAX_METER_ID_LEN:
            raise RequestValidationError(
                f"{field_name}最长 {config.MAX_METER_ID_LEN} 个字符: {meter_id!r}"
            )
        if meter_id in seen:
            raise RequestValidationError(f"{field_name}重复: {meter_id}")
        seen.add(meter_id)
        cleaned.append(meter_id)
    if not cleaned and not allow_empty:
        raise RequestValidationError(f"{field_name}至少需要 1 个")
    if len(cleaned) > config.MAX_METERS:
        raise RequestValidationError(f"{field_name}至多 {config.MAX_METERS} 个")
    return cleaned


def validate_round_payload(
    batch_meter_ids: Sequence[str],
    round_no: Any,
    connected_meter_ids: Sequence[str],
    non_response_count: Any,
    note: Any = "",
) -> dict[str, Any]:
    """轮次提交的语义校验（HTTP 模型已做形状校验，这里再做服务端兜底）。"""
    if isinstance(round_no, bool) or not isinstance(round_no, int):
        raise RequestValidationError("round_no 必须是正整数")
    if not (1 <= round_no <= config.MAX_ROUND_NO):
        raise RequestValidationError(
            f"round_no 必须在 1..{config.MAX_ROUND_NO} 之间"
        )

    connected = normalize_meter_ids(
        connected_meter_ids, field_name="接入表号", allow_empty=True
    )
    batch_set = set(batch_meter_ids)
    unknown = [mid for mid in connected if mid not in batch_set]
    if unknown:
        raise RequestValidationError(
            f"第 {round_no} 轮接入表不在本批表号清单中: {', '.join(unknown)}"
        )

    if isinstance(non_response_count, bool) or not isinstance(non_response_count, int):
        raise RequestValidationError("non_response_count 必须是整数")
    if non_response_count < 0:
        raise RequestValidationError("non_response_count 不能为负")
    if non_response_count > len(connected):
        raise RequestValidationError(
            f"第 {round_no} 轮未应答台数 {non_response_count} 大于接入表数 "
            f"{len(connected)}"
        )

    note_text = (note or "").strip() if isinstance(note, str) else ""
    if len(note_text) > config.MAX_NOTE_LEN:
        raise RequestValidationError(f"备注最长 {config.MAX_NOTE_LEN} 字符")

    return {
        "round_no": round_no,
        "connected_meter_ids": connected,
        "non_response_count": non_response_count,
        "note": note_text,
    }


def _batch_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "meter_ids": json.loads(row["meter_ids"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "current_version": row["current_version"],
    }


def _round_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "round_no": row["round_no"],
        "connected_meter_ids": json.loads(row["connected_meter_ids"]),
        "non_response_count": row["non_response_count"],
        "note": row["note"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _judgment_item(verdict: solver.MeterVerdict) -> dict[str, Any]:
    return {
        "meter_id": verdict.meter_id,
        "status": verdict.status,
        "status_label": solver.STATUS_LABELS[verdict.status],
        "possible_responded": verdict.possible_responded,
        "possible_non_responded": verdict.possible_non_responded,
        "reason": verdict.reason,
    }


def _insert_snapshot(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    version: int,
    result: solver.SolveResult,
    trigger: str,
    trigger_round_no: Optional[int],
    now: str,
) -> None:
    conn.execute(
        """
        INSERT INTO judgment_versions
            (batch_id, version, trigger, trigger_round_no, solution_count, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (batch_id, version, trigger, trigger_round_no, result.solution_count, now),
    )
    for verdict in result.verdicts:
        conn.execute(
            """
            INSERT INTO judgments
                (batch_id, version, meter_id, status,
                 possible_responded, possible_non_responded, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                version,
                verdict.meter_id,
                verdict.status,
                int(verdict.possible_responded),
                int(verdict.possible_non_responded),
                verdict.reason,
            ),
        )
    conn.execute(
        "UPDATE batches SET current_version = ?, updated_at = ? WHERE id = ?",
        (version, now, batch_id),
    )


def _judgments_view(
    conn: sqlite3.Connection, batch: dict[str, Any], version: Optional[int]
) -> dict[str, Any]:
    batch_id = batch["id"]
    if version is None:
        version = batch["current_version"]
    version_row = conn.execute(
        "SELECT * FROM judgment_versions WHERE batch_id = ? AND version = ?",
        (batch_id, version),
    ).fetchone()
    if version_row is None:
        raise NotFoundError(f"判定版本不存在: batch={batch_id} version={version}")

    rows = conn.execute(
        "SELECT * FROM judgments WHERE batch_id = ? AND version = ?",
        (batch_id, version),
    ).fetchall()
    by_meter = {row["meter_id"]: row for row in rows}
    items: list[dict[str, Any]] = []
    counts = {
        solver.RESPONDED: 0,
        solver.NON_RESPONDED: 0,
        solver.PENDING_SINGLE_TEST: 0,
    }
    for meter_id in batch["meter_ids"]:
        row = by_meter.get(meter_id)
        if row is None:  # 理论上不会发生；防御性兜底
            continue
        status = row["status"]
        counts[status] += 1
        items.append(
            {
                "meter_id": meter_id,
                "status": status,
                "status_label": solver.STATUS_LABELS[status],
                "possible_responded": bool(row["possible_responded"]),
                "possible_non_responded": bool(row["possible_non_responded"]),
                "reason": row["reason"],
            }
        )

    return {
        "batch_id": batch_id,
        "version": version,
        "is_current": version == batch["current_version"],
        "trigger": version_row["trigger"],
        "trigger_round_no": version_row["trigger_round_no"],
        "solution_count": version_row["solution_count"],
        "created_at": version_row["created_at"],
        "summary": {
            "responded": counts[solver.RESPONDED],
            "non_responded": counts[solver.NON_RESPONDED],
            "pending_single_test": counts[solver.PENDING_SINGLE_TEST],
        },
        "judgments": items,
    }


def _get_batch_row(conn: sqlite3.Connection, batch_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM batches WHERE id = ?", (batch_id,)
    ).fetchone()


# --------------------------------------------------------------------------- #
# 批次
# --------------------------------------------------------------------------- #


def create_batch(
    name: str,
    meter_ids: Sequence[str],
    *,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """建批：保存表号清单，并生成第 1 版判定（无轮次约束时全部待单测）。"""
    path = db_path or str(config.DB_PATH)
    clean_name = (name or "").strip()[: config.MAX_NAME_LEN]
    meters = normalize_meter_ids(meter_ids, field_name="表号")

    conn = connect(path)
    try:
        batch_id = _new_batch_id()
        now = _now()
        initial = solver.solve(meters, [])  # 无约束：2^m 种情形，全部待单测

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT INTO batches (id, name, meter_ids, created_at, updated_at, current_version)
                VALUES (?, ?, ?, ?, ?, 1)
                """,
                (batch_id, clean_name, json.dumps(meters, ensure_ascii=False), now, now),
            )
            _insert_snapshot(
                conn,
                batch_id=batch_id,
                version=1,
                result=initial,
                trigger="batch_created",
                trigger_round_no=None,
                now=now,
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return get_batch(batch_id, db_path=path)


def list_batches(*, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    path = db_path or str(config.DB_PATH)
    conn = connect(path)
    try:
        rows = conn.execute(
            """
            SELECT b.*,
                   (SELECT COUNT(*) FROM round_reports r WHERE r.batch_id = b.id) AS round_count
            FROM batches b
            ORDER BY b.created_at DESC
            """
        ).fetchall()
        result = []
        for row in rows:
            batch = _batch_dict(row)
            summary_row = conn.execute(
                """
                SELECT status, COUNT(*) AS n FROM judgments
                WHERE batch_id = ? AND version = ?
                GROUP BY status
                """,
                (batch["id"], batch["current_version"]),
            ).fetchall()
            summary = {
                "responded": 0,
                "non_responded": 0,
                "pending_single_test": 0,
            }
            for sr in summary_row:
                summary[sr["status"]] = sr["n"]
            result.append(
                {
                    "id": batch["id"],
                    "name": batch["name"],
                    "meter_count": len(batch["meter_ids"]),
                    "meter_ids": batch["meter_ids"],
                    "round_count": row["round_count"],
                    "current_version": batch["current_version"],
                    "created_at": batch["created_at"],
                    "updated_at": batch["updated_at"],
                    "judgment_summary": summary,
                }
            )
        return result
    finally:
        conn.close()


def get_batch(batch_id: str, *, db_path: Optional[str] = None) -> dict[str, Any]:
    path = db_path or str(config.DB_PATH)
    conn = connect(path)
    try:
        row = _get_batch_row(conn, batch_id)
        if row is None:
            raise NotFoundError(f"批次不存在: {batch_id}")
        batch = _batch_dict(row)
        rounds = [
            _round_dict(r)
            for r in conn.execute(
                "SELECT * FROM round_reports WHERE batch_id = ? ORDER BY round_no",
                (batch_id,),
            ).fetchall()
        ]
        judgments = _judgments_view(conn, batch, None)
        return {
            **batch,
            "round_count": len(rounds),
            "rounds": rounds,
            "judgments": judgments,
        }
    finally:
        conn.close()


def list_rounds(batch_id: str, *, db_path: Optional[str] = None) -> list[dict[str, Any]]:
    path = db_path or str(config.DB_PATH)
    conn = connect(path)
    try:
        if _get_batch_row(conn, batch_id) is None:
            raise NotFoundError(f"批次不存在: {batch_id}")
        return [
            _round_dict(r)
            for r in conn.execute(
                "SELECT * FROM round_reports WHERE batch_id = ? ORDER BY round_no",
                (batch_id,),
            ).fetchall()
        ]
    finally:
        conn.close()


def list_round_history(
    batch_id: str, *, db_path: Optional[str] = None
) -> list[dict[str, Any]]:
    """轮次报告变更流水（补报 added / 换报 replaced / 删除 deleted）。"""
    path = db_path or str(config.DB_PATH)
    conn = connect(path)
    try:
        if _get_batch_row(conn, batch_id) is None:
            raise NotFoundError(f"批次不存在: {batch_id}")
        rows = conn.execute(
            """
            SELECT id, round_no, connected_meter_ids, non_response_count,
                   note, action, version, created_at
              FROM round_report_history
             WHERE batch_id = ?
             ORDER BY id ASC
            """,
            (batch_id,),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "round_no": row["round_no"],
                "connected_meter_ids": json.loads(row["connected_meter_ids"]),
                "non_response_count": row["non_response_count"],
                "note": row["note"],
                "action": row["action"],
                "judgment_version": row["version"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]
    finally:
        conn.close()


def get_judgments(
    batch_id: str,
    version: Optional[int] = None,
    *,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    path = db_path or str(config.DB_PATH)
    conn = connect(path)
    try:
        row = _get_batch_row(conn, batch_id)
        if row is None:
            raise NotFoundError(f"批次不存在: {batch_id}")
        return _judgments_view(conn, _batch_dict(row), version)
    finally:
        conn.close()


def list_judgment_versions(
    batch_id: str, *, db_path: Optional[str] = None
) -> list[dict[str, Any]]:
    path = db_path or str(config.DB_PATH)
    conn = connect(path)
    try:
        row = _get_batch_row(conn, batch_id)
        if row is None:
            raise NotFoundError(f"批次不存在: {batch_id}")
        current = row["current_version"]
        out = []
        for vr in conn.execute(
            """
            SELECT batch_id, version, trigger, trigger_round_no,
                   solution_count, created_at
            FROM judgment_versions WHERE batch_id = ? ORDER BY version ASC
            """,
            (batch_id,),
        ).fetchall():
            out.append(
                {
                    "version": vr["version"],
                    "trigger": vr["trigger"],
                    "trigger_round_no": vr["trigger_round_no"],
                    "solution_count": vr["solution_count"],
                    "created_at": vr["created_at"],
                    "is_current": vr["version"] == current,
                }
            )
        return out
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 轮次提交（补报 / 换报）
# --------------------------------------------------------------------------- #


def submit_round(
    batch_id: str,
    *,
    round_no: int,
    connected_meter_ids: Sequence[str],
    non_response_count: int,
    note: str = "",
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """提交一轮报告：round_no 不存在即补报，已存在即换报。

    成功时报告与新判定版本在同一事务生效；无解或保存失败时整笔退回。
    """
    path = db_path or str(config.DB_PATH)

    for _attempt in range(config.PUBLISH_MAX_ATTEMPTS):
        conn = connect(path)
        try:
            batch_row = _get_batch_row(conn, batch_id)
            if batch_row is None:
                raise NotFoundError(f"批次不存在: {batch_id}")
            batch = _batch_dict(batch_row)

            proposal = validate_round_payload(
                batch["meter_ids"],
                round_no,
                connected_meter_ids,
                non_response_count,
                note,
            )

            rounds = [
                _round_dict(r)
                for r in conn.execute(
                    "SELECT * FROM round_reports WHERE batch_id = ? ORDER BY round_no",
                    (batch_id,),
                ).fetchall()
            ]
            version_seen = batch["current_version"]
            existed = any(r["round_no"] == proposal["round_no"] for r in rounds)
            action = "replaced" if existed else "added"

            # 基于“当前已生效轮次 + 本笔提交”在锁外求解
            merged = [r for r in rounds if r["round_no"] != proposal["round_no"]]
            merged.append(proposal)
            merged.sort(key=lambda r: r["round_no"])
            result = solver.solve(batch["meter_ids"], merged)

            conn.execute("BEGIN IMMEDIATE")
            try:
                guard = conn.execute(
                    "SELECT current_version FROM batches WHERE id = ?", (batch_id,)
                ).fetchone()
                if guard is None:
                    conn.execute("ROLLBACK")
                    raise NotFoundError(f"批次不存在: {batch_id}")
                if guard["current_version"] != version_seen:
                    # 重算期间有别的提交先生效：放弃陈旧结果，下一轮重试
                    conn.execute("ROLLBACK")
                    continue

                if not result.feasible:
                    conn.execute("ROLLBACK")
                    raise InfeasibleSubmission(
                        f"第 {proposal['round_no']} 轮报告与批次 {batch_id} "
                        "其他已生效轮次的计数约束合起来无解",
                        detail={
                            "code": "NO_SOLUTION",
                            "message": (
                                f"第 {proposal['round_no']} 轮（接入 "
                                f"{len(proposal['connected_meter_ids'])} 只、"
                                f"未应答 {proposal['non_response_count']} 台）"
                                "与已生效轮次合起来不存在可行的应答状态组合；"
                                "本笔提交已退回，已生效报告和判定保持不变。"
                            ),
                            "batch_id": batch_id,
                            "round_no": proposal["round_no"],
                            "proposal": proposal,
                            "effective_round_numbers": [
                                r["round_no"] for r in rounds
                            ],
                            "satisfying_assignments": 0,
                        },
                    )

                now = _now()
                connected_json = json.dumps(
                    proposal["connected_meter_ids"], ensure_ascii=False
                )
                if existed:
                    conn.execute(
                        """
                        UPDATE round_reports
                           SET connected_meter_ids = ?,
                               non_response_count = ?,
                               note = ?,
                               updated_at = ?
                         WHERE batch_id = ? AND round_no = ?
                        """,
                        (
                            connected_json,
                            proposal["non_response_count"],
                            proposal["note"],
                            now,
                            batch_id,
                            proposal["round_no"],
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO round_reports
                            (batch_id, round_no, connected_meter_ids,
                             non_response_count, note, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            batch_id,
                            proposal["round_no"],
                            connected_json,
                            proposal["non_response_count"],
                            proposal["note"],
                            now,
                            now,
                        ),
                    )

                new_version = version_seen + 1
                conn.execute(
                    """
                    INSERT INTO round_report_history
                        (batch_id, round_no, connected_meter_ids,
                         non_response_count, note, action, version, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        proposal["round_no"],
                        connected_json,
                        proposal["non_response_count"],
                        proposal["note"],
                        action,
                        new_version,
                        now,
                    ),
                )
                _insert_snapshot(
                    conn,
                    batch_id=batch_id,
                    version=new_version,
                    result=result,
                    trigger="round_submit",
                    trigger_round_no=proposal["round_no"],
                    now=now,
                )
                conn.execute("COMMIT")
            except InfeasibleSubmission:
                raise
            except Exception:
                # 保存失败：整笔事务回滚，沿用已生效的报告与判定
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            return {
                "batch_id": batch_id,
                "action": action,
                "round": proposal,
                "judgment_version": new_version,
                "effective_at": now,
                "solution_count": result.solution_count,
                "summary": solver.summarize(result.verdicts),
                "judgments": [_judgment_item(v) for v in result.verdicts],
            }
        finally:
            conn.close()

    raise PublishConflict("同批并发提交持续冲突，请稍后重试")


# --------------------------------------------------------------------------- #
# 复核重算 / 删除轮次（走同一套原子发布管线）
# --------------------------------------------------------------------------- #


def recompute_batch(
    batch_id: str, *, db_path: Optional[str] = None
) -> dict[str, Any]:
    """按当前全部已生效报告重新求解并发布新判定版本（人工复核入口）。"""
    path = db_path or str(config.DB_PATH)

    for _attempt in range(config.PUBLISH_MAX_ATTEMPTS):
        conn = connect(path)
        try:
            batch_row = _get_batch_row(conn, batch_id)
            if batch_row is None:
                raise NotFoundError(f"批次不存在: {batch_id}")
            batch = _batch_dict(batch_row)
            rounds = [
                _round_dict(r)
                for r in conn.execute(
                    "SELECT * FROM round_reports WHERE batch_id = ? ORDER BY round_no",
                    (batch_id,),
                ).fetchall()
            ]
            version_seen = batch["current_version"]
            result = solver.solve(batch["meter_ids"], rounds)

            conn.execute("BEGIN IMMEDIATE")
            try:
                guard = conn.execute(
                    "SELECT current_version FROM batches WHERE id = ?", (batch_id,)
                ).fetchone()
                if guard is None:
                    conn.execute("ROLLBACK")
                    raise NotFoundError(f"批次不存在: {batch_id}")
                if guard["current_version"] != version_seen:
                    conn.execute("ROLLBACK")
                    continue
                if not result.feasible:
                    conn.execute("ROLLBACK")
                    raise InfeasibleSubmission(
                        f"批次 {batch_id} 当前已生效轮次无解，无法重算",
                        detail={
                            "code": "NO_SOLUTION",
                            "message": "当前已生效报告合起来无解，重算未发布新判定。",
                            "batch_id": batch_id,
                        },
                    )
                now = _now()
                new_version = version_seen + 1
                _insert_snapshot(
                    conn,
                    batch_id=batch_id,
                    version=new_version,
                    result=result,
                    trigger="recompute",
                    trigger_round_no=None,
                    now=now,
                )
                conn.execute("COMMIT")
            except InfeasibleSubmission:
                raise
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            return {
                "batch_id": batch_id,
                "action": "recomputed",
                "round_count": len(rounds),
                "judgment_version": new_version,
                "effective_at": now,
                "solution_count": result.solution_count,
                "summary": solver.summarize(result.verdicts),
                "judgments": [_judgment_item(v) for v in result.verdicts],
            }
        finally:
            conn.close()

    raise PublishConflict("同批并发提交持续冲突，请稍后重试")


def delete_round(
    batch_id: str, round_no: int, *, db_path: Optional[str] = None
) -> dict[str, Any]:
    """删除一轮报告并重算判定（同样原子生效 / 失败退回）。"""
    path = db_path or str(config.DB_PATH)
    if isinstance(round_no, bool) or not isinstance(round_no, int) or round_no < 1:
        raise RequestValidationError("round_no 必须是正整数")

    for _attempt in range(config.PUBLISH_MAX_ATTEMPTS):
        conn = connect(path)
        try:
            batch_row = _get_batch_row(conn, batch_id)
            if batch_row is None:
                raise NotFoundError(f"批次不存在: {batch_id}")
            batch = _batch_dict(batch_row)
            target_row = conn.execute(
                "SELECT * FROM round_reports WHERE batch_id = ? AND round_no = ?",
                (batch_id, round_no),
            ).fetchone()
            if target_row is None:
                raise NotFoundError(f"第 {round_no} 轮报告不存在")
            target = _round_dict(target_row)

            rounds = [
                _round_dict(r)
                for r in conn.execute(
                    "SELECT * FROM round_reports WHERE batch_id = ? ORDER BY round_no",
                    (batch_id,),
                ).fetchall()
            ]
            version_seen = batch["current_version"]
            merged = [r for r in rounds if r["round_no"] != round_no]
            result = solver.solve(batch["meter_ids"], merged)

            conn.execute("BEGIN IMMEDIATE")
            try:
                guard = conn.execute(
                    "SELECT current_version FROM batches WHERE id = ?", (batch_id,)
                ).fetchone()
                if guard is None:
                    conn.execute("ROLLBACK")
                    raise NotFoundError(f"批次不存在: {batch_id}")
                if guard["current_version"] != version_seen:
                    conn.execute("ROLLBACK")
                    continue
                if not result.feasible:
                    conn.execute("ROLLBACK")
                    raise InfeasibleSubmission(
                        f"删除第 {round_no} 轮后约束无解（不应发生）",
                        detail={"code": "NO_SOLUTION", "batch_id": batch_id},
                    )
                now = _now()
                new_version = version_seen + 1
                conn.execute(
                    """
                    INSERT INTO round_report_history
                        (batch_id, round_no, connected_meter_ids,
                         non_response_count, note, action, version, created_at)
                    VALUES (?, ?, ?, ?, ?, 'deleted', ?, ?)
                    """,
                    (
                        batch_id,
                        round_no,
                        json.dumps(target["connected_meter_ids"], ensure_ascii=False),
                        target["non_response_count"],
                        target["note"],
                        new_version,
                        now,
                    ),
                )
                conn.execute(
                    "DELETE FROM round_reports WHERE batch_id = ? AND round_no = ?",
                    (batch_id, round_no),
                )
                _insert_snapshot(
                    conn,
                    batch_id=batch_id,
                    version=new_version,
                    result=result,
                    trigger="round_delete",
                    trigger_round_no=round_no,
                    now=now,
                )
                conn.execute("COMMIT")
            except InfeasibleSubmission:
                raise
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

            return {
                "batch_id": batch_id,
                "action": "deleted",
                "round_no": round_no,
                "judgment_version": new_version,
                "effective_at": now,
                "solution_count": result.solution_count,
                "summary": solver.summarize(result.verdicts),
                "judgments": [_judgment_item(v) for v in result.verdicts],
            }
        finally:
            conn.close()

    raise PublishConflict("同批并发提交持续冲突，请稍后重试")


# --------------------------------------------------------------------------- #
# 整批互证核查（leave-one-out 轮次计数独立性）
# --------------------------------------------------------------------------- #


def _new_cross_check_id() -> str:
    return "cc_" + uuid.uuid4().hex[:16]


def _now_precise() -> str:
    """核查记录时间戳用微秒精度，保证同一秒内多次核查也能按时间排序。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def reconstruct_rounds_at_version(
    conn: sqlite3.Connection, batch_id: str, version: int
) -> tuple[sqlite3.Row, list[dict[str, Any]]]:
    """按判定版号还原该版生效的全部轮次报告。

    判定快照只保存每只表的判定，不保存轮次；轮次的完整载荷都在
    ``round_report_history`` 流水里，且每条流水带有它所发布的判定版本号。
    因此重放 ``version <= V`` 的流水（按自增 id 顺序）：

    * ``added`` / ``replaced`` -> 以该载荷 upsert 对应轮号；
    * ``deleted`` -> 移除该轮号。

    重算（recompute）只发布新版本、不改变轮次，自然不产生流水。
    v1（建批）时没有任何 ``version <= 1`` 的流水，还原为空轮次。
    """
    version_row = conn.execute(
        "SELECT * FROM judgment_versions WHERE batch_id = ? AND version = ?",
        (batch_id, version),
    ).fetchone()
    if version_row is None:
        raise NotFoundError(
            f"判定版本不存在: batch={batch_id} version={version}"
        )

    history_rows = conn.execute(
        """
        SELECT round_no, connected_meter_ids, non_response_count, note, action
          FROM round_report_history
         WHERE batch_id = ? AND version <= ?
         ORDER BY id ASC
        """,
        (batch_id, version),
    ).fetchall()

    restored: dict[int, dict[str, Any]] = {}
    for hist in history_rows:
        round_no = hist["round_no"]
        if hist["action"] == "deleted":
            restored.pop(round_no, None)
        else:
            restored[round_no] = {
                "round_no": round_no,
                "connected_meter_ids": json.loads(hist["connected_meter_ids"]),
                "non_response_count": hist["non_response_count"],
                "note": hist["note"] or "",
            }
    rounds = [restored[round_no] for round_no in sorted(restored)]
    return version_row, rounds


def _cross_check_meta(row: sqlite3.Row, current_version: int) -> dict[str, Any]:
    return {
        "check_id": row["id"],
        "based_version": row["based_version"],
        "based_version_is_current": row["based_version"] == current_version,
        "based_version_created_at": row["based_version_created_at"],
        "engine": row["engine"],
        "meter_count": row["meter_count"],
        "round_count": row["round_count"],
        "feasible_solution_count": row["feasible_solution_count"],
        "mutual_verified_count": row["passed_round_count"],
        "needs_base_sheet_count": row["needs_check_round_count"],
        "status": row["status"],
        "error": row["error"],
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
    }


def create_cross_check(
    batch_id: str,
    version: Optional[int] = None,
    *,
    db_path: Optional[str] = None,
) -> dict[str, Any]:
    """对整批做一次互证核查并把整份结果按所据版号保存。

    * ``version`` 省略时，以**核查开始瞬间** ``batches.current_version``
      指向的生效版为准（开始后同批补报/换报/删报仍可生效，不影响本次
      已冻结的还原报告与保存的所据版号）；
    * 指定 ``version`` 时按该历史版还原报告；
    * 核查计算在事务/写锁之外完成，复用一次共享位掩码枚举
      （``crosscheck.cross_verify``），不逐轮全枚举；
    * 结果文档整份写入 ``cross_checks``（只追加新记录，不覆盖旧记录）；
      计算或保存失败时不产生新记录，原有核查记录原样保留。
    """
    path = db_path or str(config.DB_PATH)
    if version is not None and (
        isinstance(version, bool) or not isinstance(version, int) or version < 1
    ):
        raise RequestValidationError("version 必须是正整数")

    # 1) 核查开始：读取批次与生效版指针，确定所据版并还原该版轮次。
    #    只读连接在读到还原结果后立即关闭，CPU 核查期间不持有任何锁。
    conn = connect(path)
    try:
        batch_row = _get_batch_row(conn, batch_id)
        if batch_row is None:
            raise NotFoundError(f"批次不存在: {batch_id}")
        batch = _batch_dict(batch_row)
        start_version = batch["current_version"]
        based_version = int(version) if version is not None else start_version
        version_row, rounds = reconstruct_rounds_at_version(
            conn, batch_id, based_version
        )
    finally:
        conn.close()

    started_at = _now_precise()

    # 2) 复用求解工作的单次共享枚举完成全部轮的 leave-one-out 分析。
    #    此处不触碰数据库；核查期间同批轮次的补报/换报/删报可正常提交。
    result = crosscheck.cross_verify(batch["meter_ids"], rounds)

    finished_at = _now_precise()
    check_id = _new_cross_check_id()

    document: dict[str, Any] = {
        "check_id": check_id,
        "batch_id": batch_id,
        "batch_name": batch["name"],
        "based_version": based_version,
        "version_source": (
            "requested" if version is not None else "current_at_check_start"
        ),
        "requested_version": int(version) if version is not None else None,
        "start_current_version": start_version,
        "based_version_is_current_at_start": based_version == start_version,
        "based_version_trigger": version_row["trigger"],
        "based_version_trigger_round_no": version_row["trigger_round_no"],
        "based_version_created_at": version_row["created_at"],
        "stored_solution_count": version_row["solution_count"],
        "reconstruction_matches_snapshot": (
            result.feasible_solution_count == version_row["solution_count"]
        ),
        "check_started_at": started_at,
        "check_finished_at": finished_at,
        "engine": result.engine,
        "meter_ids": result.meter_ids,
        "meter_count": len(result.meter_ids),
        "round_count": len(result.rounds),
        "states_scanned": result.states_scanned,
        "feasible_solution_count": result.feasible_solution_count,
        "elapsed_ms": result.elapsed_ms,
        "summary": result.summary(),
        "passed_round_numbers": result.passed_round_numbers,
        "needs_base_sheet_round_numbers": result.needs_check_round_numbers,
        "rounds": [item.to_dict() for item in result.rounds],
        "saved_at": finished_at,
    }
    result_json = json.dumps(document, ensure_ascii=False)

    # 3) 整份结果作为一行追加保存；任何失败都回滚，旧核查记录不受影响。
    conn = connect(path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                INSERT INTO cross_checks
                    (id, batch_id, based_version, based_version_created_at, engine,
                     meter_count, round_count, feasible_solution_count,
                     passed_round_count, needs_check_round_count,
                     result_json, status, error, created_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed', '', ?, ?)
                """,
                (
                    check_id,
                    batch_id,
                    based_version,
                    version_row["created_at"],
                    result.engine,
                    len(result.meter_ids),
                    len(result.rounds),
                    result.feasible_solution_count,
                    len(result.passed_round_numbers),
                    len(result.needs_check_round_numbers),
                    result_json,
                    started_at,
                    finished_at,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return get_cross_check(batch_id, check_id, db_path=path)


def list_cross_checks(
    batch_id: str, *, db_path: Optional[str] = None
) -> dict[str, Any]:
    """列出本批全部核查记录（元数据，不含整份结果），按保存时间倒序。"""
    path = db_path or str(config.DB_PATH)
    conn = connect(path)
    try:
        batch_row = _get_batch_row(conn, batch_id)
        if batch_row is None:
            raise NotFoundError(f"批次不存在: {batch_id}")
        current_version = batch_row["current_version"]
        rows = conn.execute(
            "SELECT * FROM cross_checks WHERE batch_id = ? ORDER BY rowid DESC",
            (batch_id,),
        ).fetchall()
        return {
            "batch_id": batch_id,
            "current_version": current_version,
            "records": [_cross_check_meta(row, current_version) for row in rows],
        }
    finally:
        conn.close()


def get_cross_check(
    batch_id: str, check_id: str, *, db_path: Optional[str] = None
) -> dict[str, Any]:
    """按核查记录 id 取回整份核查结果。"""
    path = db_path or str(config.DB_PATH)
    conn = connect(path)
    try:
        if _get_batch_row(conn, batch_id) is None:
            raise NotFoundError(f"批次不存在: {batch_id}")
        row = conn.execute(
            "SELECT result_json FROM cross_checks WHERE batch_id = ? AND id = ?",
            (batch_id, check_id),
        ).fetchone()
        if row is None:
            raise CrossCheckNotFound(
                f"整批核查记录不存在: batch={batch_id} check_id={check_id}",
                detail={
                    "code": "CROSS_CHECK_NOT_FOUND",
                    "message": f"整批核查记录不存在: {check_id}",
                    "batch_id": batch_id,
                    "check_id": check_id,
                },
            )
        return json.loads(row["result_json"])
    finally:
        conn.close()


def get_cross_check_for_version(
    batch_id: str, version: int, *, db_path: Optional[str] = None
) -> dict[str, Any]:
    """按所据判定版号回查该版最新一份整批核查结果。

    版号本身不存在 -> 404 NOT_FOUND；版号存在但从未核查 ->
    404 CROSS_CHECK_NOT_FOUND，并在消息中明示该如何发起核查。
    """
    path = db_path or str(config.DB_PATH)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise RequestValidationError("version 必须是正整数")

    conn = connect(path)
    try:
        batch_row = _get_batch_row(conn, batch_id)
        if batch_row is None:
            raise NotFoundError(f"批次不存在: {batch_id}")
        current_version = batch_row["current_version"]

        version_row = conn.execute(
            "SELECT version, trigger FROM judgment_versions "
            "WHERE batch_id = ? AND version = ?",
            (batch_id, version),
        ).fetchone()
        if version_row is None:
            raise NotFoundError(
                f"判定版本不存在: batch={batch_id} version={version}"
            )

        row = conn.execute(
            """
            SELECT result_json FROM cross_checks
             WHERE batch_id = ? AND based_version = ? AND status = 'completed'
             ORDER BY rowid DESC LIMIT 1
            """,
            (batch_id, version),
        ).fetchone()
        if row is None:
            if version == current_version:
                message = (
                    f"批次 {batch_id} 当前生效判定版为 v{current_version}，"
                    "该版尚未做整批互证核查。请调用 "
                    f"POST /api/batches/{batch_id}/cross-checks（省略 version "
                    f"即核查生效版 v{current_version}）；已核查的旧版可通过 "
                    f"GET /api/batches/{batch_id}/cross-checks 查看记录。"
                )
            else:
                message = (
                    f"判定版 v{version}（触发={version_row['trigger']}）"
                    "尚未保存整批互证核查结果。可调用 "
                    f"POST /api/batches/{batch_id}/cross-checks "
                    f'并指定 {{"version": {version}}} 对该版还原报告并核查，'
                    f"或先用 GET /api/batches/{batch_id}/cross-checks 查看已核查版本。"
                )
            raise CrossCheckNotFound(
                message,
                detail={
                    "code": "CROSS_CHECK_NOT_FOUND",
                    "message": message,
                    "batch_id": batch_id,
                    "version": version,
                    "current_version": current_version,
                    "checked": False,
                    "hint": (
                        f"POST /api/batches/{batch_id}/cross-checks"
                        + ("" if version == current_version else f' with {{"version": {version}}}')
                    ),
                },
            )
        return json.loads(row["result_json"])
    finally:
        conn.close()


def get_current_cross_check(
    batch_id: str, *, db_path: Optional[str] = None
) -> dict[str, Any]:
    """查现行生效版的核查结果；现行版尚未核查时抛 CrossCheckNotFound（明示）。"""
    path = db_path or str(config.DB_PATH)
    conn = connect(path)
    try:
        batch_row = _get_batch_row(conn, batch_id)
        if batch_row is None:
            raise NotFoundError(f"批次不存在: {batch_id}")
        current_version = batch_row["current_version"]
    finally:
        conn.close()
    return get_cross_check_for_version(batch_id, current_version, db_path=path)
