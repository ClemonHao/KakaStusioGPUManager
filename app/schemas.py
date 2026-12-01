from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Workflow(Strict):
    id: Literal["mock-v1"] = "mock-v1"
    version: Literal["1"] = "1"


class Inputs(Strict):
    prompt: str = Field(min_length=1, max_length=4000)
    original_name: str = Field(default="mock-result.json", min_length=1, max_length=255, pattern=r"^[^/\\\x00-\x1f]+\.json$")
    duration_seconds: float = Field(default=0, ge=0, le=300)
    scenario: Literal["success", "fail_once", "fail_always"] = "success"


class JobCreate(Strict):
    idempotency_key: str = Field(min_length=8, max_length=128)
    actor_id: str = Field(min_length=1, max_length=128)
    workflow: Workflow = Field(default_factory=Workflow)
    inputs: Inputs
    metadata: dict[str, str | int] = Field(default_factory=dict, max_length=20)
