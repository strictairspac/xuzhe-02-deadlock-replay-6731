from collections import defaultdict
from typing import Annotated, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


Code = Annotated[str, Field(min_length=1, max_length=48, pattern=r"^[A-Z0-9][A-Z0-9_-]*$")]
LockMode = Literal["S", "X"]
Frames = Annotated[int, Field(ge=0, le=1_000_000_000)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Render(Record):
    transaction: Code
    started_ms: int = Field(ge=0, le=86_400_000)
    protected_priority: int = Field(ge=0, le=9)
    rendered_frames: int = Field(ge=0, le=1_000_000)
    must_deliver: bool = Field(
        False,
        validation_alias=AliasChoices(
            "must_deliver", "delivery_protected", "protected", "keep_delivery",
        ),
        description="点名保交付的母版；本次复盘不得回滚该事务。",
    )


class Shift(Record):
    code: Code = Field(
        validation_alias=AliasChoices("code", "shift_code", "name", "id"),
        description="发片班次标识；同班次的字幕死锁复盘共用返工额度。",
    )
    rework_frame_limit: Frames | None = Field(
        None,
        validation_alias=AliasChoices(
            "rework_frame_limit", "frame_limit", "rework_budget", "frame_budget", "budget_frames",
        ),
        description="本班次的返工帧数上限；首次登记后以已登记的额度为准。",
    )


class Holding(Record):
    transaction: Code
    resource: Code
    mode: LockMode


class Request(Holding):
    waiting_since_ms: int = Field(ge=0, le=86_400_000)


class Payload(Record):
    renders: list[Render] = Field(min_length=1, max_length=64)
    holdings: list[Holding] = Field(max_length=256)
    requests: list[Request] = Field(max_length=64)
    shift: Shift | Code | None = Field(
        None,
        validation_alias=AliasChoices("shift", "release_shift"),
        description="班次对象，或已登记班次的标识。",
    )
    rework_frame_limit: Frames | None = Field(
        None,
        validation_alias=AliasChoices(
            "rework_frame_limit", "frame_limit", "rework_budget", "frame_budget", "budget_frames",
        ),
        description="随快照声明的班次返工上限；与班次对象二选一或一致。",
    )
    protected_masters: list[Code] = Field(
        default_factory=list,
        max_length=64,
        validation_alias=AliasChoices(
            "protected_masters", "must_deliver", "delivery_holds", "protected_transactions",
        ),
        description="点名保交付的母版事务；与每个渲染的 must_deliver 标记等价。",
    )

    @model_validator(mode="after")
    def verify_snapshot(self) -> "Payload":
        by_transaction = {row.transaction: row for row in self.renders}
        if len(by_transaction) != len(self.renders):
            raise ValueError("每个字幕事务只能定义一次")

        shift = self.shift
        if isinstance(shift, str):
            shift = Shift(code=shift)
        if shift is not None:
            if self.rework_frame_limit is not None:
                if shift.rework_frame_limit is None:
                    shift.rework_frame_limit = self.rework_frame_limit
                elif shift.rework_frame_limit != self.rework_frame_limit:
                    raise ValueError("班次对象与顶层声明的返工额度不一致")
        elif self.rework_frame_limit is not None:
            raise ValueError("返工额度必须绑定到发片班次")
        self.shift = shift

        protected = set(self.protected_masters)
        unknown = protected - by_transaction.keys()
        if unknown:
            raise ValueError(f"点名保交付的事务未登记: {', '.join(sorted(unknown))}")

        locked = defaultdict(dict)
        for holder in self.holdings:
            existing = locked[holder.resource]
            if holder.transaction not in by_transaction or holder.transaction in existing:
                raise ValueError("持锁事务未登记，或对同一个资源重复持锁")
            if existing and (holder.mode == "X" or "X" in existing.values()):
                raise ValueError("快照中同一个资源存在不兼容的已授予锁")
            existing[holder.transaction] = holder.mode
        waiting = set()
        for request in self.requests:
            tx = by_transaction.get(request.transaction)
            if tx is None or tx.started_ms > request.waiting_since_ms:
                raise ValueError("锁请求必须属于已启动的字幕事务")
            if request.transaction in waiting:
                raise ValueError("每个字幕事务最多有一条挂起请求")
            waiting.add(request.transaction)
            existing = locked[request.resource].get(request.transaction)
            if existing is not None and (existing, request.mode) != ("S", "X"):
                raise ValueError("已有资源仅允许从共享锁升级为独占锁")
        return self

    def protected_transactions(self) -> set[str]:
        return {row.transaction for row in self.renders if row.must_deliver} | set(self.protected_masters)

    def shift_code(self) -> str | None:
        return self.shift.code if self.shift is not None else None

    def declared_frame_limit(self) -> int | None:
        return self.shift.rework_frame_limit if self.shift is not None else None
