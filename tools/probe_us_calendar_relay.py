"""Read the already-verified 2027 Alpaca cache using the existing stock Action.

Only the existing main/workflow-dispatch OIDC identity is eligible. No provider
refresh, cache write, model, orders, or publication. Never print the relay body
or identity; a digest is over canonical JSON of the returned cache object.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import date, datetime, time
from typing import Any, Callable, Mapping

YEAR = 2027
REPO = "a0953883367/wude-ai-stock-v6"
WORKFLOW_REF = f"{REPO}/.github/workflows/stock-briefing.yml@refs/heads/main"
TIME = re.compile(r"\d{2}:\d{2}(?::\d{2})?")
ROW_FIELDS = {"year", "status", "sources", "sessions", "session_details", "fetched_at"}


def _blocked(status: str) -> dict[str, Any]:
    return {"status": status, "count": 0, "first": None, "last": None, "sha256": None}


def _allowed_context(env: Mapping[str, str]) -> bool:
    return all(env.get(name) == value for name, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKFLOW_REF": WORKFLOW_REF,
    }.items())


def summarize(row: Any) -> dict[str, Any]:
    try:
        if (not isinstance(row, dict) or set(row) != ROW_FIELDS
                or type(row["year"]) is not int or row["year"] != YEAR
                or row["status"] != "verified_alpaca"
                or row["sources"] != ["Alpaca Market Calendar"]):
            return _blocked("blocked_unverified_cache")
        sessions, details = row["sessions"], row["session_details"]
        # Full-year structural/census guard, not a guessed calendar; this is
        # intentionally only a sanity threshold, not proof of all holidays.
        if (not isinstance(sessions, list) or not 200 <= len(sessions) <= 270
                or any(type(day) is not str for day in sessions)
                or sessions != sorted(set(sessions))
                or not isinstance(details, dict) or set(details) != set(sessions)):
            return _blocked("blocked_invalid_cache")
        fetched_at = datetime.fromisoformat(row["fetched_at"].replace("Z", "+00:00"))
        if fetched_at.tzinfo is None:
            return _blocked("blocked_invalid_cache")
        for day in sessions:
            parsed = date.fromisoformat(day)
            item = details[day]
            if (parsed.isoformat() != day or parsed.year != YEAR
                    or not isinstance(item, dict) or set(item) != {"open", "close", "early_close"}
                    or any(type(item[key]) is not str or not TIME.fullmatch(item[key]) for key in ("open", "close"))
                    or type(item["early_close"]) is not bool):
                return _blocked("blocked_invalid_cache")
            opened, closed = time.fromisoformat(item["open"]), time.fromisoformat(item["close"])
            if opened >= closed or item["early_close"] != (closed != time(16)):
                return _blocked("blocked_invalid_cache")
        raw = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        return {"status": "verified_cache_summary", "count": len(sessions), "first": sessions[0],
                "last": sessions[-1], "sha256": hashlib.sha256(raw).hexdigest()}
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return _blocked("blocked_invalid_cache")


def run_probe(env: Mapping[str, str], relay: Callable[..., Any] | None = None) -> dict[str, Any]:
    if not _allowed_context(env):
        return _blocked("blocked_context")
    # Do not emit a provider exception or response; the receipt alone is enough.
    logger = logging.getLogger("us_market_data")
    disabled = logger.disabled
    logger.disabled = True
    try:
        if relay is None:
            from us_market_data import _relay_request
            relay = _relay_request
        return summarize(relay("calendar", {"year": YEAR}, 15))
    except Exception:
        return _blocked("blocked_transport")
    finally:
        logger.disabled = disabled


if __name__ == "__main__":
    receipt = run_probe(os.environ)
    print(json.dumps(receipt, sort_keys=True, separators=(",", ":")))
    raise SystemExit(0 if receipt["status"] == "verified_cache_summary" else 1)
