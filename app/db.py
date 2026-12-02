"""SQLite 连接与 schema。

* 使用 ``isolation_level=None``（autocommit），事务由 service 显式
  ``BEGIN IMMEDIATE / COMMIT / ROLLBACK`` 控制，保证“报告 + 判定”
  在同一个事务里一起生效或一起退回。
* 开启 WAL 与 busy_timeout：重算在事务外完成时，其他批次/同批轮次的
  短写事务仍可提交；读查询始终读到最近一次已提交的判定版本。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    meter_ids TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    current_version INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS round_reports (
    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    round_no INTEGER NOT NULL CHECK (round_no >= 1),
    connected_meter_ids TEXT NOT NULL,
    non_response_count INTEGER NOT NULL CHECK (non_response_count >= 0),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, round_no)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS round_report_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    round_no INTEGER NOT NULL,
    connected_meter_ids TEXT NOT NULL,
    non_response_count INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL CHECK (action IN ('added', 'replaced', 'deleted')),
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_round_history_batch
    ON round_report_history(batch_id, id);

CREATE TABLE IF NOT EXISTS judgment_versions (
    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version >= 1),
    trigger TEXT NOT NULL,
    trigger_round_no INTEGER,
    solution_count INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, version)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS judgments (
    batch_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    meter_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('responded', 'non_responded', 'pending_single_test')
    ),
    possible_responded INTEGER NOT NULL,
    possible_non_responded INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (batch_id, version, meter_id),
    FOREIGN KEY (batch_id, version)
        REFERENCES judgment_versions(batch_id, version) ON DELETE CASCADE
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_judgments_batch_version
    ON judgments(batch_id, version);

-- 整批互证核查记录：每次 POST /cross-checks 生成一行，核查结果整份
-- （result_json，含所据版号还原出的全部轮次与逐轮取值集合）不可变保存；
-- 同一版号可多次核查，取回时取该版最新一条；核查失败不写入，旧记录保留。
CREATE TABLE IF NOT EXISTS cross_checks (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    based_version INTEGER NOT NULL CHECK (based_version >= 1),
    based_version_created_at TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT 'shared_mask_sweep_leave_one_out_v2',
    meter_count INTEGER NOT NULL,
    round_count INTEGER NOT NULL,
    feasible_solution_count INTEGER NOT NULL DEFAULT 0,
    passed_round_count INTEGER NOT NULL DEFAULT 0,
    needs_check_round_count INTEGER NOT NULL DEFAULT 0,
    result_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'completed' CHECK (status IN ('completed', 'failed')),
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_cross_checks_batch_version
    ON cross_checks(batch_id, based_version, created_at);
"""


def connect(db_path: Optional[Path | str] = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        isolation_level=None,  # 显式事务
        timeout=10.0,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 8000")
    return conn


def init_db(db_path: Optional[Path | str] = None) -> None:
    """建表（幂等）。应用启动与测试夹具都会调用。"""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
