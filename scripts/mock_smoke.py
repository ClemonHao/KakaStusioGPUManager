"""Exercise a running API, poll to completion, download and verify its result."""
import argparse
import hashlib
from pathlib import Path
import time
import uuid

import httpx

parser = argparse.ArgumentParser()
parser.add_argument("--url", default="http://127.0.0.1:8080")
parser.add_argument("--token-file", default=".runtime/secrets/api_token")
parser.add_argument("--inline", action="store_true", help="Advance steps via mock tick instead of waiting for a worker")
args = parser.parse_args()
headers = {"Authorization": "Bearer " + Path(args.token_file).read_text().strip()}
with httpx.Client(base_url=args.url, headers=headers, timeout=10, trust_env=False) as client:
    readiness_deadline = time.monotonic() + 30
    while time.monotonic() < readiness_deadline:
        try:
            if client.get("/health/ready").status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    else:
        raise TimeoutError("API did not become ready within 30 seconds")
    body = {"idempotency_key": str(uuid.uuid4()), "actor_id": "smoke-test",
            "inputs": {"prompt": "卡卡工坊 mock 执行", "original_name": "同名结果.json"},
            "metadata": {"project_id": "smoke-project"}}
    response = client.post("/v1/mock/jobs", json=body)
    response.raise_for_status()
    job_id = response.json()["id"]
    duplicate = client.post("/v1/mock/jobs", json=body)
    duplicate.raise_for_status()
    assert duplicate.json()["id"] == job_id
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if args.inline:
            client.post("/v1/mock/tick", params={"steps": 3}).raise_for_status()
        response = client.get(f"/v1/jobs/{job_id}")
        response.raise_for_status()
        result = response.json()
        if result["status"] == "failed":
            raise RuntimeError(result["error_code"])
        if result["status"] == "succeeded":
            artifact = result["artifacts"][0]
            download = client.get(artifact["download_url"])
            download.raise_for_status()
            assert hashlib.sha256(download.content).hexdigest() == artifact["content_sha256"]
            print(f"PASS job={job_id} storage_key={artifact['storage_key']}")
            break
        time.sleep(0.2)
    else:
        raise TimeoutError("Job did not finish within 60 seconds")
