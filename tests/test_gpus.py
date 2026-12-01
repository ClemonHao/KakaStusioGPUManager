import json
import subprocess
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import create_app
from app.config import GPUDevice, Settings
from app.gpu_agent import create_gpu_agent
from app.gpus import GPUMonitorService, probe_nvidia_smi

AUTH = {"Authorization": "Bearer " + "a" * 64}


def device(**changes):
    values = {"id": "a1", "node_id": "computer-a", "gpu_uuid": "GPU-A1",
              "mode": "shared", "monitor": {"source": "mock"}, "comfyui_url": "http://comfy-a1:8188"}
    values.update(changes)
    return GPUDevice.model_validate(values)


def test_shared_gpu_can_bind_and_dedicated_cards_still_work():
    assert device().mode == "shared"
    assert device().comfyui_url == "http://comfy-a1:8188"
    with pytest.raises(ValidationError):
        device(monitor=None)
    with pytest.raises(ValidationError):
        device(mode="monitor_only")
    bound = device(id="a2", gpu_uuid="GPU-A2", mode="comfyui", comfyui_url="http://comfy-a2:8188", monitor=None)
    assert bound.mode == "comfyui"
    with pytest.raises(ValidationError):
        device(mode="comfyui", comfyui_url=None)


def test_duplicate_gpu_and_instance_are_rejected(settings):
    data = settings.model_dump()
    data["gpus"] = [device().model_dump(), device(id="different").model_dump()]
    with pytest.raises(ValidationError):
        Settings.model_validate(data)
    data["gpus"] = [device(id=f"a{i}", gpu_uuid=f"GPU-A{i}", mode="comfyui", comfyui_url="http://same:8188").model_dump() for i in (1, 2)]
    with pytest.raises(ValidationError):
        Settings.model_validate(data)


def test_mock_gpu_requires_explicit_enable(settings):
    data = settings.model_dump()
    data.update(gpus=[device().model_dump()], mock_api_enabled=False)
    with pytest.raises(ValidationError):
        Settings.model_validate(data)


def test_single_gpu_api_permissions_and_filtering(settings, service):
    settings.gpus = [device(comfyui_url=None), device(id="b1", node_id="computer-b", gpu_uuid="GPU-B1", comfyui_url=None)]
    with TestClient(create_app(settings)) as api:
        assert api.get("/v1/gpus").status_code == 401
        assert api.get("/v1/gpus", headers=AUTH).status_code == 403
        settings.clients[0].gpu_monitor = True
        data = api.get("/v1/gpus/a1", headers=AUTH).json()
        assert data["mode"] == "shared"
        assert data["status"] == "unbound"
        assert data["hardware"]["mock"] is True
        assert data["dispatch_enabled"] is False
        assert data["binding"]["configured"] is False
        assert len(api.get("/v1/gpus?node_id=computer-a&mode=shared", headers=AUTH).json()["items"]) == 1
        assert api.get("/v1/gpus/no-such-gpu", headers=AUTH).status_code == 404
        assert api.get("/v1/gpus?mode=bad", headers=AUTH).status_code == 422


@pytest.mark.parametrize("running,pending,expected", [([], [], "idle"), ([[1, "p1"]], [], "busy"), ([], [[2, "p2"]], "busy")])
def test_comfy_queue_status(settings, running, pending, expected):
    gpu = device(mode="comfyui", comfyui_url="http://comfy:8188", monitor=None)
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"queue_running": running, "queue_pending": pending})

    data = GPUMonitorService(settings, httpx.MockTransport(handler)).inspect(gpu)
    assert data["status"] == expected
    assert data["queue"] == {"running": len(running), "pending": len(pending)}
    assert data["scheduler_integrated"] is False
    assert seen == ["http://comfy:8188/queue"]


@pytest.mark.parametrize("response", [{}, {"queue_running": None, "queue_pending": []}, ["invalid"]])
def test_invalid_queue_never_means_idle(settings, response):
    gpu = device(mode="comfyui", comfyui_url="http://comfy:8188", monitor=None)
    data = GPUMonitorService(settings, httpx.MockTransport(lambda _: httpx.Response(200, json=response))).inspect(gpu)
    assert data["status"] == "unknown"


