#!/usr/bin/env python3
"""整批互证核查（cross-check）服务层自测（仅标准库 + app 包）。

覆盖：
  1. 核查引擎与“逐轮独立全枚举”朴素参考实现的随机对拍（含全局无解情形）；
  2. 5 表演绎剧本各判定版的 leave-one-out 取值集合与互证/需查分类；
  3. 按判定版号用流水重放还原报告（v1/v2/v3/v5/v7），且引擎重算的
     全可行状态数与该版 judgment_versions.solution_count 一致；
  4. 核查记录整份保存、列表、按 id / 按版号回查、现行版未核查明示；
  5. 核查进行中同批换报先生效：核查仍按开始时版本冻结保存，旧版可回查，
     现行版因换报前进到新版而提示尚未核查；
  6. 保存失败（cross_checks 插入被触发器中止）时旧核查记录原样保留；
  7. 20 表 / 120 轮规模的性能与不变量（单次共享枚举，不逐轮全枚举）。

运行：python3 tests/crosscheck_check.py
"""

from __future__ import annotations

import json
import random
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import crosscheck, db as dbmod, service  # noqa: E402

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
    tmp = Path(tempfile.mkdtemp(prefix="meter-crosscheck-test-"))
    path = tmp / "test.db"
    service.init_db(path)
    return path


# --------------------------------------------------------------------------- #
# 独立参考实现：对每一轮单独枚举“其余轮”的全部状态（直接对应需求定义）
# --------------------------------------------------------------------------- #


def brute_leave_one_out(meter_ids, rounds):
    m = len(meter_ids)
    index = {mid: i for i, mid in enumerate(meter_ids)}
    constraints = []
    for report in rounds:
        mask = 0
        for mid in report["connected_meter_ids"]:
            mask |= 1 << index[mid]
        constraints.append(
            (int(report["round_no"]), mask, int(report["non_response_count"]))
        )
    oracle = []
    for k, (round_no, connected_mask, expected) in enumerate(constraints):
        values: set[int] = set()
        state_count = 0
        for state in range(1 << m):
            ok = True
            for j, (_rno, other_mask, other_count) in enumerate(constraints):
                if j == k:
                    continue
                if (state & other_mask).bit_count() != other_count:
                    ok = False
                    break
            if ok:
                state_count += 1
                values.add((state & connected_mask).bit_count())
        oracle.append(
            {
                "round_no": round_no,
                "reported": expected,
                "possible": sorted(values),
                "state_count": state_count,
                "verified": values == {expected},
            }
        )
    return oracle


# --------------------------------------------------------------------------- #
# 1. 引擎随机对拍
# --------------------------------------------------------------------------- #


def test_engine_vs_brute_force() -> None:
    print("\n[1] 共享扫描引擎 vs 逐轮独立全枚举（随机对拍 40 例）")
    rnd = random.Random(20261202)
    for trial in range(40):
        m = rnd.randint(1, 5)
        meters = [f"M{i}" for i in range(m)]
        n = rnd.randint(0, 7)
        # 一半用例由同一个隐藏真实状态生成（全批可行），另一半随机计数
        consistent = trial % 2 == 0
        hidden = rnd.getrandbits(m)
        rounds = []
        for no in range(1, n + 1):
            c = rnd.randint(0, m)
            bits = rnd.sample(range(m), c)
            mask = 0
            for b in bits:
                mask |= 1 << b
            if consistent:
                count = (hidden & mask).bit_count()
            else:
                count = rnd.randint(0, c)
            rounds.append(
                {
                    "round_no": no,
                    "connected_meter_ids": [meters[b] for b in bits],
                    "non_response_count": count,
                }
            )

        result = crosscheck.cross_verify(meters, rounds)
        oracle = brute_leave_one_out(meters, rounds)

        check(f"trial{trial} m={m} n={n} 轮数一致",
              len(result.rounds) == n)
        for got, exp in zip(result.rounds, oracle):
            check(
                f"trial{trial} R{got.round_no} 取值集合一致 {exp['possible']}",
                got.possible_non_response_counts == exp["possible"],
                f"got={got.possible_non_response_counts} exp={exp['possible']}",
            )
            check(
                f"trial{trial} R{got.round_no} 状态数一致 {exp['state_count']}",
                got.leave_one_out_state_count == exp["state_count"],
                f"got={got.leave_one_out_state_count} exp={exp['state_count']}",
            )
            expected_status = (
                crosscheck.MUTUAL_VERIFIED if exp["verified"]
                else crosscheck.NEEDS_BASE_SHEET
            )
            check(
                f"trial{trial} R{got.round_no} 分类一致={expected_status}",
                got.status == expected_status,
                f"got={got.status}",
            )
        check(
            f"trial{trial} 扫描状态数=2^m",
            result.states_scanned == (1 << m),
        )


