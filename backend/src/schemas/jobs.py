from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from src.domain.inputs import Code, Frames, Payload


class BatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    label: str = Field(min_length=1, max_length=100)
    data: Payload


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_id: UUID


class ShiftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    shift_code: Code
    rework_frame_limit: Frames | None = None