def test_comfy_connection_loss_is_offline(settings):
    def fail(request):
        raise httpx.ConnectError("do not leak internal diagnostics", request=request)
    gpu = device(mode="comfyui", comfyui_url="http://comfy:8188", monitor=None)
    data = GPUMonitorService(settings, httpx.MockTransport(fail)).inspect(gpu)
    assert data["status"] == "offline"
    assert "diagnostics" not in json.dumps(data)


def test_empty_queue_with_failed_hardware_probe_is_not_idle(settings):
    gpu = device(mode="comfyui", comfyui_url="http://comfy:8188", monitor={"source": "mock", "mock_status": "offline"})
    result = GPUMonitorService(settings, httpx.MockTransport(lambda _: httpx.Response(200, json={"queue_running": [], "queue_pending": []}))).inspect(gpu)
    assert result["status"] == "unknown"
    assert result["error_code"] == "hardware_monitor_unavailable"


def test_disabled_device_does_not_probe(settings, monkeypatch):
    monitor = GPUMonitorService(settings)
    monkeypatch.setattr(monitor, "hardware", lambda _: pytest.fail("disabled device probed"))
    assert monitor.inspect(device(enabled=False))["status"] == "disabled"


def test_nvidia_smi_selects_only_requested_uuid(monkeypatch):
    def run(command, **options):
        assert command[1] == "--id=GPU-A1"
        assert options["timeout"] == 3
        assert "shell" not in options
        return subprocess.CompletedProcess(command, 0, "GPU-A1, RTX Test, 12, 24576, 10000, 55\n", "")
    monkeypatch.setattr(subprocess, "run", run)
    sample = probe_nvidia_smi("GPU-A1", 3)
    assert sample.status == "online"  # Even low utilization never proves business idleness.
    assert sample.memory_used_mib == 10000
    assert sample.utilization_percent == 12


@pytest.mark.parametrize("output", ["GPU-WRONG, Test, 0, 100, 0, 20", "GPU-A1, Test, nan, 100, 0, 20", "GPU-A1, Test, 0, 100, 101, 20"])
def test_invalid_hardware_metrics_fail_closed(monkeypatch, output):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, output, ""))
    assert probe_nvidia_smi("GPU-A1", 3).status == "unknown"


def test_missing_driver_and_timeout_are_unknown(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError()
    monkeypatch.setattr(subprocess, "run", missing)
    assert probe_nvidia_smi("GPU-A1", 3).error_code == "nvidia_smi_unavailable"
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("nvidia-smi", 3)
    monkeypatch.setattr(subprocess, "run", timeout)
    assert probe_nvidia_smi("GPU-A1", 3).error_code == "gpu_probe_timeout"


def test_unsupported_fields_remain_null(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "GPU-A1, Test, N/A, 100, 0, [Not Supported]", ""))
    sample = probe_nvidia_smi("GPU-A1", 3)
    assert sample.status == "online"
    assert sample.temperature_c is None
    assert sample.utilization_percent is None


@pytest.mark.parametrize("kind", ["valid", "stale", "wrong_uuid", "mock"])
def test_remote_sample_validation(settings, tmp_path, kind):
    token = tmp_path / "node-token"
    token.write_text("c" * 64)
    gpu = device(monitor={"source": "remote", "agent_url": "http://agent:8090", "token_file": token})
    settings.mock_api_enabled = False

    def handler(request):
        assert request.url.path == "/internal/gpus/GPU-A1"
        assert request.headers["Authorization"] == "Bearer " + "c" * 64
        return httpx.Response(200, json={"gpu_uuid": "GPU-WRONG" if kind == "wrong_uuid" else "GPU-A1",
            "status": "online", "observed_at": time.time() - (100 if kind == "stale" else 0), "mock": kind == "mock"})

    result = GPUMonitorService(settings, httpx.MockTransport(handler)).hardware(gpu)
    assert result.status == ("online" if kind == "valid" else "unknown")


def test_read_only_agent_needs_no_database(settings, tmp_path):
    settings.database_url = "postgresql+psycopg://unreachable/database"
    settings.gpus = [device()]
    token = tmp_path / "agent-token"
    token.write_text("c" * 64)
    settings.gpu_agent_token_file = token
    with TestClient(create_gpu_agent(settings)) as api:
        assert api.get("/internal/gpus/GPU-A1").status_code == 401
        auth = {"Authorization": "Bearer " + "c" * 64}
        assert api.get("/internal/gpus/GPU-A1", headers=auth).json()["status"] == "online"
        assert api.get("/internal/gpus/GPU-MISSING", headers=auth).status_code == 404
        assert api.post("/v1/jobs", headers=auth, json={}).status_code == 404


