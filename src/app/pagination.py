"""Opaque keyset cursors.

cursor = base64url(json{"k": <last sort key>, "id": <last id>, "f": <hash of filters+sort>})

* Keyset (not offset): stable when new cases arrive between page requests, O(1) to resume.
* Filter hash: a cursor obtained with one filter set cannot be replayed with another (400).
* Opaque: clients must not parse it; we can change the encoding without a breaking change.
  (Prod: also HMAC the cursor so it can't be tampered with.)
"""
from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from .errors import ProblemException


def filter_hash(filters: dict[str, Any]) -> str:
    canonical = json.dumps(filters, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def encode_cursor(sort_key: Any, last_id: str, fhash: str) -> str:
    raw = json.dumps({"k": sort_key, "id": last_id, "f": fhash}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str, fhash: str) -> tuple[Any, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()))
        k, last_id, f = data["k"], data["id"], data["f"]
    except Exception:
        raise ProblemException(400, "invalid-cursor", "Cursor is malformed",
                               errors=[{"location": "query.cursor", "message": "malformed cursor"}])
    if f != fhash:
        raise ProblemException(400, "invalid-cursor", "Cursor does not match the current filters/sort",
                               errors=[{"location": "query.cursor", "message": "filters or sort changed"}])
    return k, last_id


def keyset_page(items: list[Any], key_fn, id_fn, *, descending: bool, limit: int,
                cursor: str | None, fhash: str) -> tuple[list[Any], str | None]:
    """Sort by (key, id) and return the page after the cursor."""
    ordered = sorted(items, key=lambda x: (key_fn(x), id_fn(x)), reverse=descending)
    if cursor:
        ck, cid = decode_cursor(cursor, fhash)
        pivot = (ck, cid)
        ordered = [x for x in ordered if ((key_fn(x), id_fn(x)) < pivot if descending else (key_fn(x), id_fn(x)) > pivot)]
    page = ordered[:limit]
    next_cursor = None
    if len(ordered) > limit and page:
        last = page[-1]
        next_cursor = encode_cursor(key_fn(last), id_fn(last), fhash)
    return page, next_cursor
