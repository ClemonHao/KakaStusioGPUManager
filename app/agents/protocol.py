from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from app.storage import canonical_json

MAX_MESSAGE_BYTES = 262144


def identity(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.exists():
        key = Ed25519PrivateKey.generate()
        raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
        descriptor,name=tempfile.mkstemp(prefix='.identity-',dir=path.parent)
        try:
            with os.fdopen(descriptor,'wb') as stream:
                stream.write(raw);stream.flush();os.fsync(stream.fileno())
            try:os.link(name,path)
            except FileExistsError:pass
        finally:Path(name).unlink(missing_ok=True)
    return Ed25519PrivateKey.from_private_bytes(path.read_bytes())


def public(key):
    return base64.b64encode(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()


def fingerprint(public_key):
    raw = base64.b64decode(public_key, validate=True)
    Ed25519PublicKey.from_public_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def sign(key, body):
    return {**body, 'signature': base64.b64encode(key.sign(canonical_json(body))).decode()}


def verify(public_key, message):
    if not isinstance(message, dict):
        raise ValueError('Invalid message')
    body = {k: v for k, v in message.items() if k != 'signature'}
    signature = base64.b64decode(message['signature'], validate=True)
    Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key, validate=True)).verify(signature, canonical_json(body))
    return body


def decode(raw):
    if not isinstance(raw, str) or len(raw.encode()) > MAX_MESSAGE_BYTES:
        raise ValueError('Message too large')
    return json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Invalid number')))
