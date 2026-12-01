import re

import pytest
from sqlalchemy import select

import app.storage as storage
from app.models import Artifact, Attempt
from app.schemas import JobCreate


def identity():
    return dict(client_id="kaka-studio", job_id="job-01", attempt_id="attempt-01",
                original_name="同名结果.json", actor_id="hao",
                created_at="2026-11-30T01:02:03.123456Z")


def test_same_name_time_actor_still_unique():
    keys = {storage.make_storage_key(**identity(), nonce=storage.secrets.token_hex(32)) for _ in range(1000)}
    assert len(keys) == 1000
    assert all(re.fullmatch(r"results/v1/kaka-studio/2026/11/30/([a-f0-9]{2})/\1[a-f0-9]{62}\.json", k) for k in keys)


def test_canonical_key_is_reproducible():
    assert storage.make_storage_key(**identity(), nonce="f" * 64) == storage.make_storage_key(**dict(reversed(list(identity().items()))), nonce="f" * 64)


def test_extension_comes_from_trusted_media_type():
    key = storage.make_storage_key(**identity(), nonce="f" * 64, media_type="video/mp4")
    assert key.endswith(".mp4")
    with pytest.raises(ValueError):
        storage.make_storage_key(**identity(), nonce="f" * 64, media_type="../../shell")


def test_existing_file_never_overwritten(tmp_path):
    local = storage.LocalStorage(tmp_path)
    key = storage.make_storage_key(**identity(), nonce="a" * 64)
    assert local.put_once(key, b"first") == local.put_once(key, b"first")
    with pytest.raises(storage.StorageConflict):
        local.put_once(key, b"different")
    assert local.path(key).read_bytes() == b"first"
    assert not list(tmp_path.rglob(".upload-*"))


@pytest.mark.parametrize("key", ["../escape", "/absolute", "x/../../escape", "x\\escape"])
def test_path_traversal_rejected(tmp_path, key):
    with pytest.raises(ValueError):
        storage.LocalStorage(tmp_path).path(key)


def test_symlink_escape_rejected(tmp_path):
    root = tmp_path / "files"
    local = storage.LocalStorage(root)
    (root / "escape").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        local.path("escape/secret")


def test_database_collision_regenerates_key(service, payload, monkeypatch):
    first = service.create("kaka-studio", JobCreate.model_validate(payload))
    for _ in range(2):
        service.tick_inline()
    with service.sessions() as session:
        existing_key = session.scalar(select(Artifact)).storage_key
    payload["idempotency_key"] = "different-task-key"
    second = service.create("kaka-studio", JobCreate.model_validate(payload))
    real = storage.make_storage_key
    calls = []

    def collide_once(**kwargs):
        calls.append(kwargs)
        return existing_key if len(calls) == 1 else real(**kwargs)

    monkeypatch.setattr(storage, "make_storage_key", collide_once)
    service.tick_inline()
    service.tick_inline()
    assert len(calls) == 2
    with service.sessions() as session:
        rows = session.scalars(select(Artifact)).all()
        assert len(rows) == 2
        assert len({r.storage_key for r in rows}) == 2
        assert {r.job_id for r in rows} == {first["id"], second["id"]}