# --------------------------------------------------------------------------- #
# 2/3. 5 表剧本：演绎版的核查结果与按版还原
# --------------------------------------------------------------------------- #

METERS5 = ["DDB-001", "DDB-002", "DDB-003", "DDB-004", "DDB-005"]


def _build_demo_batch(path: Path) -> str:
    batch = service.create_batch("核查剧本批", METERS5, db_path=str(path))
    bid = batch["id"]
    service.submit_round(
        bid, round_no=1,
        connected_meter_ids=METERS5[:3], non_response_count=1,
        note="R1", db_path=str(path),
    )
    service.submit_round(
        bid, round_no=2,
        connected_meter_ids=METERS5[:2], non_response_count=1,
        note="R2补报", db_path=str(path),
    )
    service.submit_round(
        bid, round_no=2,
        connected_meter_ids=["DDB-001"], non_response_count=0,
        note="R2换报", db_path=str(path),
    )
    service.submit_round(
        bid, round_no=3,
        connected_meter_ids=["DDB-002"], non_response_count=1,
        note="R3", db_path=str(path),
    )
    return bid


def _round_by_no(doc: dict, no: int) -> dict:
    return next(r for r in doc["rounds"] if r["round_no"] == no)


def test_demo_versions_and_reconstruction() -> None:
    print("\n[2] 5 表剧本 v5 互证结果（R2 通过，R1/R3 需查底单）")
    path = fresh_db()
    bid = _build_demo_batch(path)

    doc5 = service.create_cross_check(bid, db_path=str(path))
    check("缺省核查取开始时生效版 v5",
          doc5["based_version"] == 5
          and doc5["version_source"] == "current_at_check_start"
          and doc5["start_current_version"] == 5,
          f"based={doc5['based_version']}")
    check("整份文档含 check_id 与 3 轮明细",
          doc5["check_id"].startswith("cc_") and doc5["round_count"] == 3)
    check("还原轮次与 v5 报告一致（R2 为换报后载荷）",
          [r["connected_meter_ids"] for r in doc5["rounds"]
           if r["round_no"] == 2] == [["DDB-001"]]
          and _round_by_no(doc5, 2)["reported_non_response_count"] == 0)
    check("引擎全可行状态数=4 且与 v5 快照 solution_count 一致",
          doc5["feasible_solution_count"] == 4
          and doc5["stored_solution_count"] == 4
          and doc5["reconstruction_matches_snapshot"] is True,
          f"G={doc5['feasible_solution_count']} stored={doc5['stored_solution_count']}")

    r1 = _round_by_no(doc5, 1)
    r2 = _round_by_no(doc5, 2)
    r3 = _round_by_no(doc5, 3)
    check("R1 其余轮允许计数 [1,2]，原报 1 不唯一 -> 需查底单",
          r1["possible_non_response_counts"] == [1, 2]
          and r1["status"] == "needs_base_sheet"
          and r1["status_label"] == "需查底单",
          str(r1))
    check("R2 其余轮唯一推出计数 0 -> 互证通过",
          r2["possible_non_response_counts"] == [0]
          and r2["status"] == "mutual_verified"
          and r2["status_label"] == "互证通过",
          str(r2))
    check("R3 其余轮允许计数 [0,1]，原报 1 不唯一 -> 需查底单",
          r3["possible_non_response_counts"] == [0, 1]
          and r3["status"] == "needs_base_sheet",
          str(r3))
    check("汇总 互证1 / 需查2，轮号清单正确",
          doc5["summary"]["mutual_verified"] == 1
          and doc5["summary"]["needs_base_sheet"] == 2
          and doc5["passed_round_numbers"] == [2]
          and doc5["needs_base_sheet_round_numbers"] == [1, 3],
          str(doc5["summary"]))

    print("\n[3] 指定历史版号核查并按流水还原报告")
    doc3 = service.create_cross_check(bid, version=3, db_path=str(path))
    check("指定 version=3 -> based_version=3 / source=requested",
          doc3["based_version"] == 3
          and doc3["version_source"] == "requested"
          and doc3["requested_version"] == 3)
    check("v3 还原出 R1 与 R2 补报载荷（无 R3，R2 未换报）",
          [(r["round_no"], r["connected_meter_ids"],
            r["reported_non_response_count"]) for r in doc3["rounds"]]
          == [(1, ["DDB-001", "DDB-002", "DDB-003"], 1),
              (2, ["DDB-001", "DDB-002"], 1)],
          str([(r["round_no"], r["connected_meter_ids"]) for r in doc3["rounds"]]))
    check("v3 引擎 G=8 与快照一致；两轮均需查底单",
          doc3["feasible_solution_count"] == 8
          and doc3["reconstruction_matches_snapshot"] is True
          and all(r["status"] == "needs_base_sheet" for r in doc3["rounds"])
          and _round_by_no(doc3, 1)["possible_non_response_counts"] == [1, 2]
          and _round_by_no(doc3, 2)["possible_non_response_counts"] == [0, 1])

    doc2 = service.create_cross_check(bid, version=2, db_path=str(path))
    check("v2 只有 R1；排除后无约束，本轮计数可取 0..3",
          doc2["round_count"] == 1
          and _round_by_no(doc2, 1)["possible_non_response_counts"] == [0, 1, 2, 3]
          and doc2["feasible_solution_count"] == 12
          and doc2["reconstruction_matches_snapshot"] is True)

    doc1 = service.create_cross_check(bid, version=1, db_path=str(path))
    check("v1 建批无轮次 -> 空核查、扫描 32 状态、G=32",
          doc1["round_count"] == 0 and doc1["rounds"] == []
          and doc1["states_scanned"] == 32
          and doc1["feasible_solution_count"] == 32
          and doc1["summary"]["total_rounds"] == 0
          and doc1["reconstruction_matches_snapshot"] is True)

    # 矛盾提交被退回，不影响已保存的核查记录与当前版指针
    raised = False
    try:
        service.submit_round(
            bid, round_no=4,
            connected_meter_ids=["DDB-001", "DDB-002"],
            non_response_count=2, note="矛盾", db_path=str(path),
        )
    except service.InfeasibleSubmission:
        raised = True
    check("矛盾 R4 仍被 409 退回", raised)
    check("退回后生效版仍为 v5",
          service.get_judgments(bid, db_path=str(path))["version"] == 5)

    # recompute 发布 v6（无流水），删除 R3 发布 v7（deleted 流水）
    rc = service.recompute_batch(bid, db_path=str(path))
    check("recompute 发布 v6", rc["judgment_version"] == 6)
    dl = service.delete_round(bid, 3, db_path=str(path))
    check("删除 R3 发布 v7", dl["judgment_version"] == 7)

    doc7 = service.create_cross_check(bid, version=7, db_path=str(path))
    check("v7 按流水还原为 R1 + 换报后 R2（R3 已删除，recompute 不改变轮次）",
          [(r["round_no"], r["connected_meter_ids"]) for r in doc7["rounds"]]
          == [(1, ["DDB-001", "DDB-002", "DDB-003"]),
              (2, ["DDB-001"])],
          str([(r["round_no"], r["connected_meter_ids"]) for r in doc7["rounds"]]))
    check("v7 引擎 G=8 与 v7 快照一致",
          doc7["feasible_solution_count"] == 8
          and doc7["stored_solution_count"] == 8
          and doc7["reconstruction_matches_snapshot"] is True)


