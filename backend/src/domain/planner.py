from dataclasses import dataclass, field

from .inputs import Render
from .lock_state import LockState
from .wait_graph import deadlock_components


SEARCH_STEP_LIMIT = 100_000


@dataclass
class Rollback:
    transaction: str
    started_ms: int
    protected_priority: int
    rendered_frames: int
    frames_debited: int
    resource: str
    mode: str
    waiting_since_ms: int
    deadlock_component: list[str]
    released_resources: list[str]

    def as_record(self) -> dict:
        return {
            "transaction": self.transaction,
            "started_ms": self.started_ms,
            "protected_priority": self.protected_priority,
            "rendered_frames": self.rendered_frames,
            "frames_debited": self.frames_debited,
            "resource": self.resource,
            "mode": self.mode,
            "waiting_since_ms": self.waiting_since_ms,
            "deadlock_component": self.deadlock_component,
            "released_resources": self.released_resources,
        }


@dataclass
class Plan:
    rollbacks: list[Rollback] = field(default_factory=list)
    grants: list[dict] = field(default_factory=list)
    remaining_blockers: dict = field(default_factory=dict)
    remaining_deadlocks: list[list[str]] = field(default_factory=list)
    final_holdings: list[dict] = field(default_factory=list)

    @property
    def required_frames(self) -> int:
        return sum(item.frames_debited for item in self.rollbacks)

    def retry_schedule(self) -> list[dict]:
        """FIFO retry order; each entry names the final holders it must wait out."""
        holders_by_resource: dict[str, set[str]] = {}
        for holding in self.final_holdings:
            holders_by_resource.setdefault(holding["resource"], set()).add(holding["transaction"])
        ordered = sorted(self.rollbacks, key=lambda item: (item.waiting_since_ms, item.transaction))
        schedule = []
        for position, item in enumerate(ordered, start=1):
            blockers = sorted(
                transaction
                for transaction in holders_by_resource.get(item.resource, ())
                if transaction != item.transaction
            )
            schedule.append({
                "order": position,
                "transaction": item.transaction,
                "resource": item.resource,
                "mode": item.mode,
                "waiting_since_ms": item.waiting_since_ms,
                "frames_debited": item.frames_debited,
                "retry_after": blockers,
            })
        return schedule

    def as_record(self) -> dict:
        return {
            "rolled_back": [item.as_record() for item in self.rollbacks],
            "retry_schedule": self.retry_schedule(),
            "granted": self.grants,
            "remaining_blockers": self.remaining_blockers,
            "remaining_deadlocks": self.remaining_deadlocks,
            "final_holdings": self.final_holdings,
            "required_frames": self.required_frames,
        }


def snapshot_holdings(state: LockState) -> list[dict]:
    return [
        {"resource": resource, "transaction": transaction, "mode": mode}
        for resource, holders in sorted(state.holders.items())
        for transaction, mode in sorted(holders.items())
    ]


def assign_grants(state: LockState) -> list[dict]:
    """Grant every request that can proceed; a grant never creates a new cycle."""
    granted = []
    while True:
        transaction = state.first_grantable()
        if transaction is None:
            return granted
        granted.append(state.grant(transaction))


def rank(render: Render) -> tuple:
    """Documented victim preference: lower protection, fewer frames, later start."""
    return (render.protected_priority, render.rendered_frames, -render.started_ms, render.transaction)


def derive(initial: LockState, removed: frozenset[str]) -> tuple[LockState, list[dict]]:
    state = initial.clone()
    for transaction in removed:
        state.rollback(transaction)
    return state, assign_grants(state)


