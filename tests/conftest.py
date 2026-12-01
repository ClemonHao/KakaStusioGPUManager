import pytest

from app.config import Client, Settings
from app.db import initialize
from app.service import Service


@pytest.fixture
def settings(tmp_path):
    token = tmp_path / "token"
    token.write_text("a" * 64)
    other = tmp_path / "other-token"
    other.write_text("b" * 64)
    return Settings(database_url=f"sqlite:///{tmp_path / 'db.sqlite'}", storage_root=tmp_path / "files",
                    mock_api_enabled=True, poll_seconds=0.1,
                    clients=[Client(id="kaka-studio", token_file=token), Client(id="other", token_file=other)])


@pytest.fixture
def service(settings):
    service = Service(settings)
    initialize(service.engine)
    yield service
    service.engine.dispose()


@pytest.fixture
def payload():
    return {"idempotency_key": "project-01-shot-03-v2", "actor_id": "hao",
            "inputs": {"prompt": "卡卡走入水族馆", "original_name": "同名结果.json"},
            "metadata": {"project_id": "project-01", "shot_id": "shot-03", "revision": 2}}
