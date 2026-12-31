"""Read-only Drive recovery proof for immutable stock history checkpoints.

Use only existing cloud objects. Never create, upload, modify or delete Drive
files. Compare decompressed bytes, not the gzip container's encoding.
"""
from __future__ import annotations

import gzip
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import signal
import threading
import time

MAX_RAW_BYTES = 32 * 1024 * 1024
MAX_GZIP_BYTES = 16 * 1024 * 1024
MAX_MATCHES = 20
MAX_CANDIDATES_PER_RUN = 8
MAX_SECONDS_PER_RUN = 45
FILE_NAME = re.compile(r"^(\d{4})-(\d{2})-\d{2}-(morning|noon|evening)\.json$")


def restore_matches(raw: bytes, compressed: bytes) -> bool:
    if not raw or len(raw) > MAX_RAW_BYTES or len(compressed) > MAX_GZIP_BYTES:
        return False
    try:
        with gzip.GzipFile(fileobj=BytesIO(compressed)) as stream:
            restored = stream.read(len(raw) + 1)
        return restored == raw and isinstance(json.loads(restored), dict)
    except (OSError, EOFError, ValueError, RecursionError):
        return False


class CloudRestoreGate:
    def __init__(self, client, *, root="武得AI歷史庫"):
        self.client = client
        self.root = root
        self.folders = {}

    def _folder(self, year, month):
        from google_drive_archive import FOLDER_MIME_TYPE
        if (year, month) not in self.folders:
            parent = "root"
            for name in (self.root, year, month):
                found = self.client.find_file(name, parent, mime_type=FOLDER_MIME_TYPE)
                if not found:
                    raise ValueError("cloud_folder_not_found")
                parent = str(found["id"])
            self.folders[year, month] = parent
        return self.folders[year, month]

    def _objects(self, parent, name):
        from google_drive_archive import DRIVE_FILES_URL, quote_drive_query
        stem = name[:-5]
        q = (f"'{quote_drive_query(parent)}' in parents and trashed = false and "
             f"(name = '{quote_drive_query(name + '.gz')}' or "
             f"name contains '{quote_drive_query(stem + '.revision-')}')")
        response = self.client.session.get(
            DRIVE_FILES_URL, headers=self.client._headers(),
            params={"q": q, "spaces": "drive", "pageSize": MAX_MATCHES,
                    "fields": "nextPageToken,files(id,name,size)"},
            timeout=self.client.timeout,
        )
        response.raise_for_status()
        data = response.json()
        if data.get("nextPageToken"):
            raise ValueError("cloud_match_limit_exceeded")
        pattern = re.compile(re.escape(stem) + r"\.revision-[0-9a-f]+\.json\.gz$")
        matched = [item for item in data.get("files", [])
                   if item.get("name") == name + ".gz" or pattern.fullmatch(item.get("name", ""))]
        if len({item["name"] for item in matched}) != len(matched):
            raise ValueError("duplicate_cloud_name")
        return sorted(matched, key=lambda item: item["name"] != name + ".gz")

    def _download(self, item):
        from google_drive_archive import DRIVE_FILES_URL
        size = int(item.get("size", -1))
        if not 0 < size <= MAX_GZIP_BYTES:
            raise ValueError("cloud_size_out_of_bounds")
        with self.client.session.get(
            f"{DRIVE_FILES_URL}/{item['id']}", headers=self.client._headers(),
            params={"alt": "media"}, stream=True, timeout=self.client.timeout,
        ) as response:
            response.raise_for_status()
            content = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                content.extend(chunk)
                if len(content) > size or len(content) > MAX_GZIP_BYTES:
                    raise ValueError("cloud_download_size_mismatch")
            if len(content) != size:
                raise ValueError("cloud_download_size_mismatch")
        return bytes(content)

    def verify(self, path: Path) -> dict:
        match = FILE_NAME.fullmatch(path.name)
        if not match or path.is_symlink() or not 0 < path.stat().st_size <= MAX_RAW_BYTES:
            raise ValueError("source_not_supported")
        raw = path.read_bytes()
        if not isinstance(json.loads(raw), dict):
            raise ValueError("source_not_json_object")
        parent = self._folder(*match.groups()[:2])
        for item in self._objects(parent, path.name):
            compressed = self._download(item)
            if restore_matches(raw, compressed):
                return {"source": path.name, "source_sha256": hashlib.sha256(raw).hexdigest(),
                        "source_bytes": len(raw), "cloud_gzip_sha256": hashlib.sha256(compressed).hexdigest(),
                        "cloud_name": item["name"], "verified": True, "_gzip_bytes": compressed}
        raise ValueError("no_exact_cloud_restore")


class _CloudDeadline(BaseException):
    """Escape per-request exception handling; no cloud write is in flight."""


def verify_candidates(candidates, *, gate_factory=None, clock=time.monotonic):
    """Bound wall-clock reads, including authentication and streaming.

    Only the read-only phase runs under the timer; local archive writes occur
    after it is cancelled. Unsupported timing environments fail closed.
    """
    candidates = list(candidates)
    if not candidates:
        return {}, []
    approved, pending = {}, []
    if (not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread()
            or any(signal.getitimer(signal.ITIMER_REAL))):
        return {}, [{"source": p.name, "reason": "cloud_deadline_unavailable"} for p in candidates]

    def expire(_signum, _frame):
        raise _CloudDeadline()

    previous = signal.signal(signal.SIGALRM, expire)
    try:
        signal.setitimer(signal.ITIMER_REAL, MAX_SECONDS_PER_RUN)
        return _verify_candidates(candidates, gate_factory, clock, approved, pending)
    except _CloudDeadline:
        handled = set(approved) | {item["source"] for item in pending}
        pending.extend({"source": p.name, "reason": "cloud_deadline_reached"}
                       for p in candidates if p.name not in handled)
        return approved, pending
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _verify_candidates(candidates, gate_factory, clock, approved, pending):
    started = clock()
    try:
        if gate_factory is None:
            from google_drive_archive import DriveArchiveClient
            def gate_factory():
                client = DriveArchiveClient(
                    os.environ.get("GOOGLE_DRIVE_CLIENT_ID", ""),
                    os.environ.get("GOOGLE_DRIVE_CLIENT_SECRET", ""),
                    os.environ.get("GOOGLE_DRIVE_REFRESH_TOKEN", ""),
                    timeout=8,
                )
                client.authenticate()
                return CloudRestoreGate(client)
        gate = gate_factory()
    except Exception:
        return {}, [{"source": p.name, "reason": "cloud_auth_unavailable"} for p in candidates]
    for index, path in enumerate(candidates):
        if index >= MAX_CANDIDATES_PER_RUN or clock() - started >= MAX_SECONDS_PER_RUN:
            pending.extend({"source": p.name, "reason": "deferred_to_existing_run"} for p in candidates[index:])
            break
        try:
            proof = gate.verify(path)
            if proof.get("verified") is not True or proof.get("source") != path.name:
                raise ValueError("invalid_restore_proof")
            approved[path.name] = proof
        except Exception:
            # Do not publish Drive IDs, credentials, response bodies or URLs.
            pending.append({"source": path.name, "reason": "cloud_restore_not_verified"})
    return approved, pending
