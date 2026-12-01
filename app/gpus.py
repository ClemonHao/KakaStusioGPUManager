"""Dedicated ComfyUI cards and opportunistic shared-card eligibility. Not a resource lock."""
from __future__ import annotations

import csv
import io
import math
import subprocess
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import GPUDevice, Settings, read_secret
from .nvidia import run_nvidia_smi


class HardwareSample(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    gpu_uuid: str
    status: Literal["online", "offline", "unknown"]
    name: str | None = Field(default=None, max_length=256)
    utilization_percent: float | None = Field(default=None, ge=0, le=100)
    memory_total_mib: float | None = Field(default=None, ge=0)
    memory_used_mib: float | None = Field(default=None, ge=0)
    temperature_c: float | None = Field(default=None, ge=-40, le=200)
    observed_at: float
    error_code: str | None = Field(default=None, max_length=64)
    mock: bool = False

    @model_validator(mode="after")
    def validate_memory(self):
        if self.memory_used_mib is not None and self.memory_total_mib is not None and self.memory_used_mib > self.memory_total_mib:
            raise ValueError("GPU used memory exceeds total")
        return self


def unavailable(gpu_uuid: str, error: str, *, status="unknown") -> HardwareSample:
    return HardwareSample(gpu_uuid=gpu_uuid, status=status, observed_at=time.time(), error_code=error)


def probe_nvidia_smi(gpu_uuid: str, timeout: float) -> HardwareSample:
    arguments = [f"--id={gpu_uuid}",
               "--query-gpu=uuid,name,utilization.gpu,memory.total,memory.used,temperature.gpu",
               "--format=csv,noheader,nounits"]
    try:
        result = run_nvidia_smi(arguments, timeout)
    except FileNotFoundError:
        return unavailable(gpu_uuid, "nvidia_smi_unavailable")
    except subprocess.TimeoutExpired:
        return unavailable(gpu_uuid, "gpu_probe_timeout")
    except OSError:
        return unavailable(gpu_uuid, "gpu_probe_unavailable")
    if result.returncode:
        return unavailable(gpu_uuid, "gpu_probe_failed")
    try:
        rows = list(csv.reader(io.StringIO(result.stdout), skipinitialspace=True))
        if len(rows) != 1 or len(rows[0]) != 6 or rows[0][0].strip() != gpu_uuid:
            raise ValueError("GPU identity mismatch")
        uuid, name, utilization, total, used, temperature = (v.strip() for v in rows[0])

        def number(value):
            if value in {"N/A", "[N/A]", "[Not Supported]", "Not Supported"}:
                return None
            parsed = float(value)
            if not math.isfinite(parsed):
                raise ValueError("Invalid metric")
            return parsed

        return HardwareSample(gpu_uuid=uuid, status="online", name=name,
            utilization_percent=number(utilization), memory_total_mib=number(total),
            memory_used_mib=number(used), temperature_c=number(temperature), observed_at=time.time())
    except (ValueError, csv.Error):
        return unavailable(gpu_uuid, "invalid_gpu_sample")


class GPUMonitorService:
    def __init__(self, settings: Settings, transport=None):
        self.settings, self.transport = settings, transport
        self._idle = {}
        self._idle_lock = threading.Lock()

    def _http(self):
        return httpx.Client(timeout=self.settings.gpu_probe_timeout_seconds, trust_env=False,
                            follow_redirects=False, transport=self.transport)

    def hardware(self, gpu: GPUDevice, *, local_only=False) -> HardwareSample:
        monitor = gpu.monitor
        if monitor is None:
            return unavailable(gpu.gpu_uuid, "hardware_monitor_not_configured")
        if monitor.source == "mock":
            if not self.settings.mock_api_enabled:
                return unavailable(gpu.gpu_uuid, "mock_disabled")
            return HardwareSample(gpu_uuid=gpu.gpu_uuid, status=monitor.mock_status,
                                  name="Mock GPU", observed_at=time.time(), mock=True,
                                  utilization_percent=monitor.mock_utilization_percent,
                                  memory_total_mib=monitor.mock_memory_total_mib,
                                  memory_used_mib=monitor.mock_memory_used_mib)
        if monitor.source == "nvidia_smi":
            return probe_nvidia_smi(gpu.gpu_uuid, self.settings.gpu_probe_timeout_seconds)
        if local_only:
            return unavailable(gpu.gpu_uuid, "agent_requires_local_monitor")
        try:
            with self._http() as connection:
                response = connection.get(monitor.agent_url.rstrip("/") + "/internal/gpus/" + quote(gpu.gpu_uuid, safe=""),
                    headers={"Authorization": "Bearer " + read_secret(monitor.token_file)})
            if response.status_code != 200:
                return unavailable(gpu.gpu_uuid, "agent_request_rejected")
            sample = HardwareSample.model_validate(response.json())
            if sample.gpu_uuid != gpu.gpu_uuid:
                return unavailable(gpu.gpu_uuid, "gpu_identity_mismatch")
            if sample.mock and not self.settings.mock_api_enabled:
                return unavailable(gpu.gpu_uuid, "mock_sample_rejected")
            if not -5 <= time.time() - sample.observed_at <= self.settings.gpu_sample_max_age_seconds:
                return unavailable(gpu.gpu_uuid, "stale_gpu_sample")
            # Remote error messages are not trusted diagnostic text.
            if sample.status != "online":
                sample.error_code = "remote_gpu_unavailable"
            return sample
        except httpx.HTTPError:
            return unavailable(gpu.gpu_uuid, "agent_unreachable", status="offline")
        except (ValueError, OSError):
            return unavailable(gpu.gpu_uuid, "invalid_agent_sample")

    def inspect(self, gpu: GPUDevice) -> dict:
        result = {"id": gpu.id, "node_id": gpu.node_id, "gpu_uuid": gpu.gpu_uuid,
                  "mode": gpu.mode, "binding": {"configured": gpu.comfyui_url is not None, "verified": False},
                  "status": "disabled", "source": None, "observed_at": time.time(),
                  "hardware": None, "queue": None, "error_code": None,
                  "dispatch_eligible": False, "eligibility_reason": "disabled",
                  "idle_for_seconds": 0,
                  # Monitoring is read-only. A probe is NOT a resource reservation.
                  "dispatch_enabled": False, "scheduler_integrated": False}
        if not gpu.enabled:
            self._reset_idle(gpu.id)
            return result
        result["source"] = "comfyui_queue"
        if gpu.monitor:
            result["hardware"] = self.hardware(gpu).model_dump()
        if not gpu.comfyui_url:
            self._reset_idle(gpu.id)
            result.update(status="unbound", source=gpu.monitor.source if gpu.monitor else None,
                          eligibility_reason="comfyui_not_bound")
            return result
        try:
            with self._http() as connection:
                response = connection.get(gpu.comfyui_url.rstrip("/") + "/queue")
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get("queue_running"), list) or not isinstance(data.get("queue_pending"), list):
                raise ValueError("Invalid queue")
            running, pending = len(data["queue_running"]), len(data["queue_pending"])
            result.update(status="busy" if running or pending else "idle",
                          queue={"running": running, "pending": pending}, observed_at=time.time())
            if result["hardware"] and result["hardware"]["status"] != "online":
                result.update(status="unknown", error_code="hardware_monitor_unavailable")
        except httpx.RequestError:
            result.update(status="offline", error_code="comfyui_unreachable")
        except (httpx.HTTPStatusError, ValueError):
            result.update(status="unknown", error_code="invalid_comfyui_queue")
        if gpu.mode == "shared":
            self._shared_eligibility(gpu, result)
        else:
            result["dispatch_eligible"] = result["status"] == "idle"
            result["eligibility_reason"] = "comfyui_queue_idle" if result["dispatch_eligible"] else "comfyui_not_idle"
        return result

    def _reset_idle(self, gpu_id):
        with self._idle_lock:
            self._idle.pop(gpu_id, None)

    def _shared_eligibility(self, gpu, result):
        sample, policy = result["hardware"], gpu.shared_policy
        reason = None
        if result["status"] != "idle":
            reason = "comfyui_not_idle"
        elif not sample or sample["status"] != "online":
            reason = "hardware_monitor_unavailable"
        elif any(sample[k] is None for k in ("utilization_percent", "memory_total_mib", "memory_used_mib")):
            reason = "hardware_metrics_missing"
        elif not -5 <= time.time() - sample["observed_at"] <= self.settings.gpu_sample_max_age_seconds:
            reason = "stale_gpu_sample"
        elif sample["utilization_percent"] > policy.max_utilization_percent:
            reason = "normal_workload_busy"
        elif sample["memory_used_mib"] > policy.max_memory_used_mib:
            reason = "normal_workload_memory_in_use"
        elif sample["memory_total_mib"] - sample["memory_used_mib"] < policy.min_memory_free_mib:
            reason = "insufficient_free_memory"
        if reason:
            self._reset_idle(gpu.id)
            result.update(eligibility_reason=reason)
            if result["status"] == "idle":
                result["status"] = "unknown" if reason in ("hardware_metrics_missing", "stale_gpu_sample") else "busy"
            return
        now = time.monotonic()
        signature = (gpu.gpu_uuid, gpu.comfyui_url, policy.model_dump_json())
        max_gap = min(self.settings.gpu_sample_max_age_seconds, self.settings.gpu_monitor_poll_seconds * 3)
        with self._idle_lock:
            previous = self._idle.get(gpu.id)
            if not previous or previous[3] != signature or now - previous[1] > max_gap:
                previous = (now, now, sample["observed_at"], signature)
                self._idle[gpu.id] = previous
            elif sample["observed_at"] <= previous[2]:
                result.update(status="waiting_idle", eligibility_reason="awaiting_new_sample")
                return
            else:
                self._idle[gpu.id] = (previous[0], now, sample["observed_at"], signature)
            elapsed = max(0, now - previous[0])
        eligible = elapsed >= policy.idle_seconds
        result.update(status="idle" if eligible else "waiting_idle", dispatch_eligible=eligible,
                      idle_for_seconds=round(elapsed, 3),
                      eligibility_reason="shared_gpu_idle" if eligible else "idle_window_not_reached")

    def list(self, *, node_id=None, mode=None):
        selected = [g for g in self.settings.gpus if (node_id is None or node_id == g.node_id) and (mode is None or mode == g.mode)]
        # One unresponsive GPU should not serialize all other probes.
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(selected)))) as pool:
            return list(pool.map(self.inspect, selected))
