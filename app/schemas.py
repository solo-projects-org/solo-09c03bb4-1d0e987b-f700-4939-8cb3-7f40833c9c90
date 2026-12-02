"""请求体模型与入参校验（HTTP 层）。"""

from __future__ import annotations

from typing import Annotated, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from . import config


def _clean_meter_ids(values: list[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError("表号必须是字符串")
        meter_id = raw.strip()
        if not meter_id:
            raise ValueError("表号不能为空")
        if len(meter_id) > config.MAX_METER_ID_LEN:
            raise ValueError(f"表号最长 {config.MAX_METER_ID_LEN} 个字符: {meter_id!r}")
        if meter_id in seen:
            raise ValueError(f"表号重复: {meter_id}")
        seen.add(meter_id)
        cleaned.append(meter_id)
    return cleaned


class BatchCreate(BaseModel):
    name: str = Field(default="", max_length=config.MAX_NAME_LEN)
    meter_ids: Annotated[
        list[str],
        Field(min_length=1, max_length=config.MAX_METERS, description="至多 20 个表号"),
    ]

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        return value.strip()

    @field_validator("meter_ids")
    @classmethod
    def _clean_meters(cls, value: list[str]) -> list[str]:
        return _clean_meter_ids(value)


class RoundReportIn(BaseModel):
    round_no: int = Field(
        ge=1, le=config.MAX_ROUND_NO, description="轮次号；同号再次提交即为换报"
    )
    connected_meter_ids: Annotated[
        list[str],
        Field(default_factory=list, max_length=config.MAX_METERS),
    ]
    non_response_count: int = Field(ge=0, description="本轮接入表中未应答台数")
    note: str = Field(default="", max_length=config.MAX_NOTE_LEN)

    @field_validator("note")
    @classmethod
    def _clean_note(cls, value: str) -> str:
        return value.strip()

    @field_validator("connected_meter_ids")
    @classmethod
    def _clean_connected(cls, value: list[str]) -> list[str]:
        return _clean_meter_ids(value)

    @model_validator(mode="after")
    def _check_count(self) -> "RoundReportIn":
        if self.non_response_count > len(self.connected_meter_ids):
            raise ValueError(
                "未应答台数不能大于本轮接入表数: "
                f"{self.non_response_count} > {len(self.connected_meter_ids)}"
            )
        return self


class CrossCheckRequest(BaseModel):
    """整批核查请求；version 省略时取核查开始瞬间批次的生效判定版。"""

    version: Optional[int] = Field(
        default=None,
        ge=1,
        description="判定版号；按该版还原当时的全部有效轮次后核查。"
        "省略则取核查开始时 batches.current_version 指向的生效版。",
    )
