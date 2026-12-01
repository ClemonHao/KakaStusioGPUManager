"""Immutable local artifacts. Storage keys are identities, content hashes are checksums."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .models import Artifact

MEDIA_EXTENSIONS = {"application/json": "json", "video/mp4": "mp4", "image/png": "png",
                    "image/jpeg": "jpg", "audio/wav": "wav"}


def canonical_json(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def make_storage_key(*, client_id: str, job_id: str, attempt_id: str,
                     original_name: str, actor_id: str, created_at: str,
                     nonce: str, output_slot: str = "result", media_type: str = "application/json") -> str:
    identity = {
        "version": "v1", "client_id": client_id, "job_id": job_id,
        "attempt_id": attempt_id, "original_name": unicodedata.normalize("NFC", original_name),
        "actor_id": actor_id, "created_at": created_at, "nonce": nonce,
        "output_slot": output_slot,
        "media_type": media_type,
    }
    if not client_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in client_id):
        raise ValueError("unsafe client ID")
    # Only a trusted executor's verified media type may select an extension.
    if media_type not in MEDIA_EXTENSIONS:
        raise ValueError("unsupported media type")
    stamp = datetime.fromisoformat(created_at.replace("Z", "+00:00")).astimezone(timezone.utc)
    digest = hashlib.sha256(canonical_json(identity)).hexdigest()
    return f"results/v1/{client_id}/{stamp:%Y/%m/%d}/{digest[:2]}/{digest}.{MEDIA_EXTENSIONS[media_type]}"


def reserve_artifact(session, *, client_id: str, job_id: str, attempt_id: str,
                     original_name: str, actor_id: str, output_slot: str = "result",
                     media_type: str = "application/json") -> Artifact:
    lookup = select(Artifact).where(Artifact.job_id == job_id, Artifact.attempt_id == attempt_id, Artifact.output_slot == output_slot)
    existing = session.scalar(lookup)
    if existing:
        return existing
    created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    for _ in range(8):
        nonce = secrets.token_hex(32)
        artifact = Artifact(
            id=str(uuid.uuid4()), client_id=client_id, job_id=job_id,
            attempt_id=attempt_id, output_slot=output_slot, actor_id=actor_id,
            original_name=unicodedata.normalize("NFC", original_name), created_at=created_at,
            nonce=nonce, key_version="v1", storage_backend="local",
            storage_key=make_storage_key(client_id=client_id, job_id=job_id, attempt_id=attempt_id,
                                         original_name=original_name, actor_id=actor_id,
                                         created_at=created_at, nonce=nonce, output_slot=output_slot, media_type=media_type),
            media_type=media_type, status="pending",
        )
        try:
            with session.begin_nested():
                session.add(artifact)
                session.flush()
            return artifact
        except IntegrityError:
            existing = session.scalar(lookup)
            if existing:
                return existing
    raise RuntimeError("Could not reserve a unique artifact key")


class StorageConflict(Exception):
    pass


class LocalStorage:
    """The root must be owned by this service; untrusted users must not write it."""
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, key: str) -> Path:
        parts = PurePosixPath(key)
        if parts.is_absolute() or ".." in parts.parts or "\\" in key:
            raise ValueError("unsafe storage key")
        path = self.root.joinpath(*parts.parts)
        if not path.resolve().is_relative_to(self.root):
            raise ValueError("storage key escapes root")
        return path

    def put_once(self, key: str, content: bytes) -> tuple[str, int]:
        """Publish an fsynced file atomically without replacing any existing file."""
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        checksum = hashlib.sha256(content).hexdigest()
        temporary = target.parent / (".upload-" + secrets.token_hex(16))
        try:
            with temporary.open("xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, target)
            except FileExistsError:
                if target.is_symlink() or hashlib.sha256(target.read_bytes()).hexdigest() != checksum:
                    raise StorageConflict("Existing artifact differs; overwrite refused")
            if os.name == 'posix':
                descriptor = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        finally:
            temporary.unlink(missing_ok=True)
        return checksum, len(content)
