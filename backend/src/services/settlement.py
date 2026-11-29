from sqlalchemy import select

from src.constants import Action, Outcome, Status
from src.database import engine
from src.domain.inputs import Payload
from src.encoding import checksum, now_ms
from src.models import results, runs
from src.repositories.audit import record
from src.repositories.budgets import (
    Balance, debit, ensure_shift, existing_review, lock_balance, record_review,
)


def _balance_view(balance: Balance | None) -> dict | None:
    if balance is None:
        return None
    return {
        "shift_code": balance.shift,
        "frame_limit": balance.frame_limit,
        "frames_debited_before": balance.debited_before,
        "frames_remaining_before": balance.remaining_before,
        "unlimited": balance.is_unlimited,
    }


def build_evidence(payload: Payload, analysis: dict, balance: Balance | None,
                    outcome: str, frames_debited: int) -> dict:
    plan = analysis.get("plan")
    evidence = {
        "outcome": outcome,
        "shift_code": payload.shift_code(),
        "analysis": {
            "initial_blockers": analysis["initial_blockers"],
            "initial_deadlocks": analysis["initial_deadlocks"],
            "protected_masters": analysis["protected_masters"],
        },
        "plan": plan,
        "frame_limit": None if balance is None else balance.frame_limit,
        "frames_required": analysis.get("required_frames") or 0,
        "frames_debited": frames_debited,
        "balance_before": _balance_view(balance),
    }
    if outcome == Outcome.RESOLVED:
        evidence["rolled_back"] = [
            {"transaction": item["transaction"], "frames_debited": item["frames_debited"]}
            for item in (plan or {}).get("rolled_back", [])
        ]
        evidence["retry_schedule"] = (plan or {}).get("retry_schedule", [])
        evidence["granted"] = (plan or {}).get("granted", [])
        evidence["final_holdings"] = (plan or {}).get("final_holdings", [])
    elif outcome == Outcome.UNSOLVABLE:
        evidence["unsolvable"] = analysis.get("unsolvable")
    elif outcome == Outcome.INSUFFICIENT:
        evidence["shortfall"] = (analysis.get("required_frames") or 0) - (
            balance.remaining_before if balance and balance.remaining_before is not None else 0
        )
        evidence["rolled_back"] = []
        # The affordable-only proposal is never applied; it stays under plan for review.
    return evidence


def decide(analysis: dict, balance: Balance | None) -> tuple[str, int]:
    """Split unsolvable from insufficient; neither outcome is ever debited."""
    if analysis.get("plan") is None:
        return Outcome.UNSOLVABLE, 0
    required = analysis.get("required_frames") or 0
    if balance is None:
        return Outcome.RESOLVED, 0
    if not balance.allows(required):
        return Outcome.INSUFFICIENT, 0
    return Outcome.RESOLVED, required


def settle(run_id: str, claim: str, actor: str, payload: Payload, analysis: dict) -> bool:
    """Commit arrangement and debit together, exactly once per review.

    The run row is locked first, then the shared shift budget row, so concurrent
    reviews for one shift serialize and each is judged on the balance at the
    moment its arrangement takes effect. Finishing the run, inserting the
    evidence and debiting the shift happen in one transaction; a publish retry
    that no longer owns the claim returns False instead of charging again, and
    the ``review_debits`` row keyed by run id is a second guard so the same
    review can never be debited twice.
    """
    with engine.begin() as connection:
        run = connection.execute(
            select(runs).where(
                runs.c.id == run_id, runs.c.claim == claim, runs.c.status == Status.RUNNING,
            ).with_for_update()
        ).mappings().first()
        if run is None:
            return False

        previous = existing_review(connection, run_id)
        if previous is None:
            code = payload.shift_code()
            balance = None
            if code is not None:
                ensure_shift(connection, code, payload.declared_frame_limit())
                balance = lock_balance(connection, code)
            outcome, frames = decide(analysis, balance)
            evidence = build_evidence(payload, analysis, balance, outcome, frames)
            if frames:
                debit(connection, code, frames)
            record_review(connection, run_id, code, frames, outcome, evidence)
        else:
            evidence = previous["evidence"]

        connection.execute(runs.update().where(runs.c.id == run_id).values(
            status=Status.SUCCEEDED, finished_at_ms=now_ms(), claim=None, lease_at_ms=None,
            error=None,
        ))
        if connection.execute(
            select(results.c.run_id).where(results.c.run_id == run_id)
        ).first() is None:
            connection.execute(results.insert().values(
                run_id=run_id, checksum=checksum(evidence), evidence=evidence,
            ))
        record(connection, actor, Action.COMPLETE, run_id)
        return True
