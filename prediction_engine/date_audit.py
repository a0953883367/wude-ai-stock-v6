"""Read-only session checks for the shadow outcome ledger."""
import json
import sqlite3
from pathlib import Path


def audit(database, calendar):
    markets = json.loads(Path(calendar).read_text(encoding="utf-8"))["markets"]
    sessions = {}
    for market, status in [("TW", "verified_twse_tpex"), ("US", "verified_alpaca")]:
        sessions[market] = {int(year): sorted(set(info["sessions"]))
                            for year, info in markets[market]["years"].items()
                            if info.get("status") == status}
    connection = sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        query = """
        SELECT r.market, r.signal_session_date, r.horizon_code, r.horizon_sessions,
               c.entry_session_date, r.outcome_session_date, r.status, count(*)
        FROM forward_outcome_results r LEFT JOIN forward_outcome_cohorts c
          USING (market, signal_session_date)
        GROUP BY 1,2,3,4,5,6,7 ORDER BY 1,2,3
        """
        for market, signal, code, count, entry, end, status, total in connection.execute(query):
            years = sessions.get(market, {})
            year = int(signal[:4])
            days = years.get(year, []) + years.get(year + 1, [])
            expected_entry = expected_end = ""
            flag = "unverified"
            if signal in days and count > 0:
                index = days.index(signal)
                if index + count < len(days):
                    expected_entry, expected_end = days[index + 1], days[index + count]
                    flag = "matched" if (entry, end) == (expected_entry, expected_end) else "misaligned"
            yield market, signal, code, count, entry, expected_entry, end, expected_end, status, total, flag
    finally:
        connection.close()



def date_audit_summary(database, calendar):
    """Publish aggregate counts only. Missing evidence must never imply a pass."""
    groups = {}
    try:
        for market, signal, code, _, _, _, _, _, _, total, flag in audit(database, calendar):
            counts = groups.setdefault(market, {}).setdefault(code, {
                "matched": 0, "misaligned": 0, "unverified": 0,
            })
            counts[flag] += total
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return {"status": "unavailable", "markets": {}}
    if not groups:
        return {"status": "no_results", "markets": {}}
    issues = any(counts["misaligned"] or counts["unverified"]
                 for market in groups.values() for counts in market.values())
    return {"status": "review" if issues else "ok", "markets": groups}
