"""Offline synthetic probe tests: no provider, cache write, or real session data."""
import copy
import hashlib
import json
import re
from datetime import date, timedelta
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock

from tools import probe_us_calendar_relay as probe


def valid_context():
    return {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": probe.REPO,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKFLOW_REF": probe.WORKFLOW_REF,
    }


def synthetic_row():
    # Deliberately artificial contiguous dates; this is not an exchange calendar.
    days = [(date(probe.YEAR, 1, 1) + timedelta(days=i)).isoformat() for i in range(220)]
    details = {day: {"open": "09:30", "close": "16:00", "early_close": False} for day in days}
    details[days[8]] = {"open": "09:30:00", "close": "13:00:00", "early_close": True}
    return {"year": probe.YEAR, "status": "verified_alpaca", "sources": ["Alpaca Market Calendar"],
            "sessions": days, "session_details": details, "fetched_at": "2027-01-01T00:00:00+00:00"}


class TestCalendarRelayProbe(TestCase):
    def test_denied_context_never_requests_identity_or_cache(self):
        relay = Mock()
        for key, wrong in (("GITHUB_REF", "refs/heads/candidate"),
                           ("GITHUB_EVENT_NAME", "pull_request"),
                           ("GITHUB_EVENT_NAME", "schedule"),
                           ("GITHUB_WORKFLOW_REF", "wrong"),
                           ("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_ACTIONS", "")):
            env = valid_context()
            env[key] = wrong
            self.assertEqual(probe.run_probe(env, relay)["status"], "blocked_context")
        relay.assert_not_called()

    def test_exactly_one_cached_calendar_request_and_summary_only(self):
        row = synthetic_row()
        relay = Mock(return_value=row)
        receipt = probe.run_probe(valid_context(), relay)
        relay.assert_called_once_with("calendar", {"year": 2027}, 15)
        digest = hashlib.sha256(json.dumps(row, sort_keys=True, ensure_ascii=False,
                                separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
        self.assertEqual(receipt, {"status": "verified_cache_summary", "count": 220,
                                   "first": row["sessions"][0], "last": row["sessions"][-1], "sha256": digest})

    def test_invalid_cache_never_publishes_evidence(self):
        valid = synthetic_row()
        cases = []
        for key, val in (("year", 2026), ("status", "cached"), ("sources", ["other"]),
                         ("fetched_at", "2027-01-01T00:00:00"),
                         ("sessions", valid["sessions"][:2])):
            row = copy.deepcopy(valid)
            row[key] = val
            cases.append(row)
        for mutate in (
            lambda row: row["sessions"].append(row["sessions"][0]),
            lambda row: row["session_details"][row["sessions"][0]].update(close="2027-01-01T16:00:00"),
            lambda row: row["session_details"][row["sessions"][8]].update(early_close=False),
            lambda row: row.__setitem__("unexpected", "must never echo"),
        ):
            row = copy.deepcopy(valid)
            mutate(row)
            cases.append(row)
        for row in cases:
            receipt = probe.run_probe(valid_context(), Mock(return_value=row))
            self.assertTrue(receipt["status"].startswith("blocked_"))
            self.assertEqual(set(receipt), {"status", "count", "first", "last", "sha256"})
            self.assertIsNone(receipt["sha256"])

    def test_transport_error_is_sanitized_and_never_retried(self):
        relay = Mock(side_effect=RuntimeError("opaque provider diagnostic"))
        receipt = probe.run_probe(valid_context(), relay)
        self.assertEqual(receipt, {"status": "blocked_transport", "count": 0,
                                   "first": None, "last": None, "sha256": None})
        relay.assert_called_once()

    def test_workflow_modes_are_mutually_exclusive_and_group_isolated(self):
        lines = (Path(__file__).resolve().parents[1] /
                 ".github/workflows/stock-briefing.yml").read_text().splitlines()
        text = "\n".join(lines)
        jobs = text.split("\njobs:\n", 1)[1]
        old = ("permission_validation", "free_reference_cache", "free_report_validation",
               "source_validation", "gate", "briefing")
        for job in old:
            block = re.split(r"\n  [a-z_]+:\n", jobs.split(f"\n  {job}:\n", 1)[1], maxsplit=1)[0]
            self.assertIn("inputs.calendar_probe_only != true &&", block)
        new = jobs.split("\n  permission_validation:", 1)[0]
        self.assertIn("github.event_name == 'workflow_dispatch'", new)
        self.assertIn("github.ref != 'refs/heads/main'", new)
        self.assertIn("contents: read", new)
        self.assertIn("id-token: write", new)
        self.assertNotIn("actions: write", new)
        self.assertNotIn("secrets.", new)
        self.assertNotIn("briefing.py", new)
        self.assertIn("'stock-calendar-cache-probe' || 'stock-briefing'", text)