# --------------------------------------------------------------------------- #
# 4. 保存 / 列表 / 回查 / 未核查明示
# --------------------------------------------------------------------------- #


def test_persistence_and_lookup() -> None:
    print("\n[4] 核查记录整份保存、列表与按版号/按 id 回查")
    path = fresh_db()
    bid = _build_demo_batch(path)

    doc = service.create_cross_check(bid, db_path=str(path))
    check_id = doc["check_id"]

    listing = service.list_cross_checks(bid, db_path=str(path))
    check("列表含 1 条记录且 current_version=5",
          listing["current_version"] == 5 and len(listing["records"]) == 1,
          str(listing)[:200])
    meta = listing["records"][0]
    check("列表元数据正确且 based_version_is_current=True",
          meta["check_id"] == check_id and meta["based_version"] == 5
          and meta["based_version_is_current"] is True
          and meta["round_count"] == 3
          and meta["mutual_verified_count"] == 1
          and meta["needs_base_sheet_count"] == 2
          and meta["status"] == "completed",
          str(meta))

    fetched = service.get_cross_check(bid, check_id, db_path=str(path))
    check("按 check_id 取回整份文档且内容一致",
          fetched["check_id"] == check_id and fetched["rounds"] == doc["rounds"]
          and fetched["summary"] == doc["summary"])

    by_version = service.get_cross_check_for_version(bid, 5, db_path=str(path))
    check("按版号 v5 回查得到同一份核查",
          by_version["check_id"] == check_id and by_version["based_version"] == 5)

    current = service.get_current_cross_check(bid, db_path=str(path))
    check("现行版 v5 核查可经 /current 等价服务函数取到",
          current["check_id"] == check_id)

    # 对 v3 再核查一次，同一版号产生第二条记录；按版号回查取最新
    doc_v3_a = service.create_cross_check(bid, version=3, db_path=str(path))
    time.sleep(0.002)
    doc_v3_b = service.create_cross_check(bid, version=3, db_path=str(path))
    check("同版号可重复核查，生成不同 check_id",
          doc_v3_a["check_id"] != doc_v3_b["check_id"])
    latest_v3 = service.get_cross_check_for_version(bid, 3, db_path=str(path))
    check("按版号回查取最新一条 v3 记录",
          latest_v3["check_id"] == doc_v3_b["check_id"])

    listing2 = service.list_cross_checks(bid, db_path=str(path))
    check("列表按保存倒序：最新 v3 在前，共 3 条",
          [r["check_id"] for r in listing2["records"]]
          == [doc_v3_b["check_id"], doc_v3_a["check_id"], check_id]
          and [r["based_version"] for r in listing2["records"]] == [3, 3, 5],
          str([(r["based_version"], r["check_id"]) for r in listing2["records"]]))
    check("列表中 v5 记录 based_version_is_current 仍为 True（当前还是 v5）",
          next(r for r in listing2["records"] if r["check_id"] == check_id)
          ["based_version_is_current"] is True)

    missing_id_raised = False
    try:
        service.get_cross_check(bid, "cc_does_not_exist", db_path=str(path))
    except service.CrossCheckNotFound as exc:
        missing_id_raised = exc.detail["code"] == "CROSS_CHECK_NOT_FOUND"
    check("未知 check_id -> CrossCheckNotFound(CROSS_CHECK_NOT_FOUND)",
          missing_id_raised)

    bad_version_raised = False
    try:
        service.get_cross_check_for_version(bid, 999, db_path=str(path))
    except service.NotFoundError as exc:
        bad_version_raised = "判定版本不存在" in str(exc)
    check("不存在的判定版号 -> NotFoundError(404 NOT_FOUND)", bad_version_raised)

    # 新批次（v1，从未核查）：查现行版必须明示“尚未核查”
    fresh = service.create_batch("未核查批", ["A", "B"], db_path=str(path))
    fb = fresh["id"]
    not_checked = False
    detail = None
    try:
        service.get_current_cross_check(fb, db_path=str(path))
    except service.CrossCheckNotFound as exc:
        not_checked = True
        detail = exc.detail
    check("现行版从未核查 -> CrossCheckNotFound 明示",
          not_checked and detail is not None
          and detail["code"] == "CROSS_CHECK_NOT_FOUND"
          and detail["version"] == 1 and detail["current_version"] == 1
          and "尚未做整批互证核查" in detail["message"]
          and "cross-checks" in detail["message"],
          str(detail))
    check("未核查批次的记录列表为空",
          service.list_cross_checks(fb, db_path=str(path))["records"] == [])

    unknown_batch = False
    try:
        service.create_cross_check("batch_nope", db_path=str(path))
    except service.NotFoundError:
        unknown_batch = True
    check("未知批次发起核查 -> NotFoundError", unknown_batch)

    bad_param = False
    try:
        service.create_cross_check(bid, version=0, db_path=str(path))
    except service.RequestValidationError:
        bad_param = True
    check("version=0 服务层语义校验拒绝", bad_param)


