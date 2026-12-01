import hashlib
import hmac
import time
import uuid

import httpx
from sqlalchemy import or_, select, update

from .config import read_secret
from .models import Delivery, Event
from .storage import canonical_json


def deliver_one(service, transport: httpx.Client | None = None) -> bool:
    stamp, token = time.time(), str(uuid.uuid4())
    with service.sessions.begin() as session:
        delivery = session.scalar(select(Delivery).where(
            or_(Delivery.status == "pending", (Delivery.status == "sending") & (Delivery.lease_until < stamp)),
            Delivery.available_at <= stamp,
        ).order_by(Delivery.available_at).with_for_update(skip_locked=True).limit(1))
        if not delivery:
            return False
        event = session.get(Event, delivery.event_id)
        event_id, client_id = event.id, event.client_id
        payload = {"schema_version": "1", "event_id": event.id, "job_id": event.job_id,
                   "sequence": event.sequence, "type": event.type,
                   "created_at": event.created_at, "data": event.payload}
        delivery.status, delivery.lease_token = "sending", token
        delivery.lease_until = stamp + 30
        delivery.attempts += 1
        attempts = delivery.attempts
    client = next((c for c in service.settings.clients if c.id == client_id), None)
    body = canonical_json(payload)
    status, error = "pending", None
    try:
        if not client or not client.webhook_url or not client.webhook_secret_file:
            raise ValueError("notification target unavailable")
        timestamp = str(int(time.time()))
        signature = hmac.new(read_secret(client.webhook_secret_file).encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        headers = {"Content-Type": "application/json", "X-Event-ID": event_id,
                   "X-Webhook-Timestamp": timestamp, "X-Webhook-Signature": "sha256=" + signature}
        if transport:
            response = transport.post(client.webhook_url, content=body, headers=headers)
        else:
            with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as connection:
                response = connection.post(client.webhook_url, content=body, headers=headers)
        if 200 <= response.status_code < 300:
            status = "sent"
        else:
            error = f"http_{response.status_code}"
    except (httpx.HTTPError, ValueError, OSError):
        # Do not persist raw exceptions: URL/headers may contain credentials.
        error = "notification_transport_error"
    if status != "sent" and attempts >= service.settings.webhook_max_attempts:
        status = "failed"
    with service.sessions.begin() as session:
        session.execute(update(Delivery).where(Delivery.event_id == event_id, Delivery.lease_token == token).values(
            status=status, last_error=error, lease_token=None, lease_until=0,
            available_at=time.time() + min(3600, 2 ** attempts),
        ))
    return True
