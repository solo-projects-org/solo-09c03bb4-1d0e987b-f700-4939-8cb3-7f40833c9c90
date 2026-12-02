#!/usr/bin/env python3
"""服务层自测（不依赖 HTTP / FastAPI，仅标准库 + app 包）。

覆盖：
  1. 求解器演绎规则与无解判定；
  2. 无解提交整笔退回，已生效报告/判定不变；
  3. 保存失败（judgments 插入被触发器中止）时事务回滚，旧数据沿用；
  4. 确定性并发交错：A 在锁外重算期间，B 的别轮换报先提交生效，
     查询取最近版本；A 重试后基于最新报告发布一致判定。

运行：python3 tests/service_check.py
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db as dbmod  # noqa: E402
from app import service, solver  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {extra}")


def fresh_db() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="meter-service-test-"))
    path = tmp / "test.db"
    service.init_db(path)
    return path


def status_map(view: dict) -> dict[str, str]:
    return {item["meter_id"]: item["status"] for item in view["judgments"]}


# --------------------------------------------------------------------------- #
# 1. 求解器规则
# --------------------------------------------------------------------------- #


def test_solver_rules() -> None:
    print("\n[1] 求解器演绎规则")
    meters = ["M1", "M2", "M3"]

    r = solver.solve(
        meters,
        [{"round_no": 1, "connected_meter_ids": ["M1", "M2"], "non_response_count": 1}],
    )
    # 约束只覆盖 M1/M2（恰 1 台未应答，2 种选择），未接入的 M3 自由（2 种）-> 4 个情形
    check("一轮 [M1,M2] 计数1：可行且共 4 个情形",
          r.feasible and r.solution_count == 4, f"count={r.solution_count}")
    check("M1/M2 状态随情形变化 -> 待单测",
          {v.meter_id: v.status for v in r.verdicts}["M1"] == solver.PENDING_SINGLE_TEST)
    check("未接入的 M3 -> 待单测",
          {v.meter_id: v.status for v in r.verdicts}["M3"] == solver.PENDING_SINGLE_TEST)

    r2 = solver.solve(
        meters,
        [
            {"round_no": 1, "connected_meter_ids": ["M1", "M2", "M3"], "non_response_count": 1},
            {"round_no": 2, "connected_meter_ids": ["M1"], "non_response_count": 0},
        ],
    )
    sm = {v.meter_id: v.status for v in r2.verdicts}
    check("R2=[M1]k0 确认 M1 应答", sm["M1"] == solver.RESPONDED, str(sm))
    check("R1 反推坏表在 M2/M3 之间 -> 均待单测",
          sm["M2"] == solver.PENDING_SINGLE_TEST and sm["M3"] == solver.PENDING_SINGLE_TEST,
          str(sm))

    r3 = solver.solve(
        meters,
        [
            {"round_no": 1, "connected_meter_ids": ["M1", "M2", "M3"], "non_response_count": 1},
            {"round_no": 2, "connected_meter_ids": ["M1"], "non_response_count": 0},
            {"round_no": 3, "connected_meter_ids": ["M2"], "non_response_count": 1},
        ],
    )
    sm3 = {v.meter_id: v.status for v in r3.verdicts}
    check("补 R3=[M2]k1 后全部落定",
          sm3 == {"M1": solver.RESPONDED, "M2": solver.NON_RESPONDED, "M3": solver.RESPONDED},
          str(sm3))

    bad = solver.solve(
        meters,
        [
            {"round_no": 1, "connected_meter_ids": ["M1"], "non_response_count": 1},
            {"round_no": 2, "connected_meter_ids": ["M1"], "non_response_count": 0},
        ],
    )
    check("同一表既要求未应答又要求应答 -> 无解",
          (not bad.feasible) and bad.solution_count == 0)


# --------------------------------------------------------------------------- #
# 2. 无解提交退回
# --------------------------------------------------------------------------- #


def test_infeasible_rollback() -> None:
    print("\n[2] 无解提交整笔退回（服务层）")
    path = fresh_db()
    batch = service.create_batch("无解退回批", ["M1", "M2", "M3", "M4", "M5"], db_path=str(path))
    bid = batch["id"]

    r1 = service.submit_round(
        bid, round_no=1, connected_meter_ids=["M1", "M2", "M3"],
        non_response_count=1, db_path=str(path),
    )
    check("R1 补报生效，版本 v2", r1["judgment_version"] == 2)

    r2 = service.submit_round(
        bid, round_no=2, connected_meter_ids=["M1"],
        non_response_count=0, db_path=str(path),
    )
    check("R2 补报生效，版本 v3，M1 应答",
          r2["judgment_version"] == 3 and status_map(r2)["M1"] == "responded")

    before = service.get_judgments(bid, db_path=str(path))
    rounds_before = service.list_rounds(bid, db_path=str(path))

    raised = False
    try:
        service.submit_round(
            bid, round_no=3, connected_meter_ids=["M1", "M2"],
            non_response_count=2, note="矛盾", db_path=str(path),
        )
    except service.InfeasibleSubmission as exc:
        raised = True
        check("抛出 InfeasibleSubmission 且错误码 NO_SOLUTION",
              exc.detail.get("code") == "NO_SOLUTION", str(exc.detail))
    check("矛盾提交被拒绝", raised)

    after = service.get_judgments(bid, db_path=str(path))
    rounds_after = service.list_rounds(bid, db_path=str(path))
    check("判定版本仍为 v3", after["version"] == 3 and before["version"] == 3)
    check("判定内容原样沿用", status_map(after) == status_map(before))
    check("轮次仍为 [1,2]，第 3 轮未写入",
          [r["round_no"] for r in rounds_after] == [1, 2])
    check("已生效轮次内容不变", rounds_after == rounds_before)

    conn = dbmod.connect(path)
    hist = conn.execute("SELECT COUNT(*) AS n FROM round_report_history").fetchone()["n"]
    conn.close()
    check("历史表只有两笔成功提交", hist == 2, f"history={hist}")


# --------------------------------------------------------------------------- #
# 3. 保存失败退回
# --------------------------------------------------------------------------- #


def test_save_failure_rollback() -> None:
    print("\n[3] 保存失败时事务回滚，沿用已生效数据")
    path = fresh_db()
    batch = service.create_batch("保存失败批", ["A", "B"], db_path=str(path))
    bid = batch["id"]
    service.submit_round(
        bid, round_no=1, connected_meter_ids=["A"],
        non_response_count=0, db_path=str(path),
    )

    # 用触发器让 judgments 的插入必然失败，模拟“保存失败”
    conn = dbmod.connect(path)
    conn.execute(
        """
        CREATE TRIGGER fail_judgment_insert
        BEFORE INSERT ON judgments
        BEGIN
            SELECT RAISE(ABORT, 'simulated save failure');
        END;
        """
    )
    conn.close()

    before = service.get_judgments(bid, db_path=str(path))
    raised = None
    try:
        service.submit_round(
            bid, round_no=2, connected_meter_ids=["B"],
            non_response_count=1, db_path=str(path),
        )
    except sqlite3.Error as exc:
        raised = exc
    check("保存失败以 sqlite3.Error 向上抛出",
          isinstance(raised, sqlite3.Error) and "simulated save failure" in str(raised),
          repr(raised))

    rounds = service.list_rounds(bid, db_path=str(path))
    check("失败笔次的报告已随事务回滚（只剩 R1）",
          [r["round_no"] for r in rounds] == [1], str([r["round_no"] for r in rounds]))

    after = service.get_judgments(bid, db_path=str(path))
    check("判定指针仍停在 v2", after["version"] == 2, f"version={after['version']}")
    check("旧判定仍可查询且内容不变", status_map(after) == status_map(before) == {
        "A": "responded", "B": "pending_single_test"
    }, str(status_map(after)))

    conn = dbmod.connect(path)
    hist_n = conn.execute("SELECT COUNT(*) AS n FROM round_report_history").fetchone()["n"]
    ver_n = conn.execute("SELECT COUNT(*) AS n FROM judgment_versions").fetchone()["n"]
    conn.close()
    check("历史/版本表没有失败提交的痕迹", hist_n == 1 and ver_n == 2,
          f"history={hist_n} versions={ver_n}")


# --------------------------------------------------------------------------- #
# 4. 确定性并发交错
# --------------------------------------------------------------------------- #


def test_concurrent_interleave() -> None:
    print("\n[4] 重算期间同批别轮先完成换报，查询取最近生效判定")
    path = fresh_db()
    meters = [f"C{i}" for i in range(1, 9)]
    batch = service.create_batch("并发交错批", meters, db_path=str(path))
    bid = batch["id"]

    real_solve = solver.solve
    gate = {"delayed": False}
    a_in_recompute = threading.Event()
    release_a = threading.Event()

    def slow_solve(meter_ids, rounds):  # noqa: ANN001
        rnos = [r.get("round_no") for r in rounds]
        if 1 in rnos and not gate["delayed"]:
            gate["delayed"] = True
            a_in_recompute.set()
            release_a.wait(timeout=15)  # 模拟 A 的重算耗时
        return real_solve(meter_ids, rounds)

    # service 通过模块属性 solver.solve 调用，打补丁即可插入重算窗口
    solver.solve = slow_solve  # type: ignore[assignment]

    outcome: dict[str, dict] = {}

    def thread_a() -> None:
        try:
            outcome["A"] = service.submit_round(
                bid, round_no=1, connected_meter_ids=["C1", "C2"],
                non_response_count=1, db_path=str(path),
            )
        except Exception as exc:  # noqa: BLE001
            outcome["A_error"] = repr(exc)

    def thread_b() -> None:
        try:
            outcome["B"] = service.submit_round(
                bid, round_no=2, connected_meter_ids=["C3", "C4"],
                non_response_count=1, db_path=str(path),
            )
        except Exception as exc:  # noqa: BLE001
            outcome["B_error"] = repr(exc)

    ta = threading.Thread(target=thread_a, name="A-round1")
    tb = threading.Thread(target=thread_b, name="B-round2")
    ta.start()

    check("A 已进入锁外重算", a_in_recompute.wait(5))
    tb.start()
    tb.join(timeout=30)
    check("B 在 A 重算期间先完成提交",
          not tb.is_alive() and "B" in outcome and "B_error" not in outcome,
          str(outcome))
    check("此时 A 仍在重算中、尚未发布", ta.is_alive())

    view_during = service.get_judgments(bid, db_path=str(path))
    check("重算期间查询直接取最近生效判定 v2（B 发布）",
          view_during["version"] == 2, f"version={view_during['version']}")
    check("v2 已包含 B 的约束结果（C3/C4 待单测）",
          status_map(view_during).get("C3") == "pending_single_test")

    release_a.set()
    ta.join(timeout=30)
    solver.solve = real_solve  # 还原

    check("A 重试后最终完成且无异常",
          not ta.is_alive() and "A" in outcome and "A_error" not in outcome, str(outcome))
    check("A 基于最新状态发布 v3",
          outcome.get("A", {}).get("judgment_version") == 3, str(outcome.get("A")))

    final_view = service.get_judgments(bid, db_path=str(path))
    final_rounds = service.list_rounds(bid, db_path=str(path))
    expected = real_solve(meters, final_rounds)
    check("最终判定与两轮报告的独立求解完全一致",
          status_map(final_view) == {v.meter_id: v.status for v in expected.verdicts},
          f"{status_map(final_view)} vs "
          f"{ {v.meter_id: v.status for v in expected.verdicts} }")
    check("两轮报告均已生效", sorted(r["round_no"] for r in final_rounds) == [1, 2])
    versions = service.list_judgment_versions(bid, db_path=str(path))
    check("版本链为 v1(建批)/v2(B)/v3(A)",
          [v["version"] for v in versions] == [1, 2, 3], str(versions))


def main() -> int:
    test_solver_rules()
    test_infeasible_rollback()
    test_save_failure_rollback()
    test_concurrent_interleave()
    print(f"\n===== service_check 结果: PASS={PASS} FAIL={FAIL} =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