# --------------------------------------------------------------------------- #
# 5. 核查进行中同批换报：冻结所据版 + 旧版可回查 + 新版提示未核查
# --------------------------------------------------------------------------- #


def test_concurrent_replace_during_check() -> None:
    print("\n[5] 核查期间同批换报仍生效；核查按开始版冻结并整份保存")
    path = fresh_db()
    meters = [f"G{i}" for i in range(1, 7)]
    batch = service.create_batch("换报并发核查批", meters, db_path=str(path))
    bid = batch["id"]
    service.submit_round(
        bid, round_no=1, connected_meter_ids=["G1", "G2"],
        non_response_count=1, db_path=str(path),
    )
    service.submit_round(
        bid, round_no=2, connected_meter_ids=["G2", "G3"],
        non_response_count=1, db_path=str(path),
    )
    service.submit_round(
        bid, round_no=3, connected_meter_ids=["G3", "G4"],
        non_response_count=1, db_path=str(path),
    )
    service.submit_round(
        bid, round_no=4, connected_meter_ids=["G4", "G5"],
        non_response_count=1, db_path=str(path),
    )
    # 当前生效版 v5（建批 v1 + 4 轮）
    check("准备：当前生效版 v5",
          service.get_judgments(bid, db_path=str(path))["version"] == 5)

    real_engine = crosscheck.cross_verify
    entered = threading.Event()
    release = threading.Event()
    gate_state = {"armed": True}

    def gated_engine(meter_ids, rounds):  # noqa: ANN001
        if gate_state["armed"] and len(rounds) == 4:
            gate_state["armed"] = False  # 只拦第一次核查
            entered.set()
            release.wait(timeout=20)
        return real_engine(meter_ids, rounds)

    crosscheck.cross_verify = gated_engine  # type: ignore[assignment]
    outcome: dict[str, object] = {}

    def check_thread() -> None:
        try:
            outcome["doc"] = service.create_cross_check(bid, db_path=str(path))
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = repr(exc)

    ta = threading.Thread(target=check_thread, name="cross-check")
    ta.start()
    check("核查线程已进入共享枚举（换报前）", entered.wait(10))

    # 核查计算窗口内，主线程对第 2 轮做换报（同 round_no 覆盖）
    replace_outcome = {}
    try:
        replace_outcome = service.submit_round(
            bid, round_no=2,
            connected_meter_ids=["G1", "G6"], non_response_count=0,
            note="核查进行中的换报", db_path=str(path),
        )
    except Exception as exc:  # noqa: BLE001
        replace_outcome["error"] = repr(exc)
    check("核查期间换报成功并发布 v6",
          replace_outcome.get("judgment_version") == 6
          and "error" not in replace_outcome,
          str(replace_outcome)[:200])
    check("换报时核查线程仍在计算（未发布保存）", ta.is_alive())

    # 换报已生效：查询直接读到 v6 判定与新 R2 载荷
    rounds_now = {r["round_no"]: r for r in service.list_rounds(bid, db_path=str(path))}
    check("换报已落库：R2 变为 [G1,G6] k0",
          rounds_now[2]["connected_meter_ids"] == ["G1", "G6"]
          and rounds_now[2]["non_response_count"] == 0)
    check("换报后查询取到生效版 v6",
          service.get_judgments(bid, db_path=str(path))["version"] == 6)

    release.set()
    ta.join(timeout=30)
    crosscheck.cross_verify = real_engine  # 还原

    check("核查线程最终完成且无异常",
          not ta.is_alive() and "doc" in outcome and "error" not in outcome,
          str(outcome.get("error")))
    doc = outcome.get("doc") or {}
    check("核查结果所据版号冻结为开始时的 v5",
          doc.get("based_version") == 5
          and doc.get("start_current_version") == 5
          and doc.get("based_version_is_current_at_start") is True,
          str({k: doc.get(k) for k in ("based_version", "start_current_version")}))
    frozen_r2 = next((r for r in doc.get("rounds", []) if r["round_no"] == 2), None)
    check("冻结文档中的 R2 是换报前旧载荷 [G2,G3] k1",
          frozen_r2 is not None
          and frozen_r2["connected_meter_ids"] == ["G2", "G3"]
          and frozen_r2["reported_non_response_count"] == 1,
          str(frozen_r2))
    check("冻结文档仍为 4 轮（换报没有新增/删除轮）",
          doc.get("round_count") == 4)
    check("冻结核查与 v5 快照可行数一致",
          doc.get("reconstruction_matches_snapshot") is True,
          str(doc.get("feasible_solution_count")))

    # 现行版已是 v6：查现行核查必须明示未核查
    current_missing = False
    detail = None
    try:
        service.get_current_cross_check(bid, db_path=str(path))
    except service.CrossCheckNotFound as exc:
        current_missing = True
        detail = exc.detail
    check("换报后查现行版 v6 核查 -> 明示尚未核查",
          current_missing and detail and detail.get("version") == 6
          and detail.get("current_version") == 6,
          str(detail))

    # 旧版 v5 可按号回查，且内容就是冻结的那次核查
    old_doc = service.get_cross_check_for_version(bid, 5, db_path=str(path))
    check("旧版 v5 可按号回查到冻结核查",
          old_doc["check_id"] == doc.get("check_id")
          and old_doc["based_version"] == 5
          and next(r for r in old_doc["rounds"] if r["round_no"] == 2)
          ["connected_meter_ids"] == ["G2", "G3"])

    # 对新现行版 v6 补做核查后，/current 可取
    doc6 = service.create_cross_check(bid, db_path=str(path))
    check("对 v6 补核查所据版为 6 且含换报后 R2",
          doc6["based_version"] == 6
          and next(r for r in doc6["rounds"] if r["round_no"] == 2)
          ["connected_meter_ids"] == ["G1", "G6"])
    current_doc = service.get_current_cross_check(bid, db_path=str(path))
    check("补核查后现行版查询返回 v6 结果",
          current_doc["based_version"] == 6
          and current_doc["check_id"] == doc6["check_id"])

    listing = service.list_cross_checks(bid, db_path=str(path))
    check("记录列表含 v5 冻结记录与 v6 新记录，共 2 条且倒序",
          [r["based_version"] for r in listing["records"]] == [6, 5],
          str([(r["based_version"], r["check_id"]) for r in listing["records"]]))


