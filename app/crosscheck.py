"""整批互证核查引擎：逐轮 leave-one-out 的未应答数独立性分析。

业务问题（质检员抽查试台底单前）
--------------------------------
对一批已按某个判定版还原的轮次报告，对每一轮 ``k`` 回答：

    排除第 k 轮后，其余所有轮次的计数约束所允许的全部全局状态中，
    第 k 轮接入表的未应答台数 ``popcount(x & connected_mask_k)``
    一共有哪些不同取值？

* 取值集合只有原报数 ``reported_count`` 一个 -> 该轮计数能被其他轮
  **独立核实**，标记 ``mutual_verified``（互证通过）；
* 还存在其他取值 -> 其他轮不足以唯一确定本轮计数，标记
  ``needs_base_sheet``（需查底单）。

复用求解工作（性能关键约束）
----------------------------
20 只表的批次可能有上百轮；若对每一轮各做一次 ``2^m`` 全枚举，
总工作量是 ``O(N · 2^m · N)``，不可接受。本模块与 ``solver.solve``
共用同一套位掩码模型与 ``solver.build_constraints`` 约束构造，
对 ``2^m`` 个全局状态只做**一次共享扫描**，在同一次扫描里用
“该状态违例了哪些约束组”的划分同时求出所有轮的答案。

先把完全相同的约束 ``(connected_mask, expected)`` 合并为一个**约束组**
（同一谓词可能由不同轮号重复报告）。对状态掩码 ``x``，按违例组划分：

* 违例组数 ``0``：``x`` 满足全部约束（全批可行状态）。它属于每一轮的
  排除集 ``S_{-k}``，且此时每一轮的实际计数都等于原报数；
* 恰有 1 个违例组且该组只含本轮 ``k``（唯一谓词）：``x`` 恰好满足除
  ``k`` 外的全部轮，故 ``x ∈ S_{-k}``；扫描该组时算出的实际计数就是
  第 ``k`` 轮的一个备选取值；
* 恰有 1 个违例组但组内有多个轮（重复谓词）：排除组内任一轮后仍有同一
  谓词的兄弟约束存在，该状态不属于相关轮的 ``S_{-k}``；且组内每一轮
  排除本轮后，重复谓词直接把计数钉在原报数，必然互证通过；
* 违例组数 ``≥2``：无论排除哪一轮，至少还有一个违例约束留在其中，
  ``x`` 不属于任何 ``S_{-k}``。

扫描在发现第 2 个违例组后即可停止检查该状态的其余组。总工作量约为一次
``2^m`` 扫描 × 不同约束组数（每状态检查到第 2 个违例或遍历全部组为止）；
额外内存仅为每轮一个至多 ``connected_count+1 <= 21`` 个值的集合。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from math import comb
from typing import Any, Mapping, Sequence

from .solver import build_constraints

MUTUAL_VERIFIED = "mutual_verified"
NEEDS_BASE_SHEET = "needs_base_sheet"

CROSS_STATUS_LABELS: dict[str, str] = {
    MUTUAL_VERIFIED: "互证通过",
    NEEDS_BASE_SHEET: "需查底单",
}

ENGINE_NAME = "shared_mask_sweep_leave_one_out_v2"


@dataclass
class RoundCrossResult:
    """单轮的 leave-one-out 核查结果。"""

    round_no: int
    connected_meter_ids: list[str]
    reported_non_response_count: int
    #: 符合“其余轮计数”的所有状态下，本轮未应答台数的全部不同取值（升序）
    possible_non_response_counts: list[int]
    #: 满足其余轮计数的状态总数 |S_{-k}|
    leave_one_out_state_count: int
    status: str
    status_label: str
    reason: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_no": self.round_no,
            "connected_meter_ids": self.connected_meter_ids,
            "note": self.note,
            "reported_non_response_count": self.reported_non_response_count,
            "possible_non_response_counts": self.possible_non_response_counts,
            "leave_one_out_state_count": self.leave_one_out_state_count,
            "status": self.status,
            "status_label": self.status_label,
            "reason": self.reason,
        }


@dataclass
class CrossVerifyResult:
    """整批核查的引擎结果（尚未包装版本/保存元数据）。"""

    meter_ids: list[str]
    rounds: list[RoundCrossResult] = field(default_factory=list)
    states_scanned: int = 0
    #: 满足全部轮次的状态数（= 所据判定版快照的 solution_count）
    feasible_solution_count: int = 0
    elapsed_ms: int = 0
    engine: str = ENGINE_NAME

    @property
    def passed_round_numbers(self) -> list[int]:
        return [r.round_no for r in self.rounds if r.status == MUTUAL_VERIFIED]

    @property
    def needs_check_round_numbers(self) -> list[int]:
        return [r.round_no for r in self.rounds if r.status == NEEDS_BASE_SHEET]

    def summary(self) -> dict[str, int]:
        return {
            "total_rounds": len(self.rounds),
            "mutual_verified": len(self.passed_round_numbers),
            "needs_base_sheet": len(self.needs_check_round_numbers),
            "feasible_solution_count": self.feasible_solution_count,
            "states_scanned": self.states_scanned,
            "elapsed_ms": self.elapsed_ms,
        }


def _selectivity_key(mask: int, expected: int) -> tuple[int, int]:
    """约束的选择度排序键：满足该轮计数的局部赋值数越少越优先扫描。

    约束 ``popcount(x & mask) == expected`` 在其接入位上有
    ``C(c, expected)`` 种局部取值；把选择性强的约束排在前面，可让多数
    状态在检查头两个约束组时就触发“第 2 违例即停”。
    """
    connected_count = mask.bit_count()
    return (comb(connected_count, expected), connected_count)


def cross_verify(
    meter_ids: Sequence[str],
    rounds: Sequence[Mapping[str, Any]],
) -> CrossVerifyResult:
    """对一整批（已按某版还原的）轮次做 leave-one-out 互证核查。

    调用方需保证轮次合法且属于该批表全集（与 ``solver.solve`` 相同的
    前置条件）。
    """
    meter_list = list(meter_ids)
    m = len(meter_list)
    constraints = build_constraints(meter_list, rounds)
    n = len(constraints)
    total_states = 1 << m

    started = time.perf_counter()

    # 1) 合并完全相同的约束谓词为组。
    groups: list[dict[str, Any]] = []
    key_to_group: dict[tuple[int, int], int] = {}
    for k, (_round_no, connected_mask, expected) in enumerate(constraints):
        key = (connected_mask, expected)
        gid = key_to_group.get(key)
        if gid is None:
            gid = len(groups)
            key_to_group[key] = gid
            groups.append(
                {
                    "mask": connected_mask,
                    "expected": expected,
                    "members": [k],
                }
            )
        else:
            groups[gid]["members"].append(k)

    group_count = len(groups)
    # 扫描顺序（仅影响早退效率，不影响结果）
    scan_order = sorted(
        range(group_count),
        key=lambda gid: _selectivity_key(
            groups[gid]["mask"], groups[gid]["expected"]
        ),
    )

    # 每轮从“唯一谓词组恰好只违例本轮”的状态中收集到的备选计数
    alternative_values: list[set[int]] = [set() for _ in range(n)]
    only_this_violated: list[int] = [0] * n
    all_satisfied_states = 0

    bit_count = int.bit_count
    for state in range(total_states):
        first_bad_group = -1
        first_bad_actual = 0
        violation_groups = 0
        for pos in range(group_count):
            gid = scan_order[pos]
            group = groups[gid]
            actual = bit_count(state & group["mask"])
            if actual != group["expected"]:
                violation_groups += 1
                if violation_groups == 1:
                    first_bad_group = gid
                    first_bad_actual = actual
                else:
                    # 已有两个违例组：该状态不属于任何一轮的排除集
                    break
        if violation_groups == 0:
            all_satisfied_states += 1
        elif violation_groups == 1:
            group = groups[first_bad_group]
            members = group["members"]
            if len(members) == 1:
                # 唯一谓词：该状态属于这一轮的 S_{-k}，记录备选计数
                k = members[0]
                alternative_values[k].add(first_bad_actual)
                only_this_violated[k] += 1
            # 重复谓词组：排除组内任一轮后兄弟约束仍在，对所有轮无贡献

    elapsed_ms = int((time.perf_counter() - started) * 1000)

    round_results: list[RoundCrossResult] = []
    for k, report in enumerate(rounds):
        round_no = int(report.get("round_no", constraints[k][0]))
        connected = list(report.get("connected_meter_ids") or [])
        reported = int(report.get("non_response_count", constraints[k][2]))
        note = str(report.get("note", "") or "")

        values = set(alternative_values[k])
        # 全批可行状态对每一轮都贡献原报数（所据版本由成功求解发布，G >= 1）
        if all_satisfied_states > 0:
            values.add(reported)
        possible = sorted(values)

        loo_state_count = all_satisfied_states + only_this_violated[k]
        is_verified = all_satisfied_states > 0 and possible == [reported]
        status = MUTUAL_VERIFIED if is_verified else NEEDS_BASE_SHEET
        label = CROSS_STATUS_LABELS[status]

        if is_verified:
            reason = (
                f"排除第 {round_no} 轮后，其余 {n - 1} 轮的计数约束在 "
                f"{loo_state_count} 个相容状态下，本轮接入表未应答台数只能是 "
                f"{reported}，与原报数一致，可由其他轮独立核实。"
            )
        else:
            reason = (
                f"排除第 {round_no} 轮后，其余 {n - 1} 轮仍允许本轮接入表"
                f"未应答台数取 {possible}；原报数 {reported} 不是唯一取值，"
                "需抽查试台底单核实。"
            )

        round_results.append(
            RoundCrossResult(
                round_no=round_no,
                connected_meter_ids=connected,
                reported_non_response_count=reported,
                possible_non_response_counts=possible,
                leave_one_out_state_count=loo_state_count,
                status=status,
                status_label=label,
                reason=reason,
                note=note,
            )
        )

    return CrossVerifyResult(
        meter_ids=meter_list,
        rounds=round_results,
        states_scanned=total_states,
        feasible_solution_count=all_satisfied_states,
        elapsed_ms=elapsed_ms,
        engine=ENGINE_NAME,
    )
