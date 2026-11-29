from .inputs import Payload
from .lock_state import LockState
from .planner import build_plan, diagnose
from .wait_graph import deadlock_components


def compute(payload: Payload) -> dict:
    """Deterministic replay: locate cycles and build the cheapest rollback plan.

    Budget accounting is deliberately excluded here; it needs the shared shift
    balance at the moment the arrangement takes effect and is settled in one
    transaction by the repository layer.
    """
    state = LockState(payload.holdings, payload.requests)
    renders = {render.transaction: render for render in payload.renders}
    protected = payload.protected_transactions()

    initial_blockers = state.blockers()
    initial_cycles = deadlock_components(initial_blockers)
    plan = build_plan(state, renders, protected)

    return {
        "initial_blockers": initial_blockers,
        "initial_deadlocks": initial_cycles,
        "protected_masters": sorted(protected),
        "plan": plan.as_record() if plan is not None else None,
        "required_frames": plan.required_frames if plan is not None else None,
        "unsolvable": None if plan is not None else diagnose(
            LockState(payload.holdings, payload.requests), protected,
        ),
    }