# --------------------------------------------------------------------------- #
# 6. 保存失败保留原核查记录
# --------------------------------------------------------------------------- #


def test_save_failure_keeps_previous_record() -> None:
    print("\n[6] 核查保存失败时事务回滚，原核查记录保留")
    path = fresh_db()
    bid = _build_demo_batch(path)
    first = service.create_cross_check(bid, db_path=str(path))
    first_id = first["check_id"]

    conn = dbmod.connect(path)
    conn.execute(
        """
        CREATE TRIGGER fail_cross_check_insert
        BEFORE INSERT ON cross_checks
        BEGIN
            SELECT RAISE(ABORT, 'simulated cross-check save failure');
        END;
        """
    )
    conn.close()

    raised = None
    try:
        service.create_cross_check(bid, version=3, db_path=str(path))
    except sqlite3.Error as exc:
        raised = exc
    check("核查保存失败以 sqlite3.Error 抛出",
          isinstance(raised, sqlite3.Error)
          and "simulated cross-check save failure" in str(raised),
          repr(raised))

    conn = dbmod.connect(path)
    count = conn.execute("SELECT COUNT(*) AS n FROM cross_checks").fetchone()["n"]
    conn.close()
    check("失败的核查没有留下新行（仍只有原记录 1 条）", count == 1, f"count={count}")

    kept = service.get_cross_check(bid, first_id, db_path=str(path))
    check("原核查记录仍可按 id 取回且内容不变",
          kept["check_id"] == first_id and kept["based_version"] == 5
          and kept["summary"] == first["summary"])
    kept_v5 = service.get_cross_check_for_version(bid, 5, db_path=str(path))
    check("原 v5 核查仍可按版号回查", kept_v5["check_id"] == first_id)
    listing = service.list_cross_checks(bid, db_path=str(path))
    check("列表仍只有原记录",
          len(listing["records"]) == 1 and listing["records"][0]["check_id"] == first_id)