def _search(initial: LockState, renders: dict[str, Render], protected: set[str]):
    """Exact minimum-frame feedback search over the whole wait graph.

    A rollback is never beneficial unless its transaction sits on a cycle, so
    only cycle members are branched on. Grants have no outgoing wait edge and
    therefore cannot create a cycle; deriving the state from the rolled-back set
    and granting eagerly is deterministic. Returns (frames, preferences, order)
    or None when a cycle is entirely delivery-protected.
    """
    memo: dict[frozenset[str], tuple[int, tuple, tuple] | None] = {}
    state_cache: dict[frozenset[str], tuple[list[list[str]], dict]] = {}
    steps = [0]
    exhausted = [False]

    def analyse(removed: frozenset[str]):
        if removed not in state_cache:
            state, _ = derive(initial, removed)
            blockers = state.blockers()
            state_cache[removed] = (deadlock_components(blockers), blockers)
        return state_cache[removed]

    def visit(removed: frozenset[str]):
        if exhausted[0] or removed in memo:
            return memo.get(removed)
        steps[0] += 1
        if steps[0] > SEARCH_STEP_LIMIT:
            exhausted[0] = True
            return None
        cycles, _ = analyse(removed)
        if not cycles:
            memo[removed] = (0, (), ())
            return memo[removed]
        cycle = cycles[0]
        eligible = sorted(transaction for transaction in cycle if transaction not in protected)
        if not eligible:
            memo[removed] = None
            return None
        best = None
        for transaction in eligible:
            sub = visit(removed | {transaction})
            if sub is None:
                continue
            render = renders[transaction]
            candidate = (
                render.rendered_frames + sub[0],
                (rank(render), *sub[1]),
                (transaction, *sub[2]),
            )
            if best is None or (candidate[0], candidate[1]) < (best[0], best[1]):
                best = candidate
        memo[removed] = best
        return best

    result = visit(frozenset())
    if exhausted[0]:
        return _greedy(initial, renders, protected)
    return result


def _greedy(initial: LockState, renders: dict[str, Render], protected: set[str]):
    removed: set[str] = set()
    order: list[str] = []
    preferences: list[tuple] = []
    state, _ = derive(initial, frozenset())
    while True:
        cycles = deadlock_components(state.blockers())
        if not cycles:
            return sum(renders[tx].rendered_frames for tx in order), tuple(preferences), tuple(order)
        cycle = cycles[0]
        eligible = sorted(transaction for transaction in cycle if transaction not in protected)
        if not eligible:
            return None
        pick = min(eligible, key=lambda transaction: rank(renders[transaction]))
        removed.add(pick)
        order.append(pick)
        preferences.append(rank(renders[pick]))
        state, _ = derive(initial, frozenset(removed))


def build_plan(state: LockState, renders: dict[str, Render], protected: set[str]) -> Plan | None:
    """Cheapest (fewest rework frames) plan; ties follow the victim preference.

    Returns None when a deadlock component has no rollback-eligible master, i.e.
    every member of that cycle is a named delivery-protected master.
    """
    result = _search(state, renders, protected)
    if result is None:
        return None
    _, preferences, order = result

    rollbacks: list[Rollback] = []
    for position, transaction in enumerate(order, start=1):
        # Same derivation as the search: roll back exactly this prefix, then grant.
        before, _ = derive(state, frozenset(order[:position - 1]))
        cycles = deadlock_components(before.blockers())
        component = next(
            (group for group in cycles if transaction in group),
            [transaction],
        )
        request = before.pending[transaction]
        render = renders[transaction]
        released = before.rollback(transaction)
        rollbacks.append(Rollback(
            transaction=transaction,
            started_ms=render.started_ms,
            protected_priority=render.protected_priority,
            rendered_frames=render.rendered_frames,
            frames_debited=render.rendered_frames,
            resource=request.resource,
            mode=request.mode,
            waiting_since_ms=request.waiting_since_ms,
            deadlock_component=list(component),
            released_resources=released,
        ))

    final, grants = derive(state, frozenset(order))
    blockers = final.blockers()
    return Plan(
        rollbacks=rollbacks,
        grants=grants,
        remaining_blockers=blockers,
        remaining_deadlocks=deadlock_components(blockers),
        final_holdings=snapshot_holdings(final),
    )


def diagnose(state: LockState, protected: set[str]) -> dict:
    """Snapshot after grants, used to explain an unsolvable review."""
    trial, grants = derive(state, frozenset())
    blockers = trial.blockers()
    cycles = deadlock_components(blockers)
    return {
        "granted": grants,
        "remaining_blockers": blockers,
        "remaining_deadlocks": cycles,
        "final_holdings": snapshot_holdings(trial),
        "protected_deadlocks": [
            group for group in cycles if all(transaction in protected for transaction in group)
        ],
    }
