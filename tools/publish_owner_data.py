"""Publish the complete owner-only analysis snapshot."""
from __future__ import annotations
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from tools.publication_rows import build_publication_rows
except ModuleNotFoundError:  # Direct execution: python tools/publish_owner_data.py
    from publication_rows import build_publication_rows


OWNER_INGEST_URL = "https://wude-ai-stock-owner.a0953883367.chatgpt.site/api/ingest"
RETRY_DELAYS = (0, 3, 9)
CHUNK_PROTOCOL = "owner-snapshot-chunked-v1"
CHUNK_SIZE = 20


def build_payload(report_dir: Path = Path("reports")) -> tuple[bytes, int]:
    """Build the private snapshot; the owner site applies a second allowlist."""
    source = json.loads((report_dir / "all_analysis.json").read_text(encoding="utf-8"))
    rows = build_publication_rows(source, report_dir.parent)
    rotation_path = report_dir / "market_rotation_shadow.json"
    rotation = None
    if rotation_path.exists():
        candidate = json.loads(rotation_path.read_text(encoding="utf-8"))
        if isinstance(candidate, dict) and isinstance(candidate.get("markets"), dict):
            rotation = candidate
    latest_path = report_dir / "latest.json"
    latest = json.loads(latest_path.read_text(encoding="utf-8")) if latest_path.exists() else {}
    guard_path = report_dir / "system_guard.json"
    guard = json.loads(guard_path.read_text(encoding="utf-8")) if guard_path.exists() else {}
    private_holding_path = report_dir / "owner_private_holding_simulation.json"
    private_holding = (
        json.loads(private_holding_path.read_text(encoding="utf-8"))
        if private_holding_path.exists() else None
    )
    integrity = {
        "report": {
            "candidate_count": source.get("candidate_count"),
            "analyzed_count": source.get("analyzed_count", len(rows)),
            "unavailable_count": source.get("unavailable_count"),
            "unavailable": latest.get("unavailable", []),
            "data_status": latest.get("data_status", {}),
        },
        "guard": guard,
    }
    payload = json.dumps({
        "data": rows,
        "rotation": rotation,
        "integrity": integrity,
        "private_holding": private_holding,
        "updated_at": source.get("updated_at", "等待更新"),
        "period": source.get("period", "—"),
    }, ensure_ascii=False).encode("utf-8")
    return payload, len(rows)


def build_chunked_bodies(payload: bytes, *, generation: int, chunk_size: int = CHUNK_SIZE) -> tuple[list[dict], dict]:
    """Split one verified snapshot; the final commit never carries stock rows."""
    source = json.loads(payload.decode("utf-8"))
    rows = source.get("data")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("owner snapshot has no rows")
    if not isinstance(generation, int) or generation <= 0:
        raise ValueError("generation must be a positive integer")
    if not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    chunks = [rows[index:index + chunk_size] for index in range(0, len(rows), chunk_size)]
    common = {
        "protocol": CHUNK_PROTOCOL,
        "generation": generation,
        "chunk_count": len(chunks),
        "total_count": len(rows),
        "updated_at": source.get("updated_at", "等待更新"),
        "period": source.get("period", "—"),
    }
    bodies = [
        {**common, "action": "chunk", "chunk_index": index, "data": chunk}
        for index, chunk in enumerate(chunks)
    ]
    commit = {
        **common,
        "action": "commit",
        "rotation": source.get("rotation"),
        "integrity": source.get("integrity"),
        "private_holding": source.get("private_holding"),
    }
    return bodies, commit


def _publish(request: urllib.request.Request, *, stage: str = "unknown") -> dict:
    """Retry bounded transient HTTP/network failures without delaying reports."""
    last_error: Exception | None = None
    for attempt, delay in enumerate(RETRY_DELAYS, 1):
        if delay:
            time.sleep(delay)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                try:
                    result = json.loads(response.read().decode("utf-8"))
                except (ValueError, UnicodeError):
                    raise RuntimeError("owner-site reply is invalid; publication not confirmed") from None
                if not isinstance(result, dict):
                    raise RuntimeError("owner-site reply is not an object; publication not confirmed")
                return result
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code < 500 or attempt == len(RETRY_DELAYS):
                # No response body, auth header, URL query, or payload in diagnostics.
                diagnostic = "access_denied" if exc.code in (401, 403) else "http_error"
                safe_stage = stage if stage in ("chunk", "commit") else "unknown"
                print(f"owner_publish_failure stage={safe_stage} http_status={exc.code} classification={diagnostic} attempt={attempt}", flush=True)
                raise RuntimeError(f"owner-site HTTP {exc.code}; publication not confirmed") from None
            print(
                f"Owner-site publish attempt {attempt} failed with HTTP {exc.code}; retrying."
            )
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = exc
            if attempt == len(RETRY_DELAYS):
                raise RuntimeError("owner-site network failure; publication not confirmed") from None
            print(f"Owner-site publish attempt {attempt} failed: network error; retrying.")
    raise RuntimeError("owner-site publish failed; publication not confirmed") from None


def _request(body: dict, token: str) -> urllib.request.Request:
    return urllib.request.Request(
        OWNER_INGEST_URL,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "OAI-Sites-Authorization": f"Bearer {token}",
        },
    )


def main():
    token=os.getenv("OWNER_SITE_BYPASS_TOKEN","")
    if not token:
        print("Owner-site publish skipped: secret is not configured yet.")
        return 0
    payload, row_count = build_payload()
    generation = int(time.time() * 1000)
    chunks, commit = build_chunked_bodies(payload, generation=generation)
    for index, body in enumerate(chunks):
        result = _publish(_request(body, token), stage="chunk")
        if not result.get("ok") or result.get("index") != index or result.get("count") != len(body["data"]):
            raise RuntimeError(f"owner-site chunk {index + 1}/{len(chunks)} was not accepted; publication not confirmed")
    result = _publish(_request(commit, token), stage="commit")
    if not result.get("ok") or result.get("count") != row_count:
        raise RuntimeError("owner-site commit was not accepted; publication not confirmed")
    print(f"Published {row_count} complete rows in {len(chunks)} verified chunks to the owner site.")
    return 0
if __name__=="__main__":
    raise SystemExit(main())
