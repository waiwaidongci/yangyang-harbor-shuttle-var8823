from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require
from src.schemas.handover import ActualsInput, BlockItem, ModelItem, OpenBlockInput
from src.services import handover


router = APIRouter(prefix="/handovers", tags=["Six-window handover"])


@router.get("", response_model=list[BlockItem])
def list_blocks(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return handover.list_blocks(limit, offset)


@router.get("/models", response_model=list[ModelItem])
def list_models(_user=Depends(current_user)):
    return handover.models()


@router.post("", response_model=BlockItem, status_code=201)
def open_block(data: OpenBlockInput, user=Depends(require(Role.ANALYST))):
    if not write_allowed(f"handover-open:{user['id']}", 20):
        raise Problem(429, "handover_limited", "Handover quota reached.")
    return handover.open_block(
        user["id"], data.baseline_run_id, data.candidate_run_id, data.available_at,
    )


@router.get("/{block_id}", response_model=BlockItem)
def detail(block_id: UUID, _user=Depends(current_user)):
    return handover.detail(block_id)


@router.post("/{block_id}/actuals", response_model=BlockItem)
def record_actuals(block_id: UUID, data: ActualsInput, user=Depends(require(Role.ANALYST))):
    if not write_allowed(f"handover-actuals:{user['id']}", 60):
        raise Problem(429, "handover_limited", "Handover quota reached.")
    return handover.record_actuals(user["id"], block_id, data.kind, data.counts, None)


@router.post("/{block_id}/report", response_model=BlockItem, status_code=201)
def publish(block_id: UUID, user=Depends(require(Role.REVIEWER))):
    return handover.publish(user["id"], block_id, None)
