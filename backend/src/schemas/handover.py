from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class OpenBlockInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    baseline_run_id: UUID
    candidate_run_id: UUID
    available_at: datetime | None = None


class ActualRow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    slot: int = Field(ge=0, le=10000)
    outbound_count: int = Field(ge=0, le=300)
    inbound_count: int = Field(ge=0, le=300)


class ActualsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["arrival", "correction"] = "arrival"
    counts: list[ActualRow] = Field(min_length=1, max_length=24)


class BlockItem(BaseModel):
    id: UUID
    sequence: int
    baseline_run_id: UUID
    candidate_run_id: UUID
    slots: list[int]
    status: str
    winner_run_id: UUID | None
    decision: dict[str, Any] | None
    actuals_version: int
    actual_windows: dict[str, dict[str, float]]
    reported: bool
    report: list[dict[str, Any]] | None
    report_basis: dict[str, Any] | None
    report_source_run_id: UUID | None


class ModelItem(BaseModel):
    run_id: UUID
    state: str
    available_at: datetime
    disqualification_version: int | None
    disqualification_reason: str | None
