from collections import defaultdict

from .inputs import Holding, LockMode, Request


def conflict(left: LockMode, right: LockMode) -> bool:
    return left == "X" or right == "X"


class LockState:
    def __init__(self, holdings: list[Holding], requests: list[Request]):
        self.holders: dict[str, dict[str, LockMode]] = defaultdict(dict)
        for holding in holdings:
            self.holders[holding.resource][holding.transaction] = holding.mode
        ordered = sorted(requests, key=lambda item: (item.waiting_since_ms, item.transaction))
        self.pending = {item.transaction: item for item in ordered}

    def clone(self) -> "LockState":
        duplicate = object.__new__(LockState)
        duplicate.holders = defaultdict(dict, {
            resource: dict(holders) for resource, holders in self.holders.items()
        })
        duplicate.pending = dict(self.pending)
        return duplicate

    def blockers(self) -> dict[str, list[dict]]:
        queue_ahead = defaultdict(list)
        edges = {}
        for tx, request in self.pending.items():
            resource = request.resource
            blockers = [
                {"transaction": holder, "reason": "holding"}
                for holder, mode in self.holders[resource].items()
                if holder != tx and conflict(mode, request.mode)
            ]
            blockers.extend(
                {"transaction": earlier.transaction, "reason": "queue"}
                for earlier in queue_ahead[resource]
                if conflict(earlier.mode, request.mode)
            )
            queue_ahead[resource].append(request)
            edges[tx] = sorted(blockers, key=lambda row: (row["transaction"], row["reason"]))
        return edges

    def first_grantable(self) -> str | None:
        edges = self.blockers()
        return next((tx for tx in self.pending if not edges[tx]), None)

    def grant(self, transaction: str) -> dict:
        request = self.pending.pop(transaction)
        self.holders[request.resource][transaction] = request.mode
        return request.model_dump()

    def rollback(self, transaction: str) -> list[str]:
        self.pending.pop(transaction, None)
        return sorted(
            resource
            for resource, holders in self.holders.items()
            if holders.pop(transaction, None) is not None
        )
