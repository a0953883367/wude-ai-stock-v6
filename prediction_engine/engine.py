"""Independent, point-in-time prediction engine.

The existing application remains the collector and presentation shell.  This
module reads completed reports, writes its own private SQLite database and
publishes only a compact, read-only result contract for the Central AI layer.
It never edits formal V6 rows or the existing five/60-session ledgers.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from history_archive import iter_archive_documents, read_json_document
from market_calendar import OfficialMarketCalendar

from .date_audit import date_audit_summary
from .evidence_backup import open_store_with_private_backup
from .factor_discovery import build_factor_discovery, explain_prediction
from .features import extract_features, group_name, session_date
from .industry_lifecycle import analyze_industry_lifecycle
from .models import (
    HORIZONS,
    MODEL_VERSION,
    challenger_qualification,
    fit_challenger,
    forecast,
    learned_forecast,
)
from .storage import PredictionStore, SHADOW_PROMOTION_SCOPE, STABLE_MODEL_VERSION, configured_max_bytes


SCHEMA_VERSION = 2
REPORT_VERSION = "WUDE-PREDICTION-CONTRACT-V2"
GROUPS = ("TW_STOCK", "TW_ETF", "US_STOCK", "US_ETF")
PORTFOLIO_HORIZONS = ("UP_5D", "UP_10D", "UP_21D", "UP_45D", "UP_63D", "UP_126D")
FORWARD_OUTCOME_HORIZONS = {
    "EARLY_1D": 1,
    "EARLY_3D": 3,
    "UP_5D": 5,
    "UP_10D": 10,
    "UP_21D": 21,
    "UP_45D": 45,
    "UP_60D": 60,
    "UP_63D": 63,
    "UP_126D": 126,
}
FORWARD_OUTCOME_COST_PCT = {"TW": 0.685, "US": 0.20}
PORTFOLIO_CAPITAL = {"TW": (1_000_000.0, "TWD"), "US": (1_000_000.0, "USD")}
MIN_PORTFOLIO_QUALITY = 75.0
MAX_PUBLIC_INDEX_BYTES = 300_000
MAX_PUBLIC_CHUNK_BYTES = 300_000
# Backwards-compatible name used by older tests; it now protects only the
# lightweight index, not the combined model output.
MAX_PUBLIC_REPORT_BYTES = MAX_PUBLIC_INDEX_BYTES


def _read_json(path: Path) -> dict[str, Any]:
    return read_json_document(path)


def _write_json(path: Path, payload: dict[str, Any], *, compact: bool = True) -> int:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":") if compact else None,
        indent=None if compact else 2,
    ).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(encoded)
    temporary.replace(path)
    return len(encoded)


def _json_size(payload: dict[str, Any]) -> int:
    """Return the exact compact UTF-8 size used by ``_write_json``."""
    return len(json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8"))


def _split_public_chunk(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Split an oversized public contract without dropping predictions.

    Rankings remain in the first part so the browser only needs one request.
    Central AI can reassemble every prediction from the manifest's ``parts``.
    """
    if _json_size(payload) <= MAX_PUBLIC_CHUNK_BYTES:
        return [payload]

    base = {
        key: value for key, value in payload.items()
        if key not in {"rankings", "predictions"}
    }
    rankings = payload.get("rankings") or []
    predictions = payload.get("predictions") or []
    parts: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    current_rankings = rankings

    for prediction in predictions:
        candidate = {
            **base,
            "rankings": current_rankings,
            "predictions": [*current, prediction],
        }
        if _json_size(candidate) <= MAX_PUBLIC_CHUNK_BYTES:
            current.append(prediction)
            continue

        completed = {
            **base,
            "rankings": current_rankings,
            "predictions": current,
        }
        if current or current_rankings:
            if _json_size(completed) > MAX_PUBLIC_CHUNK_BYTES:
                raise RuntimeError("prediction engine rankings exceed public chunk limit")
            parts.append(completed)
        current_rankings = []
        current = [prediction]
        single = {**base, "rankings": [], "predictions": current}
        if _json_size(single) > MAX_PUBLIC_CHUNK_BYTES:
            raise RuntimeError("single prediction exceeds public chunk limit")

    final = {**base, "rankings": current_rankings, "predictions": current}
    if current or current_rankings or not parts:
        parts.append(final)
    return parts


def _dominant_session(rows: list[dict[str, Any]]) -> str:
    dates = [session_date(row) for row in rows if session_date(row)]
    if not dates:
        return ""
    counts = Counter(dates)
    return max(counts, key=lambda value: (counts[value], value))


def _market_ready(market: str, period: str | None, intraday: bool) -> bool:
    if intraday:
        return False
    if period is None or str(period).lower() in {"test", "all", "force"}:
        return True
    expected = "evening" if market == "TW" else "morning"
    return str(period).lower() == expected


