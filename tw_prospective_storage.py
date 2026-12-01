"""Lossless, atomic storage for the growing prospective ledger.

Small and legacy ledgers remain plain JSON. Large ledgers use a versioned JSON
transport envelope; the decoded registry and its audit digests are unchanged.
"""
from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import zlib

COMPRESSION_THRESHOLD = 8 * 1024 * 1024
STORAGE_FORMAT = "TW-PROSPECTIVE-GZIP-BASE64-V1"


def read_registry(path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("invalid_registry_storage")
    if "storage_format" not in payload:
        return payload
    if payload["storage_format"] != STORAGE_FORMAT:
        raise ValueError("unsupported_registry_storage")
    try:
        raw = gzip.decompress(base64.b64decode(payload["payload"], validate=True))
        if (len(raw) != payload["uncompressed_bytes"]
                or hashlib.sha256(raw).hexdigest() != payload["sha256"]):
            raise ValueError("registry_storage_digest_mismatch")
        registry = json.loads(raw)
    except (KeyError, TypeError, OSError, EOFError, binascii.Error, zlib.error) as exc:
        raise ValueError("invalid_registry_storage") from exc
    if not isinstance(registry, dict) or "storage_format" in registry:
        raise ValueError("invalid_decoded_registry")
    return registry


def write_registry(path: Path, registry: dict) -> None:
    """Verify the complete temporary representation before atomic replacement."""
    raw = json.dumps(registry, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    stored = raw
    if len(raw) >= COMPRESSION_THRESHOLD:
        envelope = {
            "storage_format": STORAGE_FORMAT,
            "uncompressed_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "payload": base64.b64encode(gzip.compress(raw, compresslevel=9, mtime=0)).decode("ascii"),
        }
        stored = json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(stored)
        if read_registry(temporary) != registry:
            raise ValueError("registry_storage_round_trip_failed")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
