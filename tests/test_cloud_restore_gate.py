"""Offline tests: no Drive credentials, paid AI, networking or real reports."""
from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import signal
import time
import tempfile
import unittest
from unittest.mock import patch
from datetime import date

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from cloud_restore_gate import restore_matches, verify_candidates, CloudRestoreGate
from history_archive import eligible_plain_archives, iter_archive_documents, read_json_document


class CloudRestoreTests(unittest.TestCase):
    def test_container_difference_and_invalid_data(self):
        raw = b'{"watchlist":[{"id":1}]}'
        self.assertTrue(restore_matches(raw, gzip.compress(raw, mtime=3)))
        self.assertTrue(restore_matches(raw, gzip.compress(raw, mtime=4)))
        self.assertFalse(restore_matches(raw, gzip.compress(b'{"other":1}')))
        self.assertFalse(restore_matches(raw, b'not gzip'))
        self.assertFalse(restore_matches(raw, gzip.compress(raw)[:-3]))
        self.assertFalse(restore_matches(b'[]', gzip.compress(b'[]')))

    def test_revision_is_selected_only_by_exact_restored_bytes(self):
        raw = b'{"watchlist":[]}'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "2026-12-01-morning.json"
            path.write_bytes(raw)
            gate = CloudRestoreGate(None)
            gate._folder = lambda *args: "folder"
            gate._objects = lambda *args: [
                {"name": path.name + ".gz"},
                {"name": "2026-12-01-morning.revision-abc123.json.gz"},
            ]
            gate._download = lambda item: gzip.compress(raw if "revision-" in item["name"] else b"{}")
            proof = gate.verify(path)
            self.assertEqual(proof["source_sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(proof["cloud_name"], "2026-12-01-morning.revision-abc123.json.gz")

    def test_failed_auth_no_approval(self):
        def fail():
            raise RuntimeError("credentials unavailable")
        approved, pending = verify_candidates([Path("2026-12-01-morning.json")], gate_factory=fail)
        self.assertEqual(approved, {})
        self.assertEqual(len(pending), 1)

    def test_bounded_batch_and_unverified_source(self):
        names = [Path(f"2026-12-{i:02d}-morning.json") for i in range(1, 11)]
        class Gate:
            def verify(self, path):
                if path == names[0]:
                    raise RuntimeError("no cloud match")
                return {"source": path.name, "verified": True}
        approved, pending = verify_candidates(names, gate_factory=Gate, clock=lambda: 0)
        self.assertEqual(len(approved), 7)
        self.assertEqual(len(pending), 3)
        self.assertNotIn(names[0].name, approved)

    @unittest.skipUnless(hasattr(signal, "setitimer"), "requires POSIX wall clock timer")
    def test_wall_clock_deadline_preserves_completed_proofs_and_defers_slow_reads(self):
        names = [Path("2026-12-01-morning.json"), Path("2026-12-02-morning.json")]
        class Gate:
            def verify(self, path):
                if path == names[1]:
                    time.sleep(1)
                return {"source": path.name, "verified": True}
        started = time.monotonic()
        with patch("cloud_restore_gate.MAX_SECONDS_PER_RUN", 0.05):
            approved, pending = verify_candidates(names, gate_factory=Gate)
        self.assertLess(time.monotonic() - started, 0.8)
        self.assertIn(names[0].name, approved)
        self.assertEqual(pending, [{"source": names[1].name, "reason": "cloud_deadline_reached"}])
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_cutoff_and_duplicate_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = b'{"watchlist":[]}'
            older = root / "2026-12-16-evening.json"
            boundary = root / "2026-12-17-evening.json"
            older.write_bytes(raw)
            boundary.write_bytes(raw)
            compressed = older.with_suffix(".json.gz")
            compressed.write_bytes(gzip.compress(raw))
            self.assertEqual(eligible_plain_archives(root, as_of=date(2026, 12, 31), older_than_days=14), [older])
            self.assertEqual(iter_archive_documents(root), [older, boundary])
            older.unlink()
            self.assertEqual(read_json_document(compressed), json.loads(raw))
            self.assertEqual(iter_archive_documents(root), [compressed, boundary])

    def test_under_30_requires_cloud_gate(self):
        completed = subprocess.run([sys.executable, str(ROOT / "tools/compact_history_archive.py"),
                                    "--older-than-days", "14", "--compress", "--remove-source-after-verify"],
                                   capture_output=True, text=True)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("requires --require-cloud-restore", completed.stderr)

    def test_compactor_preserves_unverified_and_persists_proof_before_removal(self):
        import compact_history_archive
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory)
            archive = reports / "archive"
            archive.mkdir()
            raw = b'{"watchlist":[]}'
            approved = archive / "2026-12-01-evening.json"
            unverified = archive / "2026-12-02-evening.json"
            for path in (approved, unverified):
                path.write_bytes(raw)
            cloud_gzip = gzip.compress(raw, mtime=17)
            proof = {"source": approved.name, "source_sha256": hashlib.sha256(raw).hexdigest(),
                     "source_bytes": len(raw), "verified": True, "cloud_name": approved.name + ".gz",
                     "cloud_gzip_sha256": hashlib.sha256(cloud_gzip).hexdigest()}
            proof_with_bytes = dict(proof, _gzip_bytes=cloud_gzip)
            manifest = reports / "manifest.json"
            health = reports / "health.json"
            argv = ["compact", "--archive-dir", str(archive), "--reports-dir", str(reports),
                    "--health-file", str(health), "--manifest-file", str(manifest),
                    "--older-than-days", "14", "--as-of", "2026-12-31",
                    "--compress", "--remove-source-after-verify", "--require-cloud-restore"]
            with patch.object(sys, "argv", argv), patch("cloud_restore_gate.verify_candidates",
                    return_value=({approved.name: proof_with_bytes}, [{"source": unverified.name, "reason": "cloud_restore_not_verified"}])):
                self.assertEqual(compact_history_archive.main(), 0)
            self.assertFalse(approved.exists())
            self.assertEqual(approved.with_suffix(".json.gz").read_bytes(), cloud_gzip)
            self.assertEqual(unverified.read_bytes(), raw)
            self.assertFalse(unverified.with_suffix(".json.gz").exists())
            self.assertEqual(json.loads(manifest.read_text())["entries"][approved.name + ".gz"]["cloud_restore"], proof)
            self.assertEqual(json.loads(health.read_text())["status"], "warning")
            self.assertEqual(read_json_document(approved.with_suffix(".json.gz")), json.loads(raw))


if __name__ == "__main__":
    unittest.main()
