from __future__ import annotations

import re
from datetime import datetime, timezone

_ACC = re.compile(r"^ACC-?(\d{1,6})$", re.IGNORECASE)


def normalize_account_id(raw: str) -> str:
    """`ACC-77`, `acc-077`, `ACC077` -> `ACC-077` (systems disagree on zero padding)."""
    m = _ACC.match(str(raw).strip())
    if not m:
        raise ValueError(f"invalid account id: {raw!r}")
    return f"ACC-{int(m.group(1)):03d}"


def parse_ts(raw: str) -> datetime:
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
