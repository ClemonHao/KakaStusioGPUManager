"""Executor boundary. Mock is executable; real ComfyUI is deliberately not enabled yet."""
from typing import Protocol


class Executor(Protocol):
    def submit(self, *, job_id: str, attempt: int, inputs: dict) -> str: ...
    def result(self, *, reference: str, inputs: dict) -> dict: ...


class MockExecutor:
    def submit(self, *, job_id: str, attempt: int, inputs: dict) -> str:
        # Deterministic identity: replaying submission does not create a second mock run.
        return f"mock:{job_id}:{attempt}"

    def result(self, *, reference: str, inputs: dict) -> dict:
        return {"mock": True, "executor_ref": reference, "prompt": inputs["prompt"],
                "message": "Mock pipeline output; this is JSON, not a generated video."}


class ComfyUIExecutor:
    def submit(self, **kwargs):
        raise NotImplementedError("Register and validate real workflows and GPU scheduling before enabling ComfyUI")

    def result(self, **kwargs):
        raise NotImplementedError("ComfyUI result collection is not configured")