def shared_monitor(settings, monkeypatch, policy=None):
    clock = [100.0]
    monkeypatch.setattr("app.gpus.time.monotonic", lambda: clock[0])
    gpu = device(shared_policy=policy or {"idle_seconds": 10})
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"queue_running": [], "queue_pending": []}))
    return clock, gpu, GPUMonitorService(settings, transport)


def test_shared_idle_window_then_normal_workload_resets(settings, monkeypatch):
    clock, gpu, monitor = shared_monitor(settings, monkeypatch)
    assert monitor.inspect(gpu)["status"] == "waiting_idle"
    clock[0] += 5
    assert monitor.inspect(gpu)["dispatch_eligible"] is False
    clock[0] += 5
    ready = monitor.inspect(gpu)
    assert ready["dispatch_eligible"] is True
    assert ready["status"] == "idle"
    assert ready["dispatch_enabled"] is False  # A candidate is not an actual allocation.
    gpu.monitor.mock_utilization_percent = 80
    assert monitor.inspect(gpu)["eligibility_reason"] == "normal_workload_busy"
    gpu.monitor.mock_utilization_percent = 0
    assert monitor.inspect(gpu)["status"] == "waiting_idle"


@pytest.mark.parametrize("used,total,utilization,reason", [
    (2000, 24576, 0, "normal_workload_memory_in_use"),
    (100, 4096, 0, "insufficient_free_memory"),
    (0, 24576, 70, "normal_workload_busy"),
])
def test_shared_normal_work_must_not_be_dispatched(settings, monkeypatch, used, total, utilization, reason):
    _, gpu, monitor = shared_monitor(settings, monkeypatch, {"idle_seconds": 0})
    gpu.monitor.mock_memory_used_mib = used
    gpu.monitor.mock_memory_total_mib = total
    gpu.monitor.mock_utilization_percent = utilization
    result = monitor.inspect(gpu)
    assert result["dispatch_eligible"] is False
    assert result["eligibility_reason"] == reason


def test_shared_missing_metrics_and_stale_samples_are_not_idle(settings, monkeypatch):
    from app.gpus import HardwareSample
    _, gpu, monitor = shared_monitor(settings, monkeypatch, {"idle_seconds": 0})
    monkeypatch.setattr(monitor, "hardware", lambda _: HardwareSample(gpu_uuid="GPU-A1", status="online", observed_at=time.time()))
    assert monitor.inspect(gpu)["eligibility_reason"] == "hardware_metrics_missing"
    monkeypatch.setattr(monitor, "hardware", lambda _: HardwareSample(gpu_uuid="GPU-A1", status="online", observed_at=time.time()-100,
        utilization_percent=0, memory_total_mib=24576, memory_used_mib=0))
    assert monitor.inspect(gpu)["dispatch_eligible"] is False


def test_shared_observation_gap_restarts_idle_window(settings, monkeypatch):
    clock, gpu, monitor = shared_monitor(settings, monkeypatch)
    monitor.inspect(gpu)
    clock[0] += 100
    assert monitor.inspect(gpu)["status"] == "waiting_idle"
    assert monitor.inspect(gpu)["idle_for_seconds"] == 0


def test_shared_cached_sample_cannot_accumulate_idle_time(settings, monkeypatch):
    clock, gpu, monitor = shared_monitor(settings, monkeypatch)
    sample = monitor.hardware(gpu)
    monkeypatch.setattr(monitor, "hardware", lambda _: sample)
    monitor.inspect(gpu)
    clock[0] += 10
    result = monitor.inspect(gpu)
    assert result["dispatch_eligible"] is False
    assert result["eligibility_reason"] == "awaiting_new_sample"


def test_busy_comfy_queue_blocks_shared_gpu(settings):
    gpu = device(shared_policy={"idle_seconds": 0})
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"queue_running": [[1, "prompt-01"]], "queue_pending": []}))
    result = GPUMonitorService(settings, transport).inspect(gpu)
    assert result["dispatch_eligible"] is False
    assert result["status"] == "busy"
