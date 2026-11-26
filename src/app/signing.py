"""Webhook signing / verification (Standard Webhooks scheme).

signed_content = f"{webhook_id}.{timestamp}.{raw_body}"
signature      = "v1," + base64(HMAC_SHA256(secret, signed_content))

Shared by the sender (platform) and the reference receiver (src/receiver).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time

TOLERANCE_S = 300


def sign(secret: str, webhook_id: str, timestamp: int, body: bytes) -> str:
    msg = f"{webhook_id}.{timestamp}.".encode() + body
    mac = hmac.new(secret.encode(), msg, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


class InvalidSignature(Exception):
    pass


def verify(secret: str, webhook_id: str, timestamp: str, signature_header: str, body: bytes,
           *, now: float | None = None, tolerance_s: int = TOLERANCE_S) -> None:
    if not (webhook_id and timestamp and signature_header):
        raise InvalidSignature("missing webhook headers")
    try:
        ts_int = int(timestamp)
    except ValueError:
        raise InvalidSignature("bad timestamp")
    now = time.time() if now is None else now
    if abs(now - ts_int) > tolerance_s:
        raise InvalidSignature("timestamp outside tolerance (possible replay)")
    expected = sign(secret, webhook_id, ts_int, body)
    # header may hold several space-separated signatures (secret rotation)
    for candidate in signature_header.split():
        if hmac.compare_digest(candidate, expected):
            return
    raise InvalidSignature("signature mismatch")
