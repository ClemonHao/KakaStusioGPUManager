import hashlib

from fastapi.testclient import TestClient

from app.api import create_app
from app.models import Job
from app.schemas import JobCreate

AUTH = {"Authorization": "Bearer " + "a" * 64}
OTHER = {"Authorization": "Bearer " + "b" * 64}


def test_mock_api_end_to_end(service, settings, payload):
    with TestClient(create_app(settings)) as api:
        assert api.post("/v1/jobs", json=payload).status_code == 401
        assert api.get("/health/ready").status_code == 200
        created = api.post("/v1/mock/jobs", json=payload, headers=AUTH)
        assert created.status_code == 202
        job_id = created.json()["id"]
        assert api.post("/v1/mock/jobs", json=payload, headers=AUTH).json()["id"] == job_id
        assert api.get(f"/v1/jobs/{job_id}", headers=OTHER).status_code == 404
        assert api.post("/v1/mock/tick?steps=3", headers=OTHER).json()["processed_steps"] == 0
        api.post("/v1/mock/tick?steps=3", headers=AUTH).raise_for_status()
        result = api.get(f"/v1/jobs/{job_id}", headers=AUTH).json()
        assert result["status"] == "succeeded"
        artifact = result["artifacts"][0]
        response = api.get(artifact["download_url"], headers=AUTH)
        assert hashlib.sha256(response.content).hexdigest() == artifact["content_sha256"]
        assert api.get(artifact["download_url"], headers=OTHER).status_code == 404
        events = api.get(f"/v1/jobs/{job_id}/events", headers=AUTH).json()["items"]
        assert [e["type"] for e in events] == ["job.queued", "job.running", "job.collecting", "job.succeeded"]
        assert events[-1]["data"]["artifacts"][0]["id"] == artifact["id"]
        assert api.get(f"/v1/jobs/{job_id}/events?after=3", headers=AUTH).json()["next_after"] == 4


def test_mock_api_disabled_by_default(service, settings, payload):
    settings.mock_api_enabled = False
    with TestClient(create_app(settings)) as api:
        assert api.post("/v1/mock/jobs", json=payload, headers=AUTH).status_code == 404
        assert api.post("/v1/mock/tick", headers=AUTH).status_code == 404


def test_comfyui_fails_closed(service, settings, payload):
    settings.backend = "comfyui"
    with TestClient(create_app(settings)) as api:
        assert api.get("/health/ready").status_code == 503
        assert api.post("/v1/jobs", json=payload, headers=AUTH).status_code == 503


def test_path_and_unknown_fields_rejected(service, settings, payload):
    with TestClient(create_app(settings)) as api:
        payload["inputs"]["original_name"] = "../../file.json"
        assert api.post("/v1/jobs", json=payload, headers=AUTH).status_code == 422
        payload["inputs"]["original_name"] = "file.json"
        payload["callback_url"] = "http://arbitrary-host"
        assert api.post("/v1/jobs", json=payload, headers=AUTH).status_code == 422
