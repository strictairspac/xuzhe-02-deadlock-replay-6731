from fastapi import APIRouter, Depends, HTTPException, Query

from src.domain.inputs import Code
from src.repositories.budgets import (
    get_shift, list_debits, list_shifts, register_shift, set_limit,
)
from src.schemas.jobs import ShiftCreate
from src.security.access import Actor, actor, can_write, is_admin


router = APIRouter(tags=["budgets"])


@router.get("/api/shifts", dependencies=[Depends(actor)])
def shifts(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
    return {"items": list_shifts(limit, offset), "limit": limit, "offset": offset}


@router.get("/api/shifts/{shift_code}", dependencies=[Depends(actor)])
def shift(shift_code: Code):
    value = get_shift(shift_code)
    if value is None:
        raise HTTPException(404, "Shift not found")
    return value


@router.post("/api/shifts", status_code=201)
def create(body: ShiftCreate, current: Actor = Depends(can_write)):
    return register_shift(body.shift_code, body.rework_frame_limit, current.email)


@router.put("/api/shifts/{shift_code}")
def update(shift_code: Code, body: ShiftCreate, current: Actor = Depends(can_write)):
    if body.shift_code != shift_code:
        raise HTTPException(400, "Path and body shift codes must match")
    if body.rework_frame_limit is None:
        raise HTTPException(422, "A rework frame limit is required to update a shift")
    try:
        return set_limit(shift_code, body.rework_frame_limit, current.email)
    except ValueError as error:
        raise HTTPException(409, str(error)) from error


@router.get("/api/reviews/{run_id}/debits", dependencies=[Depends(is_admin)])
def debits(run_id: str):
    return {"items": list_debits(run_id)}