# --------------------------------------------------------------------------- #
# 7. 20 表 / 120 轮规模性能与不变量
# --------------------------------------------------------------------------- #


def test_large_batch_performance() -> None:
    print("\n[7] 20 表 / 120 轮：单次共享枚举的性能与不变量")
    meters = [f"P{i:02d}" for i in range(20)]
    rnd = random.Random(2024)
    hidden = rnd.getrandbits(20)
    rounds = []
    for no in range(1, 121):
        c = rnd.randint(1, 20)
        bits = rnd.sample(range(20), c)
        mask = 0
        for b in bits:
            mask |= 1 << b
        rounds.append(
            {
                "round_no": no,
                "connected_meter_ids": [meters[b] for b in bits],
                "non_response_count": (hidden & mask).bit_count(),
            }
        )

    t0 = time.perf_counter()
    result = crosscheck.cross_verify(meters, rounds)
    engine_dt = time.perf_counter() - t0
    check("引擎 120 轮共享扫描 < 5s（对照逐轮枚举不可行）",
          engine_dt < 5.0, f"engine={engine_dt:.2f}s")
    check("引擎报告耗时字段与轮数",
          result.elapsed_ms >= 0 and len(result.rounds) == 120)
    check("每轮原报数都在取值集合中（全批可行 G>=1）",
          all(r.reported_non_response_count in r.possible_non_response_counts
              for r in result.rounds))
    check("分类与“取值仅原报数”定义完全一致",
          all(
              (r.status == crosscheck.MUTUAL_VERIFIED)
              == (r.possible_non_response_counts == [r.reported_non_response_count])
              for r in result.rounds
          ))
    check("每轮排除集状态数 = G + 仅违例本轮状态数（非负且 >= G）",
          all(r.leave_one_out_state_count >= result.feasible_solution_count
              for r in result.rounds))
    print(f"  引擎实测 {engine_dt:.2f}s（elapsed_ms={result.elapsed_ms}），"
          f"全可行状态 G={result.feasible_solution_count}，"
          f"互证通过 {len(result.passed_round_numbers)}/120")

    # 走完整服务保存管线（含 120 轮落库的批次），确认端到端可用
    path = fresh_db()
    batch = service.create_batch("大规模核查批", meters, db_path=str(path))
    bid = batch["id"]
    for report in rounds:
        service.submit_round(
            bid, round_no=report["round_no"],
            connected_meter_ids=report["connected_meter_ids"],
            non_response_count=report["non_response_count"],
            db_path=str(path),
        )
    t0 = time.perf_counter()
    doc = service.create_cross_check(bid, db_path=str(path))
    total_dt = time.perf_counter() - t0
    check("服务端核查+整份保存 < 10s", total_dt < 10.0, f"{total_dt:.2f}s")
    check("保存文档 120 轮且与引擎结果分类一致",
          doc["round_count"] == 120
          and doc["summary"]["mutual_verified"] == len(result.passed_round_numbers)
          and doc["reconstruction_matches_snapshot"] is True)
    saved = json.loads(
        dbmod.connect(path)
        .execute("SELECT result_json FROM cross_checks WHERE id=?", (doc["check_id"],))
        .fetchone()["result_json"]
    )
    check("库内 result_json 为整份文档且轮明细完整",
          saved["check_id"] == doc["check_id"] and len(saved["rounds"]) == 120
          and all("possible_non_response_counts" in r for r in saved["rounds"]))


def main() -> int:
    test_engine_vs_brute_force()
    test_demo_versions_and_reconstruction()
    test_persistence_and_lookup()
    test_concurrent_replace_during_check()
    test_save_failure_keeps_previous_record()
    test_large_batch_performance()
    print(f"\n===== crosscheck_check 结果: PASS={PASS} FAIL={FAIL} =====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