def _checkpoint_close_reason(calendar, market, rows, updated_at):
    """Validate cached official sessions at the report's own timestamp, offline.

    Naive report timestamps use the producer's Asia/Taipei convention. Neither
    a period label nor today's clock can certify an archived report's close.
    """
    try:
        if not isinstance(updated_at, str) or not any(c in updated_at for c in ("T", " ")):
            return "invalid_checkpoint_timestamp"
        stamp = datetime.fromisoformat(updated_at)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=ZoneInfo("Asia/Taipei"))
        dates = {row.get("official_session_date") for row in rows}
        if len(dates) != 1 or not all(
            isinstance(day, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) for day in dates
        ):
            return "invalid_checkpoint_sessions"
        day = next(iter(dates))
        status = calendar.session_status(market, day)
        expected = "verified_twse_tpex" if market == "TW" else "verified_alpaca"
        if status.get("available") is not True or status.get("status") != expected:
            return "official_calendar_unverified"
        if status.get("is_session") is not True:
            return "not_official_session"
        if market == "US":
            # Reject malformed times instead of letting a prefix parse certify
            # a close. The existing calendar handles early closes and DST.
            for key in ("open", "close"):
                if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d(?::00)?", str(status.get(key) or "")):
                    return "official_close_unavailable"
            if status["open"][:5] >= status["close"][:5]:
                return "official_close_unavailable"
        if not calendar.session_complete(market, day, at_epoch=stamp.timestamp()):
            return "session_not_completed"
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        return "official_close_unavailable"
    return None


