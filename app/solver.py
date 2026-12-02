"""判定求解器。

领域模型（与需求约定一致）：

* 建批时给定至多 20 个表号，构成该批的完整表宇宙。
* 每一轮只知道两件事：本轮接入了哪些表（connected_meter_ids），
  以及其中有多少台未应答（non_response_count）。
* 同一只表在所有轮次中的应答状态视为不变：每只表只有一个全局二值状态
  （应答 / 未应答）。
* 用位掩码 x 表示“未应答表集合”：第 i 位为 1 表示第 i 只表未应答。
  一轮约束即 ``popcount(x & connected_mask) == non_response_count``。

枚举全部 2^m（m <= 20，最多约 105 万）个状态组合，记录：

* ``any_non_resp``：所有可行组合中出现过的“未应答”位的并集；
* ``any_resp``：所有可行组合中出现过的“应答”位的并集。

于是每只表：
* 只出现在未应答侧        -> 确认未应答；
* 只出现在应答侧          -> 确认应答；
* 两侧都出现（状态随情形变化）-> 待单测；
* 没有任何可行组合         -> 报告与已生效轮次无解，提交应退回。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

RESPONDED = "responded"
NON_RESPONDED = "non_responded"
PENDING_SINGLE_TEST = "pending_single_test"

STATUS_LABELS: dict[str, str] = {
    RESPONDED: "应答",
    NON_RESPONDED: "未应答",
    PENDING_SINGLE_TEST: "待单测",
}

STATUS_REASONS: dict[str, str] = {
    RESPONDED: "所有符合各轮计数的情形下该表均应答",
    NON_RESPONDED: "所有符合各轮计数的情形下该表均未应答",
    PENDING_SINGLE_TEST: "不同可行情形下该表应答状态不一致，需单测确认",
}


@dataclass(frozen=True)
class MeterVerdict:
    meter_id: str
    status: str
    possible_responded: bool
    possible_non_responded: bool
    reason: str


@dataclass
class SolveResult:
    feasible: bool
    solution_count: int
    verdicts: list[MeterVerdict] = field(default_factory=list)
    # 无解时用于诊断：每一轮约束的简要信息
    constraints: list[dict[str, Any]] = field(default_factory=list)


def _round_fields(round_report: Mapping[str, Any]) -> tuple[int, Sequence[str], int]:
    round_no = int(round_report.get("round_no", 0))
    connected = round_report.get("connected_meter_ids") or []
    count = int(round_report.get("non_response_count", 0))
    return round_no, list(connected), count


def build_constraints(
    meter_ids: Sequence[str],
    rounds: Sequence[Mapping[str, Any]],
) -> list[tuple[int, int, int]]:
    """把轮次报告转成 ``(round_no, connected_mask, non_response_count)``。"""
    index = {meter_id: i for i, meter_id in enumerate(meter_ids)}
    constraints: list[tuple[int, int, int]] = []
    for report in rounds:
        round_no, connected, count = _round_fields(report)
        mask = 0
        for meter_id in connected:
            mask |= 1 << index[meter_id]
        constraints.append((round_no, mask, count))
    return constraints


def solve(
    meter_ids: Sequence[str],
    rounds: Sequence[Mapping[str, Any]],
) -> SolveResult:
    """枚举所有满足各轮计数的全局状态，给出每只表的确定性判定。

    调用方需保证 connected_meter_ids 均属于 meter_ids 且计数合法。
    """
    m = len(meter_ids)
    constraints = build_constraints(meter_ids, rounds)
    full_mask = (1 << m) - 1

    any_non_resp = 0
    any_resp = 0
    solution_count = 0

    for non_resp_mask in range(1 << m):
        satisfied = True
        for _round_no, connected_mask, expected in constraints:
            if (non_resp_mask & connected_mask).bit_count() != expected:
                satisfied = False
                break
        if not satisfied:
            continue
        solution_count += 1
        any_non_resp |= non_resp_mask
        any_resp |= full_mask ^ non_resp_mask

    constraint_info = [
        {
            "round_no": round_no,
            "connected_count": mask.bit_count(),
            "non_response_count": count,
        }
        for round_no, mask, count in constraints
    ]

    if solution_count == 0:
        return SolveResult(
            feasible=False,
            solution_count=0,
            verdicts=[],
            constraints=constraint_info,
        )

    verdicts: list[MeterVerdict] = []
    for i, meter_id in enumerate(meter_ids):
        bit = 1 << i
        can_non_resp = bool(any_non_resp & bit)
        can_resp = bool(any_resp & bit)
        if can_non_resp and not can_resp:
            status = NON_RESPONDED
        elif can_resp and not can_non_resp:
            status = RESPONDED
        else:
            status = PENDING_SINGLE_TEST
        verdicts.append(
            MeterVerdict(
                meter_id=meter_id,
                status=status,
                possible_responded=can_resp,
                possible_non_responded=can_non_resp,
                reason=STATUS_REASONS[status],
            )
        )

    return SolveResult(
        feasible=True,
        solution_count=solution_count,
        verdicts=verdicts,
        constraints=constraint_info,
    )


def summarize(verdicts: Sequence[MeterVerdict]) -> dict[str, int]:
    summary = {RESPONDED: 0, NON_RESPONDED: 0, PENDING_SINGLE_TEST: 0}
    for verdict in verdicts:
        summary[verdict.status] += 1
    return {
        "responded": summary[RESPONDED],
        "non_responded": summary[NON_RESPONDED],
        "pending_single_test": summary[PENDING_SINGLE_TEST],
    }
