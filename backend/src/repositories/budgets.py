from dataclasses import dataclass

from sqlalchemy import select

from src.constants import Action
from src.database import engine
from src.encoding import now_ms
from src.models import review_debits, shift_budgets
from src.repositories.audit import record
from src.repositories.seed import insert_if_missing


@dataclass(frozen=True)
class Balance:
    shift: str | None
    frame_limit: int | None
    debited_before: int

    @property
    def is_unlimited(self) -> bool:
        return self.frame_limit is None

    @property
    def remaining_before(self) -> int | None:
        return None if self.frame_limit is None else self.frame_limit - self.debited_before

    def allows(self, frames: int) -> bool:
        return self.is_unlimited or frames <= self.remaining_before


def ensure_shift(connection, code: str, declared_limit: int | None) -> None:
    """Create the shift once; an already-registered limit always wins."""
    insert_if_missing(connection, shift_budgets, {
        "shift_code": code,
        "frame_limit": declared_limit,
        "frames_debited": 0,
        "created_at_ms": now_ms(),
        "updated_at_ms": now_ms(),
    }, "shift_code")


def lock_balance(connection, code: str) -> Balance:
    """Lock the shared shift row; the caller has already ensured it exists."""
    row = connection.execute(
        select(shift_budgets).where(shift_budgets.c.shift_code == code).with_for_update()
    ).mappings().first()
    if row is None:
        raise LookupError(f"shift {code} is not registered")
    return Balance(shift=code, frame_limit=row["frame_limit"], debited_before=row["frames_debited"])


def debit(connection, code: str, frames: int) -> None:
    """Add to the shared shift total; the caller already holds the row lock."""
    connection.execute(shift_budgets.update().where(shift_budgets.c.shift_code == code).values(
        frames_debited=shift_budgets.c.frames_debited + frames, updated_at_ms=now_ms(),
    ))


def existing_review(connection, run_id: str):
    return connection.execute(
        select(review_debits).where(review_debits.c.run_id == run_id)
    ).mappings().first()


def record_review(connection, run_id: str, shift: str | None, frames: int,
                  outcome: str, evidence: dict) -> None:
    connection.execute(review_debits.insert().values(
        run_id=run_id, shift_code=shift, frames_debited=frames,
        outcome=outcome, evidence=evidence, created_at_ms=now_ms(),
    ))


def set_limit(code: str, frame_limit: int, actor: str) -> dict:
    with engine.begin() as connection:
        ensure_shift(connection, code, frame_limit)
        row = connection.execute(
            select(shift_budgets).where(shift_budgets.c.shift_code == code).with_for_update()
        ).mappings().first()
        if row["frame_limit"] != frame_limit:
            if frame_limit < row["frames_debited"]:
                raise ValueError("额度不得低于该班次已扣除的返工帧数")
            connection.execute(shift_budgets.update().where(
                shift_budgets.c.shift_code == code,
            ).values(frame_limit=frame_limit, updated_at_ms=now_ms()))
            record(connection, actor, Action.SHIFT_LIMIT, code)
        return shift_view(connection.execute(
            select(shift_budgets).where(shift_budgets.c.shift_code == code)
        ).mappings().first())


def register_shift(code: str, frame_limit: int | None, actor: str) -> dict:
    with engine.begin() as connection:
        ensure_shift(connection, code, frame_limit)
        record(connection, actor, Action.SHIFT_LIMIT, code)
        return shift_view(connection.execute(
            select(shift_budgets).where(shift_budgets.c.shift_code == code)
        ).mappings().first())


def shift_view(row) -> dict:
    limit = row["frame_limit"]
    debited = row["frames_debited"]
    return {
        "shift_code": row["shift_code"],
        "frame_limit": limit,
        "frames_debited": debited,
        "frames_remaining": None if limit is None else limit - debited,
        "unlimited": limit is None,
    }


def get_shift(code: str) -> dict | None:
    with engine.connect() as connection:
        row = connection.execute(
            select(shift_budgets).where(shift_budgets.c.shift_code == code)
        ).mappings().first()
        return shift_view(row) if row else None


def list_shifts(limit: int, offset: int) -> list[dict]:
    query = select(shift_budgets).order_by(shift_budgets.c.shift_code).limit(limit).offset(offset)
    with engine.connect() as connection:
        return [shift_view(row) for row in connection.execute(query).mappings()]


def list_debits(run_id: str) -> list[dict]:
    with engine.connect() as connection:
        return [
            dict(row) for row in connection.execute(
                select(review_debits).where(review_debits.c.run_id == run_id)
            ).mappings()
        ]


__all__ = [
    "Balance", "debit", "ensure_shift", "existing_review", "get_shift",
    "list_debits", "list_shifts", "lock_balance", "record_review", "register_shift", "set_limit",
    "shift_view",
]