def _capital_flow_index(payload: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    result: dict[tuple[str, str, str], dict[str, Any]] = {}
    markets = payload.get("markets") if isinstance(payload.get("markets"), dict) else {}
    for market, days in markets.items():
        for day in days if isinstance(days, list) else []:
            if not isinstance(day, dict) or not day.get("closed"):
                continue
            date = str(day.get("session_date") or "")[:10]
            for bucket in ("top_inflows", "top_outflows", "amount_top_inflows", "amount_top_outflows"):
                for row in day.get(bucket) or []:
                    if not isinstance(row, dict) or not row.get("symbol"):
                        continue
                    key = (str(market).upper(), date, str(row["symbol"]).upper())
                    prior = result.get(key)
                    if prior is None or float(row.get("confidence") or 0) > float(prior.get("confidence") or 0):
                        result[key] = row
    return result


def _shadow_evidence(row: dict[str, Any]) -> dict[str, Any]:
    """Collapse ten legacy votes into five independent evidence families."""
    votes = row.get("next_session_model_votes")
    if not isinstance(votes, dict):
        return {"evidence": []}
    families = {
        "趨勢結構": ("price_trend", "relative_strength"),
        "量能資金": ("volume_confirmation", "market_flow"),
        "環境風險": ("macro_risk", "exhaustion_guard"),
        "進場反轉": ("mean_reversion", "entry_timing"),
        "平衡動能": ("balanced_next", "momentum_confirmed"),
    }
    evidence = []
    for family, members in families.items():
        member_rows = [votes[name] for name in members if isinstance(votes.get(name), dict)]
        if not member_rows:
            continue
        signed = []
        confidence = []
        for item in member_rows:
            score = float(item.get("score") or 50.0)
            direction = str(item.get("direction") or "").upper()
            signed.append(50.0 - abs(score - 50.0) if direction == "DOWN" else score)
            confidence.append(float(item.get("confidence") or 50.0))
        average = sum(signed) / len(signed)
        evidence.append({
            "source_id": family,
            "direction": "support" if average >= 50 else "oppose",
            "strength": 50.0 + abs(average - 50.0),
            "confidence": sum(confidence) / len(confidence),
            "time_aligned": True,
            "reason": f"{family}影子家族（{len(member_rows)}模型，僅計一次）",
        })
    return {"evidence": evidence}


def _trade_blocked(row: dict[str, Any]) -> bool:
    if row.get("trade_guard_blocked"):
        return True
    contract = row.get("market_contract_valid")
    return contract is False


def _make_predictions(
    rows: list[dict[str, Any]],
    *,
    market: str,
    date: str,
    updated_at: str,
    flow_by_symbol: dict[tuple[str, str, str], dict[str, Any]],
    selected_models: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    predictions = []
    for row in rows:
        source_price = float(row.get("official_close_price") or row.get("price") or 0)
        if source_price <= 0:
            continue
        group = group_name(row)
        flow = flow_by_symbol.get((market, date, str(row["symbol"]).upper()))
        extracted = extract_features(
            row,
            capital_flow=flow,
            shadow=_shadow_evidence(row),
        )
        lifecycle = row.get("_industry_lifecycle")
        if not isinstance(lifecycle, dict):
            lifecycle = analyze_industry_lifecycle(row, date)
        for code in HORIZONS:
            selection = (selected_models or {}).get((group, code)) or {
                "model_version": MODEL_VERSION, "weights": None,
            }
            arguments = {
                "chase_risk_points": float(extracted["evidence"]["chase_risk_points"]),
                "data_quality_pct": float(extracted["data_quality_pct"]),
                "trade_blocked": _trade_blocked(row),
            }
            features = dict(extracted["features"])
            features["industry_lifecycle"] = (
                float(lifecycle.get("shadow_score", 50.0)) / 100.0
                if code == "UP_60D" and group.endswith("_STOCK")
                else 0.5
            )
            if selection.get("weights"):
                result = learned_forecast(
                    features, code,
                    weights=selection["weights"], **arguments,
                )
            else:
                result = forecast(features, code, **arguments)
            evidence = dict(extracted["evidence"])
            evidence["trade_blocked"] = _trade_blocked(row)
            evidence["active_model_version"] = selection["model_version"]
            evidence["model_selected_before_session"] = True
            evidence["factor_explanation"] = explain_prediction(
                features, code, weights=selection.get("weights")
            )
            if code == "UP_60D" and group.endswith("_STOCK"):
                evidence["industry_lifecycle"] = copy.deepcopy(lifecycle)
            predictions.append({
                "market": market,
                "asset_group": group,
                "session_date": date,
                "symbol": str(row["symbol"]),
                "name": str(row.get("name") or row["symbol"]),
                "horizon_code": code,
                "model_version": selection["model_version"],
                "source_price": source_price,
                "data_quality_pct": extracted["data_quality_pct"],
                "features": features,
                "evidence": evidence,
                "trade_blocked": _trade_blocked(row),
                "created_at": updated_at,
                **result,
            })
    return predictions


def _bootstrap_archived_point_in_time_reports(
    reports_dir: Path,
    store: PredictionStore,
    calendar: OfficialMarketCalendar,
) -> dict[str, Any]:
    """Seed learning only from immutable reports that existed at prediction time."""
    if not (reports_dir / "archive").is_dir():
        return {"attempted": False, "sessions": 0, "predictions": 0, "matured": 0}
    with store.connect() as db:
        existing_sessions = {
            (str(row[0]), str(row[1]))
            for row in db.execute("SELECT market,session_date FROM market_sessions")
        }
    checkpoints: dict[tuple[str, str], tuple[str, list[dict[str, Any]]]] = {}
    rejected = Counter()
    for path in iter_archive_documents(reports_dir / "archive"):
        logical_name = path.name[:-3] if path.name.endswith(".json.gz") else path.name
        checkpoint_date = logical_name[:10]
        hinted_market = (
            "TW" if logical_name.endswith("-evening.json")
            else "US" if logical_name.endswith("-morning.json")
            else None
        )
        if hinted_market and (hinted_market, checkpoint_date) in existing_sessions:
            continue
        payload = _read_json(path)
        rows = payload.get("data") if isinstance(payload.get("data"), list) else []
        if not rows and isinstance(payload.get("watchlist"), list):
            # Archived briefing files intentionally stored the then-current
            # watchlist rather than today's full universe.  They are still
            # valid point-in-time training rows and are never expanded using
            # present-day information.
            rows = payload["watchlist"]
        period = str(payload.get("period") or "").lower()
        updated = str(payload.get("updated_at") or path.stem)
        for market, expected_period in (("TW", "evening"), ("US", "morning")):
            if period != expected_period:
                continue
            market_rows = [row for row in rows if isinstance(row, dict) and str(row.get("market") or "").upper() == market]
            date = _dominant_session(market_rows)
            if date and market_rows and (market, date) not in existing_sessions:
                reason = _checkpoint_close_reason(calendar, market, market_rows, updated)
                if reason:
                    rejected[reason] += 1
                    continue
                checkpoints[(market, date)] = (updated, market_rows)
    inserted = 0
    for (market, date), (updated, rows) in sorted(checkpoints.items(), key=lambda item: (item[0][1], item[0][0])):
        store.record_session(market, date, updated)
        store.record_prices(rows, date)
        for row in rows:
            if "ETF" not in str(row.get("type") or "").upper():
                row["_industry_lifecycle"] = analyze_industry_lifecycle(row, date)
        predictions = _make_predictions(
            rows,
            market=market,
            date=date,
            updated_at=updated,
            flow_by_symbol={},
        )
        inserted += store.insert_predictions(predictions)
        store.record_source_usage(
            date,
            "immutable_archive_bootstrap",
            read_count=len(rows),
            network_requests=0,
            cache_hits=len(rows),
        )
    matured = sum(store.settle_matured(market) for market in ("TW", "US"))
    return {
        "attempted": True,
        "sessions": len(checkpoints),
        "rejected_close_checks": dict(rejected),
        "predictions": inserted,
        "matured": matured,
        "source": "private evidence backup plus missing reports/archive checkpoints",
        "historical_lab_proxy_used_for_training": False,
    }


def _ranking_score(prediction: dict[str, Any]) -> float:
    if prediction["target_side"] == "DOWN":
        magnitude = max(0.0, -float(prediction["expected_return_pct"]))
        return float(prediction["probability_pct"]) * 0.72 + min(30.0, magnitude) * 0.93
    positive_return = max(-10.0, min(40.0, float(prediction["expected_return_pct"])))
    return (
        float(prediction["probability_pct"]) * 0.43
        + float(prediction["buyability_score"]) * 0.37
        + (positive_return + 10.0) * 0.40
        - float(prediction["downside_risk_pct"]) * 0.08
    )


def _ensure_latest_paper_portfolios(
    store: PredictionStore,
    predictions: list[dict[str, Any]],
    *,
    created_at: str,
) -> int:
    """Create the three requested accounts from each market's latest checkpoint."""
    created = 0
    for market in ("TW", "US"):
        capital, currency = PORTFOLIO_CAPITAL[market]
        for code in PORTFOLIO_HORIZONS:
            eligible = [
                item for item in predictions
                if item["market"] == market
                and item["horizon_code"] == code
                and item["target_side"] == "UP"
                and float(item["buyability_score"]) > 0
                and float(item["data_quality_pct"]) >= MIN_PORTFOLIO_QUALITY
                and float(item["probability_pct"]) >= 55.0
                and float(item["expected_return_pct"]) > 0
            ]
            eligible.sort(key=lambda item: (-_ranking_score(item), item["symbol"]))
            picks = eligible[:5]
            if not picks:
                continue
            session = str(picks[0]["session_date"])
            picks = [item for item in picks if str(item["session_date"]) == session]
            weight = round(1.0 / len(picks), 10)
            positions = [
                {
                    "symbol": item["symbol"], "rank": rank,
                    "weight": weight, "entry_price": item["source_price"],
                }
                for rank, item in enumerate(picks, 1)
            ]
            if store.create_portfolio(
                {
                    "market": market, "horizon_code": code, "session_date": session,
                    "capital": capital, "currency": currency,
                    "horizon_sessions": HORIZONS[code]["sessions"], "created_at": created_at,
                },
                positions,
            ):
                created += 1
    return created


def _compact_prediction(row: dict[str, Any]) -> dict[str, Any]:
    evidence = row.get("evidence") or {}
    compact = {
        "symbol": row["symbol"],
        "name": row["name"],
        "market": row["market"],
        "asset_group": row["asset_group"],
        "session_date": row["session_date"],
        "horizon_code": row["horizon_code"],
        "model_version": row["model_version"],
        "target_side": row["target_side"],
        "probability_pct": row["probability_pct"],
        "expected_return_pct": row["expected_return_pct"],
        "buyability_score": row["buyability_score"],
        "downside_risk_pct": row["downside_risk_pct"],
        "data_quality_pct": row["data_quality_pct"],
        "chase_risk_points": evidence.get("chase_risk_points", 0),
        "trade_blocked": (True if row.get("trade_blocked") is True or evidence.get("trade_blocked") is True
                          else False if row.get("trade_blocked") is False or evidence.get("trade_blocked") is False
                          else None),
        "ranking_score": round(_ranking_score(row), 2),
        "factor_explanation": copy.deepcopy(evidence.get("factor_explanation") or {}),
    }
    for key in ("created_at", "source_price", "horizon_sessions", "status", "outcome_session_date",
                "outcome_price", "realized_return_pct", "direction_correct"):
        compact[key] = row.get(key)
    compact["trade_block_evidence_recorded"] = isinstance(evidence.get("trade_blocked"), bool)
    if row.get("recent_outcomes"):
        compact["recent_outcomes"] = [_compact_prediction(item) for item in row["recent_outcomes"]]
    if row.get("horizon_code") == "UP_60D" and isinstance(evidence.get("industry_lifecycle"), dict):
        compact["industry_lifecycle"] = copy.deepcopy(evidence["industry_lifecycle"])
    return compact


def _build_public_contract(
    predictions: list[dict[str, Any]],
    *,
    updated_at: str,
    period: str,
    market_status: dict[str, dict[str, Any]],
    store: PredictionStore,
    inserted: int,
    matured: int,
    portfolios_settled: int,
    archive_bootstrap: dict[str, Any],
    maintenance: dict[str, Any],
    input_symbol_count: int,
    forward_outcomes: dict[str, Any],
    factor_discovery: dict[str, Any],
) -> dict[str, Any]:
    compact = [_compact_prediction(row) for row in predictions]
    grouped: dict[str, dict[str, list[dict[str, Any]]]] = {
        group: {code: [] for code in HORIZONS} for group in GROUPS
    }
    symbols: dict[str, dict[str, Any]] = {}
    for row in compact:
        grouped.setdefault(row["asset_group"], {}).setdefault(row["horizon_code"], []).append(row)
        key = f'{row["market"]}:{row["symbol"]}'
        symbol = symbols.setdefault(key, {
            "symbol": row["symbol"], "name": row["name"], "market": row["market"],
            "asset_group": row["asset_group"], "session_date": row["session_date"], "horizons": {},
        })
        horizon_payload = {
            key: row[key] for key in (
                "target_side", "probability_pct", "expected_return_pct", "buyability_score",
                "downside_risk_pct", "data_quality_pct", "chase_risk_points", "trade_blocked",
                "ranking_score", "model_version", "factor_explanation",
                "session_date", "created_at", "source_price", "horizon_sessions", "status",
                "outcome_session_date", "outcome_price", "realized_return_pct", "direction_correct",
                "trade_block_evidence_recorded",
            )
        }
        if row.get("recent_outcomes"):
            horizon_payload["recent_outcomes"] = row["recent_outcomes"]
        if isinstance(row.get("industry_lifecycle"), dict):
            horizon_payload["industry_lifecycle"] = copy.deepcopy(row["industry_lifecycle"])
        symbol["horizons"][row["horizon_code"]] = horizon_payload
    rankings: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for group, horizons in grouped.items():
        rankings[group] = {}
        for code, values in horizons.items():
            ordered = sorted(values, key=lambda item: (-item["ranking_score"], item["symbol"]))
            rankings[group][code] = [dict(item, rank=index + 1) for index, item in enumerate(ordered[:10])]

    learning = {}
    for group in GROUPS:
        market = group.split("_", 1)[0]
        learning[group] = {}
        for code in HORIZONS:
            challenger = store.latest_challenger(market, group, code)
            control = store.control_state(market, group, code)
            learning[group][code] = (
                {
                    "status": challenger["status"],
                    "model_version": challenger["model_version"],
                    "trained_through": challenger["trained_through"],
                    "sample_count": challenger["sample_count"],
                    "session_count": challenger["session_count"],
                    "metrics": challenger["metrics"],
                    "qualified_for_promotion": challenger_qualification(challenger)[0],
                    "control": control,
                    "automatic_shadow_promotion": True,
                    "promotion_scope": SHADOW_PROMOTION_SCOPE,
                    "changes_formal_v6": False,
                }
                if challenger else {
                    "status": "collecting_point_in_time_outcomes",
                    "control": control,
                    "automatic_shadow_promotion": True,
                    "promotion_scope": SHADOW_PROMOTION_SCOPE,
                    "changes_formal_v6": False,
                }
            )
    return {
        "schema_version": SCHEMA_VERSION,
        "contract_version": REPORT_VERSION,
        "model_version": MODEL_VERSION,
        "updated_at": updated_at,
        "period": period,
        "mode": "independent_prediction_engine",
        "status": "ready" if predictions else "collecting",
        "policy": {
            "formal_v6_unchanged": True,
            "existing_5d_ledger_unchanged": True,
            "existing_60d_ledger_unchanged": True,
            "large_buy_collector_unchanged": True,
            "large_buy_used_as_read_only_evidence": True,
            "news_used_as_point_in_time_evidence": True,
            "future_outcomes_forbidden": True,
            "new_checkpoints_require_verified_close": True,
            "existing_frozen_records_revalidated": False,
            "historical_close_risk": "existing records may predate close validation; not rewritten or certified",
            "same_session_gain_direction_bonus": 0,
            "continuation_allowed_when_independent_evidence_supports": True,
            "automatic_orders": False,
            "controlled_shadow_auto_promotion": True,
            "formal_v6_auto_promotion": False,
            "promotion_requires_distinct_session_wins": 3,
            "automatic_shadow_rollback_after_failures": 2,
            "self_learning_scope": "independent_prediction_engine_only",
            "network_requests": 0,
        },
        "market_status": market_status,
        "horizons": HORIZONS,
        "run_summary": {
            "latest_prediction_count": len(predictions),
            "inserted_predictions": inserted,
            "matured_predictions": matured,
            "settled_portfolios": portfolios_settled,
            "symbol_count": len(symbols),
            "current_universe_count": input_symbol_count,
            "waiting_for_market_checkpoint_count": max(0, input_symbol_count - len(symbols)),
            "archive_bootstrap": archive_bootstrap,
        },
        "forward_outcome_ledger": forward_outcomes,
        "factor_discovery": factor_discovery,
        "rankings": rankings,
        "symbols": symbols,
        "learning": learning,
        "model_competition_history": store.recent_control_events(),
        "paper_portfolios": {
            "capital_policy": {
                "TW": {"capital": 1_000_000, "currency": "TWD"},
                "US": {"capital": 1_000_000, "currency": "USD"},
                "horizons": list(PORTFOLIO_HORIZONS),
                "selection": "每市場、每週期獨立選擇最多5檔，等權重；無合格標的則保留現金",
            },
            "summary": store.portfolio_summary(),
            "recent": store.recent_portfolios(),
        },
        "database": store.health(),
        "capacity_maintenance": maintenance,
        "disclaimer": "研究與向前驗證用途，不保證獲利，不連券商且不自動下單。",
    }


def _selected_models(store: PredictionStore) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (group, code): store.selected_model(group.split("_", 1)[0], group, code)
        for group in GROUPS for code in HORIZONS
    }


def _train_and_compete(store: PredictionStore, *, updated_at: str) -> dict[str, Any]:
    trained = evaluated = promoted = rolled_back = 0
    notifications: list[dict[str, str]] = []
    for group in GROUPS:
        market = group.split("_", 1)[0]
        for code in HORIZONS:
            selected = store.selected_model(market, group, code)
            challenger = fit_challenger(
                store.training_rows(market, group, code),
                market=market,
                asset_group=group,
                horizon_code=code,
                created_at=updated_at,
                benchmark_weights=selected.get("weights"),
                benchmark_model_version=str(selected.get("model_version") or STABLE_MODEL_VERSION),
            )
            if not challenger:
                continue
            trained += 1
            store.save_model(challenger)
            qualified, reasons = challenger_qualification(challenger)
            before = store.control_state(market, group, code)
            after = store.evaluate_candidate(
                challenger,
                qualified=qualified,
                reasons=reasons,
                promotion_scope=SHADOW_PROMOTION_SCOPE,
            )
            if before.get("last_evaluated_through") != after.get("last_evaluated_through"):
                evaluated += 1
            if before["active_model_version"] != after["active_model_version"]:
                if after["active_model_version"] == STABLE_MODEL_VERSION or after["status"].startswith("rolled_back"):
                    rolled_back += 1
                    event = "rolled_back"
                    action = "自動退版"
                else:
                    promoted += 1
                    event = "promoted"
                    action = "自動升級"
                notifications.append({
                    "id": f"prediction-model:{group}:{code}:{after.get('last_evaluated_through')}:{event}",
                    "event": event,
                    "message": (
                        f"🧠 模型成長｜{group}／{code} {action}："
                        f"{before.get('active_model_version')} → {after.get('active_model_version')}。"
                        "只影響獨立影子預判；正式V6未變更。"
                    ),
                })
    return {
        "challengers_trained": trained,
        "new_session_evaluations": evaluated,
        "controlled_shadow_promotions": promoted,
        "controlled_shadow_rollbacks": rolled_back,
        "formal_v6_promotions": 0,
        "pending_notifications": notifications,
    }


def _forward_ledger_reference(reports_dir: Path, contract: dict[str, Any]) -> dict[str, Any]:
    """Reference the existing same-batch full ledger; never discard its records.

    The standalone ledger is already published by run_prediction_engine. Verify
    the actual bytes against the same encoding and in-memory object before
    allowing the compact index to point to it.
    """
    value = contract.get("forward_outcome_ledger")
    batch = contract.get("updated_at")
    if not isinstance(value, dict) or not batch or value.get("updated_at") != batch:
        raise RuntimeError("prediction engine forward ledger batch mismatch")
    filename = "forward_outcome_ledger.json"
    raw = (reports_dir / filename).read_bytes()
    expected = json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")
    if raw != expected:
        raise RuntimeError("prediction engine forward ledger content mismatch")
    return {
        "format": "external_json_v1",
        "path": filename,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "bytes": len(raw),
        "updated_at": batch,
        "complete_payload_inline": False,
    }


def _write_chunked_contract(
    reports_dir: Path,
    contract: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Publish a tiny index plus lazy-loaded group/horizon files."""
    forward_ledger_reference = _forward_ledger_reference(reports_dir, contract)
    symbols = contract.get("symbols") or {}
    rankings = contract.get("rankings") or {}
    data_files: dict[str, dict[str, Any]] = {}
    sizes: dict[str, int] = {}
    live_files = set()
    sharded_contracts = 0
    for group in GROUPS:
        data_files[group] = {}
        for code in HORIZONS:
            filename = f"prediction_engine_data_{group}_{code}.json"
            predictions = []
            for symbol in symbols.values():
                if symbol.get("asset_group") != group:
                    continue
                horizon = (symbol.get("horizons") or {}).get(code)
                if not isinstance(horizon, dict):
                    continue
                predictions.append({
                    "symbol": symbol.get("symbol"), "name": symbol.get("name"),
                    "market": symbol.get("market"), "asset_group": group,
                    "session_date": symbol.get("session_date"), "horizon_code": code,
                    **horizon,
                })
            payload = {
                "schema_version": contract["schema_version"],
                "contract_version": contract["contract_version"],
                "updated_at": contract["updated_at"],
                "group": group,
                "horizon_code": code,
                "rankings": (rankings.get(group) or {}).get(code) or [],
                "predictions": predictions,
            }
            parts = _split_public_chunk(payload)
            if len(parts) == 1:
                live_files.add(filename)
                sizes[filename] = _write_json(reports_dir / filename, parts[0])
                data_files[group][code] = filename
                continue

            sharded_contracts += 1
            part_files = []
            for part_number, part in enumerate(parts, start=1):
                part_filename = (
                    f"prediction_engine_data_{group}_{code}_part{part_number:02d}.json"
                )
                live_files.add(part_filename)
                size = _write_json(reports_dir / part_filename, part)
                if size > MAX_PUBLIC_CHUNK_BYTES:
                    (reports_dir / part_filename).unlink(missing_ok=True)
                    raise RuntimeError(
                        f"prediction engine chunk {part_filename} exceeded "
                        f"{MAX_PUBLIC_CHUNK_BYTES} bytes"
                    )
                sizes[part_filename] = size
                part_files.append(part_filename)
            data_files[group][code] = {
                "format": "sharded_json_v1",
                "parts": part_files,
            }
    for stale in reports_dir.glob("prediction_engine_data_*.json"):
        if stale.name not in live_files:
            stale.unlink()
    index = {
        key: value for key, value in contract.items()
        if key not in {"symbols", "rankings"}
    }
    index["forward_outcome_ledger"] = forward_ledger_reference
    index["data_files"] = data_files
    index["delivery"] = {
        "mode": "lazy_group_horizon_chunks",
        "combined_file_limit_removed": True,
        "index_max_bytes": MAX_PUBLIC_INDEX_BYTES,
        "chunk_max_bytes": MAX_PUBLIC_CHUNK_BYTES,
        "chunk_count": len(sizes),
        "sharded_contracts": sharded_contracts,
    }
    index_size = _write_json(reports_dir / "prediction_engine.json", index)
    if index_size > MAX_PUBLIC_INDEX_BYTES:
        (reports_dir / "prediction_engine.json").unlink(missing_ok=True)
        raise RuntimeError(
            f"prediction engine index exceeded {MAX_PUBLIC_INDEX_BYTES} bytes"
        )
    return index, {
        "index_bytes": index_size,
        "chunk_count": len(sizes),
        "largest_chunk_bytes": max(sizes.values(), default=0),
        "total_chunk_bytes": sum(sizes.values()),
    }


def run_prediction_engine(
    reports_dir: Path,
    rows: list[dict[str, Any]],
    *,
    period: str,
    updated_at: str,
    intraday: bool,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Run one isolated checkpoint and return the compact public contract."""
    reports_dir = Path(reports_dir)
    frozen_rows = copy.deepcopy([row for row in rows if isinstance(row, dict)])
    database_path = Path(
        db_path
        or os.getenv("PREDICTION_ENGINE_DB")
        or reports_dir.parent / ".prediction_engine" / "prediction_engine.sqlite3"
    )
    max_bytes = configured_max_bytes()
    store, evidence_restore = open_store_with_private_backup(
        database_path, max_bytes=max_bytes
    )
    calendar = OfficialMarketCalendar(
        reports_dir / "official_market_calendar.json", auto_refresh=False, allow_network=False
    )
    archive_bootstrap = _bootstrap_archived_point_in_time_reports(reports_dir, store, calendar)
    archive_bootstrap["private_evidence_restore"] = evidence_restore
    selected_models = _selected_models(store)
    flow_payload = _read_json(reports_dir / "capital_flow_daily.json")
    flow_by_symbol = _capital_flow_index(flow_payload)
    inserted = matured = portfolios_settled = 0
    forward_candidates = forward_results = 0
    market_status: dict[str, dict[str, Any]] = {}

    by_market: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in frozen_rows:
        market = str(row.get("market") or "").upper()
        if market in ("TW", "US") and row.get("symbol"):
            by_market[market].append(row)

    for market in ("TW", "US"):
        market_rows = by_market.get(market, [])
        date = _dominant_session(market_rows)
        ready = bool(date and market_rows and _market_ready(market, period, intraday))
        close_reason = _checkpoint_close_reason(calendar, market, market_rows, updated_at) if ready else None
        ready = ready and close_reason is None
        market_status[market] = {
            "ready_for_checkpoint": ready,
            "session_date": date or None,
            "row_count": len(market_rows),
            "checkpoint": "evening" if market == "TW" else "morning",
            "reason": "completed_close_checkpoint" if ready else close_reason or (
                "intraday_never_freezes" if intraday else "waiting_for_market_checkpoint"
            ),
        }
        if not ready:
            continue
        # Advance previously frozen cohorts before creating today's cohort.
        # The signal session therefore cannot ever become its own answer.
        forward_results += store.advance_forward_outcomes(
            market,
            date,
            market_rows,
            updated_at,
            horizons=FORWARD_OUTCOME_HORIZONS,
            round_trip_cost_pct=FORWARD_OUTCOME_COST_PCT[market],
        )
        store.record_session(market, date, updated_at)
        store.record_prices(market_rows, date)
        matured += store.settle_matured(market)
        portfolios_settled += store.settle_portfolios(market)

        for row in market_rows:
            if "ETF" not in str(row.get("type") or "").upper():
                row["_industry_lifecycle"] = analyze_industry_lifecycle(row, date)
        predictions = _make_predictions(
            market_rows,
            market=market,
            date=date,
            updated_at=updated_at,
            flow_by_symbol=flow_by_symbol,
            selected_models=selected_models,
        )
        inserted += store.insert_predictions(predictions)
        forward_candidates += store.record_forward_cohort(
            market, date, market_rows, updated_at
        )
        store.record_source_usage(
            date,
            "existing_app_completed_reports",
            read_count=len(market_rows),
            network_requests=0,
            cache_hits=len(market_rows),
        )

    competition = _train_and_compete(store, updated_at=updated_at)
    latest = store.latest_predictions()
    _ensure_latest_paper_portfolios(store, latest, created_at=updated_at)
    maintenance = store.maintain_capacity()
    forward_outcomes = store.forward_outcome_summary(FORWARD_OUTCOME_HORIZONS)
    factor_discovery = build_factor_discovery(store.training_rows, GROUPS)
    forward_outcomes.update({
        "version": 1,
        "title": "台股／美股多期間真實答案帳本",
        "updated_at": updated_at,
        "mode": "forward_only_shadow_answers",
        "horizons": FORWARD_OUTCOME_HORIZONS,
        "policy": {
            "entry": "訊號日收盤凍結，下一完成交易日正式開盤",
            "all_stocks_recorded": True,
            "same_day_backfill_forbidden": True,
            "future_data_forbidden": True,
            "corporate_actions_adjusted": True,
            "markets_separated": True,
            "minimum_learning_sessions": 20,
            "minimum_learning_samples": 100,
            "early_diagnostic_sessions": [1, 3, 5],
            "early_diagnostics_never_promote_models": True,
            "shadow_learning_only": True,
            "industry_lifecycle_60d_only": True,
            "industry_lifecycle_preliminary_review_sessions": 20,
            "industry_lifecycle_comparison_sessions": 60,
            "industry_lifecycle_formal_promotion_requires_owner_approval": True,
            "formal_v6_modified": False,
            "automatic_orders": False,
            "round_trip_cost_pct": FORWARD_OUTCOME_COST_PCT,
        },
        "run": {
            "inserted_candidates": forward_candidates,
            "settled_results": forward_results,
        },
    })
    contract = _build_public_contract(
        latest,
        updated_at=updated_at,
        period=period,
        market_status=market_status,
        store=store,
        inserted=inserted,
        matured=matured,
        portfolios_settled=portfolios_settled,
        archive_bootstrap=archive_bootstrap,
        maintenance=maintenance,
        forward_outcomes=forward_outcomes,
        factor_discovery=factor_discovery,
        input_symbol_count=len({
            (str(row.get("market") or "").upper(), str(row.get("symbol") or "").upper())
            for row in frozen_rows if row.get("symbol")
        }),
    )
    _write_json(reports_dir / "forward_outcome_ledger.json", forward_outcomes, compact=False)
    contract["run_summary"]["model_competition"] = competition
    index, delivery_health = _write_chunked_contract(reports_dir, contract)
    health = {
        "forward_date_audit": date_audit_summary(database_path, reports_dir / "official_market_calendar.json"),
        "status": "ok" if contract["database"]["capacity_status"] == "ok" else "warning",
        "checked_at": updated_at,
        "delivery": delivery_health,
        "database": contract["database"],
        "formal_pipeline_continues": True,
        "formal_v6_unchanged": True,
        "existing_ledgers_unchanged": True,
        "network_requests": 0,
    }
    _write_json(reports_dir / "prediction_engine_health.json", health, compact=False)
    return index
