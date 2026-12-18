"""Observe whether forward-validation evidence advances on completed sessions.

This module is deliberately downstream of every model and ledger.  It reads
their completed-session counters, records health, and prepares user notices;
it cannot change rankings, weights, forecasts, or orders.
"""

from __future__ import annotations

from completed_us_session import completed_us_session

from collections import Counter
from datetime import datetime
import json
from pathlib import Path
from typing import Any, Iterable


SCHEMA_VERSION = 1
MARKETS = ("TW", "US")
CLOSED_PERIOD = {"TW": "evening", "US": "morning"}
MARKET_LABEL = {"TW": "台股", "US": "美股"}
LEVEL_ORDER = {"ok": 0, "warning": 1, "critical": 2}
SIGNAL_WARNING_DAYS = 5
SIGNAL_CRITICAL_DAYS = 10


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _market_session(rows: Iterable[dict[str, Any]], market: str) -> str:
    stock_dates = [
        str(row.get("official_session_date") or "")
        for row in rows
        if str(row.get("market") or "").upper() == market
        and "ETF" not in str(row.get("type") or "").upper()
        and row.get("official_session_date")
    ]
    dates = stock_dates or [
        str(row.get("official_session_date") or "")
        for row in rows
        if str(row.get("market") or "").upper() == market
        and row.get("official_session_date")
    ]
    return Counter(dates).most_common(1)[0][0] if dates else ""


def _empty_market() -> dict[str, Any]:
    return {
        "status": "initializing",
        "last_session_date": "",
        "last_completed_days": 0,
        "last_progress_at": None,
        "stalled_sessions": 0,
        "alert_notified": False,
        "detail": "等待第一個完成交易日建立基準",
    }


def _empty_signal_market() -> dict[str, Any]:
    return {
        "status": "initializing",
        "last_session_date": "",
        "last_validation_days": 0,
        "last_trade_signal_samples": 0,
        "direction_samples": 0,
        "stagnant_sessions": 0,
        "last_signal_growth_at": None,
        "trade_signal_contract_version": 1,
        "alert_notified": False,
        "detail": "等待方向樣本建立交易訊號監控基準",
    }


def _empty_state(updated_at: str, validation: dict[str, Any]) -> dict[str, Any]:
    days = int(validation.get("trading_days_collected") or 0)
    samples = int(validation.get("eligible_samples") or 0)
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": updated_at,
        "status": "ok",
        "mode": "completed_session_observer_only",
        "current": {
            "trading_days_collected": days,
            "target_trading_days": int(validation.get("target_trading_days") or 60),
            "remaining_trading_days": int(validation.get("remaining_trading_days") or max(60 - days, 0)),
            "eligible_samples": samples,
        },
        "markets": {market: _empty_market() for market in MARKETS},
        "signal_health": {market: _empty_signal_market() for market in MARKETS},
        "weekly_baseline": {
            "date": updated_at[:10],
            "trading_days_collected": days,
            "eligible_samples": samples,
        },
        "last_weekly_summary_date": None,
        "pending_notifications": [],
        "policy": {
            "warning_after_missed_sessions": 1,
            "critical_after_missed_sessions": 2,
            "trade_signal_warning_after_sessions": SIGNAL_WARNING_DAYS,
            "trade_signal_critical_after_sessions": SIGNAL_CRITICAL_DAYS,
            "weekends_and_holidays_ignored": True,
            "isolated_invalid_sessions_ignored": True,
            "same_session_runs_deduplicated": True,
            "changes_rankings": False,
            "changes_weights": False,
            "places_orders": False,
        },
    }


def _load_state(path: Path, updated_at: str, validation: dict[str, Any]) -> dict[str, Any]:
    state = _read(path)
    if state.get("schema_version") != SCHEMA_VERSION:
        return _empty_state(updated_at, validation)
    markets = state.get("markets")
    if not isinstance(markets, dict):
        return _empty_state(updated_at, validation)
    for market in MARKETS:
        if not isinstance(markets.get(market), dict):
            markets[market] = _empty_market()
    signal_health = state.get("signal_health")
    if not isinstance(signal_health, dict):
        state["signal_health"] = {market: _empty_signal_market() for market in MARKETS}
    else:
        for market in MARKETS:
            if not isinstance(signal_health.get(market), dict):
                signal_health[market] = _empty_signal_market()
    if not isinstance(state.get("pending_notifications"), list):
        state["pending_notifications"] = []
    return state


def _completed_days(validation: dict[str, Any], million: dict[str, Any], market: str) -> int:
    track = (
        ((validation.get("tracks") or {}).get("million_forward_60d") or {}).get(market)
        or {}
    )
    if track.get("completed_days") is not None:
        return int(track.get("completed_days") or 0)
    return int(((million.get("markets") or {}).get(market) or {}).get("completed_days") or 0)


def _signal_totals(performance: dict[str, Any], market: str) -> tuple[int, int, int, int]:
    group = ((performance.get("groups") or {}).get(f"{market}_STOCK") or {})
    direction = ((group.get("horizons") or {}).get("1") or {})
    trades = ((group.get("trade_signals") or {}).get("1") or {})
    market_days = int(
        (((performance.get("ab_testing") or {}).get("markets") or {}).get(market) or {}).get(
            "trading_days_collected"
        )
        or 0
    )
    contract_version = int(
        ((performance.get("trade_signal_contract") or {}).get("version")) or 1
    )
    return (
        int(direction.get("samples") or 0),
        int(trades.get("samples") or 0),
        market_days,
        contract_version,
    )


def _signal_diagnostics(performance: dict[str, Any], market: str) -> dict[str, Any]:
    group = ((performance.get("groups") or {}).get(f"{market}_STOCK") or {})
    diagnostics = group.get("trade_signal_diagnostics")
    return diagnostics if isinstance(diagnostics, dict) else {}


def _queue(state: dict[str, Any], event: dict[str, Any]) -> None:
    pending = [item for item in state.get("pending_notifications", []) if isinstance(item, dict)]
    if any(item.get("id") == event["id"] for item in pending):
        return
    pending.append(event)
    state["pending_notifications"] = pending[-12:]


def _alert_event(
    market: str,
    session_date: str,
    level: str,
    stalled: int,
    completed: int,
    updated_at: str,
) -> dict[str, Any]:
    icon = "🔴" if level == "critical" else "⚠️"
    return {
        "id": f"stall:{market}:{session_date}:{level}:{stalled}",
        "type": "validation_stall",
        "market": market,
        "level": level,
        "created_at": updated_at,
        "message": (
            f"{icon} 60日驗證進度提醒：{MARKET_LABEL[market]}已完成 {session_date}，"
            f"但驗證仍為 {completed} 天；連續 {stalled} 個應前進交易日沒有增加。"
            "只通報檢查，不改模型、權重或正式排名。"
        ),
    }


def _recovery_event(
    market: str,
    session_date: str,
    previous: int,
    completed: int,
    updated_at: str,
) -> dict[str, Any]:
    return {
        "id": f"recovery:{market}:{session_date}:{completed}",
        "type": "validation_recovery",
        "market": market,
        "level": "ok",
        "created_at": updated_at,
        "message": (
            f"✅ 60日驗證恢復：{MARKET_LABEL[market]}進度已由 {previous} 增至 "
            f"{completed} 天（{session_date}），停滯警示解除。"
        ),
    }


def _resolve_alert(state: dict[str, Any], market: str) -> bool:
    """Discard undelivered stale alerts and report whether one was delivered."""
    state["pending_notifications"] = [
        item
        for item in state.get("pending_notifications", [])
        if not (
            isinstance(item, dict)
            and item.get("market") == market
            and item.get("type") in {"validation_stall", "validation_regression"}
        )
    ]
    return bool(state["markets"][market].get("alert_notified"))


def _isolated_resolution_event(
    market: str,
    session_date: str,
    updated_at: str,
) -> dict[str, Any]:
    return {
        "id": f"isolated-resolution:{market}:{session_date}",
        "type": "validation_recovery",
        "market": market,
        "level": "ok",
        "created_at": updated_at,
        "message": (
            f"✅ 60日驗證提醒解除：{MARKET_LABEL[market]} {session_date} 已確認為資料隔離日，"
            "不列入停滯次數；模型、權重與正式排名均未變更。"
        ),
    }


def _signal_alert_event(
    market: str,
    level: str,
    stagnant: int,
    direction_samples: int,
    trade_samples: int,
    updated_at: str,
) -> dict[str, Any]:
    icon = "🔴" if level == "critical" else "⚠️"
    return {
        "id": f"trade-signal:{market}:{level}:{stagnant}:{trade_samples}",
        "type": "trade_signal_stagnation",
        "market": market,
        "level": level,
        "created_at": updated_at,
        "message": (
            f"{icon} 模型成長提醒：{MARKET_LABEL[market]}已有 {direction_samples} 筆方向結果，"
            f"但完整交易訊號連續 {stagnant} 個有效交易日沒有增加（目前 {trade_samples} 筆）。"
            "請檢查買點門檻與資料契約；只啟動影子診斷，不放寬正式條件、不改排名或下單。"
        ),
    }


def _signal_recovery_event(
    market: str,
    previous: int,
    current: int,
    updated_at: str,
) -> dict[str, Any]:
    return {
        "id": f"trade-signal-recovery:{market}:{current}",
        "type": "trade_signal_recovery",
        "market": market,
        "level": "ok",
        "created_at": updated_at,
        "message": (
            f"✅ 模型成長訊號恢復：{MARKET_LABEL[market]}完整交易訊號已由 {previous} 筆增至 "
            f"{current} 筆；零樣本／停滯提醒解除。正式V6仍維持不變。"
        ),
    }


def _resolve_signal_alert(state: dict[str, Any], market: str) -> bool:
    state["pending_notifications"] = [
        item
        for item in state.get("pending_notifications", [])
        if not (
            isinstance(item, dict)
            and item.get("market") == market
            and item.get("type") == "trade_signal_stagnation"
        )
    ]
    return bool(state["signal_health"][market].get("alert_notified"))


def _observe_signal_health(
    state: dict[str, Any],
    performance: dict[str, Any],
    market: str,
    session_date: str,
    updated_at: str,
) -> None:
    direction_samples, trade_samples, validation_days, contract_version = _signal_totals(
        performance, market
    )
    diagnostics = _signal_diagnostics(performance, market)
    signal = state["signal_health"][market]
    previous_contract = int(signal.get("trade_signal_contract_version") or 1)
    previous_samples = int(signal.get("last_trade_signal_samples") or 0)
    previous_days = int(signal.get("last_validation_days") or 0)
    last_session = str(signal.get("last_session_date") or "")
    old_status = str(signal.get("status") or "initializing")

    signal["direction_samples"] = direction_samples
    if contract_version != previous_contract:
        _resolve_signal_alert(state, market)
        signal.update({
            "status": "initializing",
            "last_session_date": session_date,
            "last_validation_days": validation_days,
            "last_trade_signal_samples": trade_samples,
            "trade_signal_contract_version": contract_version,
            "stagnant_sessions": 0,
            "last_signal_growth_at": None,
            "alert_notified": False,
            "detail": (
                f"交易訊號契約已升級為 V{contract_version}；"
                "從新契約的下一個完成交易日重新觀察，不回填舊樣本"
            ),
        })
        return
    signal["trade_signal_contract_version"] = contract_version
    if not session_date or direction_samples <= 0:
        signal.update({
            "status": "initializing",
            "last_trade_signal_samples": trade_samples,
            "last_validation_days": validation_days,
            "detail": "方向樣本尚未建立，暫不判定交易訊號停滯",
        })
        return

    # V2 reports expose a reasoned diagnostic contract.  A zero trigger count
    # is not a stalled pipeline when no setup qualified, or when the frozen
    # buy zone was simply not traded.  Only malformed setup fields or missing
    # completed-session OHLC should raise a system warning.  Older reports
    # without diagnostics retain the conservative legacy stagnation check.
    if diagnostics:
        qualified = int(diagnostics.get("qualified_setups") or 0)
        evaluated = int(diagnostics.get("evaluated_setups") or 0)
        triggered = int(diagnostics.get("triggered_setups") or trade_samples)
        pending = int(diagnostics.get("pending_setups") or 0)
        untouched = int(diagnostics.get("untouched_entry_zones") or 0)
        contract_errors = int(diagnostics.get("data_contract_errors") or 0)
        diagnosis = str(diagnostics.get("diagnosis") or "")
        signal.update({
            "last_session_date": session_date,
            "last_validation_days": validation_days,
            "last_trade_signal_samples": trade_samples,
            "qualified_setups": qualified,
            "evaluated_setups": evaluated,
            "pending_setups": pending,
            "untouched_entry_zones": untouched,
            "data_contract_errors": contract_errors,
            "diagnosis": diagnosis,
        })
        if contract_errors:
            level = "critical" if contract_errors >= 10 else "warning"
            signal.update({
                "status": level,
                "stagnant_sessions": 0,
                "detail": (
                    f"方向結果 {direction_samples} 筆；合格進場設定 {qualified} 筆、"
                    f"已評估 {evaluated} 筆，其中 {contract_errors} 筆缺少有效進場區或完整OHLC"
                ),
            })
            return

        _resolve_signal_alert(state, market)
        signal["alert_notified"] = False
        signal["status"] = "ok"
        signal["stagnant_sessions"] = 0
        if trade_samples > previous_samples:
            signal["last_signal_growth_at"] = updated_at
        if triggered:
            signal["detail"] = (
                f"方向結果 {direction_samples} 筆；合格進場設定 {qualified} 筆，"
                f"已有 {triggered} 筆實際觸及凍結買進區"
            )
        elif qualified:
            signal["detail"] = (
                f"方向結果 {direction_samples} 筆；合格進場設定 {qualified} 筆，"
                f"其中 {untouched} 筆尚未觸及凍結買進區、{pending} 筆等待下一交易日；"
                "0筆成交觸發不是資料缺漏"
            )
        else:
            signal["detail"] = (
                f"方向結果 {direction_samples} 筆；目前沒有股票通過正式短線進場條件，"
                "因此完整交易訊號為0，不代表資料未更新"
            )
        return

    if not last_session:
        stagnant = validation_days if trade_samples == 0 else 0
    elif session_date == last_session and validation_days <= previous_days:
        if trade_samples <= previous_samples:
            return
        stagnant = 0
    elif trade_samples > previous_samples:
        stagnant = 0
    else:
        stagnant = int(signal.get("stagnant_sessions") or 0) + max(
            validation_days - previous_days, 1
        )

    signal.update({
        "last_session_date": session_date,
        "last_validation_days": validation_days,
        "last_trade_signal_samples": trade_samples,
        "stagnant_sessions": stagnant,
    })
    if trade_samples > previous_samples:
        signal.update({
            "status": "ok",
            "last_signal_growth_at": updated_at,
            "detail": f"完整交易訊號已增加至 {trade_samples} 筆",
        })
        if old_status in {"warning", "critical"}:
            notified = _resolve_signal_alert(state, market)
            if notified:
                _queue(state, _signal_recovery_event(
                    market, previous_samples, trade_samples, updated_at
                ))
            else:
                signal["alert_notified"] = False
        return

    level = (
        "critical" if stagnant >= SIGNAL_CRITICAL_DAYS
        else "warning" if stagnant >= SIGNAL_WARNING_DAYS
        else "ok"
    )
    signal.update({
        "status": level,
        "detail": (
            f"已有 {direction_samples} 筆方向結果；完整交易訊號 {trade_samples} 筆，"
            f"連續 {stagnant} 個有效交易日未增加"
        ),
    })
    if level in {"warning", "critical"} and old_status != level:
        _queue(state, _signal_alert_event(
            market, level, stagnant, direction_samples, trade_samples, updated_at
        ))


def _sync_signal_contract_versions(
    state: dict[str, Any],
    performance: dict[str, Any],
    rows: list[dict[str, Any]],
    updated_at: str,
) -> None:
    """Reset stale per-market signal health when the global contract changes.

    Contract metadata is global, so this synchronization must not wait for each
    market's next close-period observer.  It only resets shadow monitoring
    baselines; it never advances sessions or changes model outputs.
    """
    for market in MARKETS:
        *_, contract_version = _signal_totals(performance, market)
        signal = state["signal_health"][market]
        previous_contract = int(signal.get("trade_signal_contract_version") or 1)
        if contract_version == previous_contract:
            continue
        session_date = _market_session(rows, market) or str(
            signal.get("last_session_date") or ""
        )
        _observe_signal_health(
            state, performance, market, session_date, updated_at
        )


def _observe_market(
    state: dict[str, Any],
    validation: dict[str, Any],
    million: dict[str, Any],
    rows: list[dict[str, Any]],
    market: str,
    updated_at: str,
) -> None:
    session_date = _market_session(rows, market)
    completed = _completed_days(validation, million, market)
    market_state = state["markets"][market]
    last_session = str(market_state.get("last_session_date") or "")
    previous = int(market_state.get("last_completed_days") or 0)
    old_status = str(market_state.get("status") or "initializing")

    if not session_date:
        market_state["detail"] = "本次找不到一致的完成交易日；等待下一次固定報告"
        return

    if not last_session:
        market_state.update({
            "status": "ok",
            "last_session_date": session_date,
            "last_completed_days": completed,
            "last_progress_at": updated_at,
            "stalled_sessions": 0,
            "alert_notified": False,
            "detail": f"已建立 {session_date}／{completed} 天監控基準",
        })
        return

    if session_date < last_session or completed < previous:
        market_state.update({
            "status": "critical",
            "last_session_date": max(session_date, last_session),
            "last_completed_days": completed,
            "stalled_sessions": max(2, int(market_state.get("stalled_sessions") or 0)),
            "detail": f"進度倒退：交易日 {last_session}→{session_date}，完成天數 {previous}→{completed}",
        })
        _queue(state, {
            "id": f"regression:{market}:{session_date}:{completed}",
            "type": "validation_regression",
            "market": market,
            "level": "critical",
            "created_at": updated_at,
            "message": (
                f"🔴 60日驗證資料倒退：{MARKET_LABEL[market]}完成天數由 {previous} 變成 "
                f"{completed}。已停止只讀監控判定，請檢查資料；正式模型未變更。"
            ),
        })
        return

    # A capped validation window cannot accumulate another day. Keep
    # regression detection above this guard and signal health independent.
    track = ((validation.get("tracks") or {}).get("million_forward_60d") or {}).get(market) or {}
    target = int(track.get("target_days") or validation.get("target_trading_days") or 60)
    if target > 0 and completed == previous and completed >= target:
        delivered = _resolve_alert(state, market)
        detail = f"{session_date} 已達 {target} 天目標，停止累計停滯次數"
        market_state.update({
            "status": "ok", "last_session_date": session_date,
            "stalled_sessions": 0, "alert_notified": False, "detail": detail,
        })
        if delivered and old_status in {"warning", "critical"}:
            event = _recovery_event(market, session_date, previous, completed, updated_at)
            event["message"] = f"✅ {MARKET_LABEL[market]}驗證已達 {target} 天，解除停滯警示。"
            _queue(state, event)
        return

    if session_date == last_session:
        if completed > previous:
            market_state.update({
                "status": "ok",
                "last_completed_days": completed,
                "last_progress_at": updated_at,
                "stalled_sessions": 0,
                "detail": f"同一交易日補齊資料，進度已到 {completed} 天",
            })
            if old_status in {"warning", "critical"} and _resolve_alert(state, market):
                _queue(state, _recovery_event(market, session_date, previous, completed, updated_at))
            elif old_status in {"warning", "critical"}:
                market_state["alert_notified"] = False
        return

    market_row = ((million.get("markets") or {}).get(market) or {})
    invalid_dates = {
        str(item.get("session_date") or "")
        for item in market_row.get("invalid_days", [])
        if isinstance(item, dict)
    }
    market_state["last_session_date"] = session_date
    if completed > previous:
        market_state.update({
            "status": "ok",
            "last_completed_days": completed,
            "last_progress_at": updated_at,
            "stalled_sessions": 0,
            "detail": f"{session_date} 正常增加至 {completed} 天",
        })
        if old_status in {"warning", "critical"} and _resolve_alert(state, market):
            _queue(state, _recovery_event(market, session_date, previous, completed, updated_at))
        elif old_status in {"warning", "critical"}:
            market_state["alert_notified"] = False
        return

    if last_session in invalid_dates or session_date in invalid_dates:
        resolved_notified_alert = (
            old_status in {"warning", "critical"} and _resolve_alert(state, market)
        )
        market_state.update({
            "status": "ok",
            "last_completed_days": completed,
            "stalled_sessions": 0,
            "detail": f"{last_session} 已明確隔離，不列入停滯次數",
        })
        if resolved_notified_alert:
            _queue(state, _isolated_resolution_event(market, last_session, updated_at))
        elif old_status in {"warning", "critical"}:
            market_state["alert_notified"] = False
        return

    if str(market_row.get("status") or "") == "waiting_data":
        market_state.update({
            "status": old_status if old_status in {"warning", "critical"} else "ok",
            "last_completed_days": completed,
            "stalled_sessions": (
                int(market_state.get("stalled_sessions") or 0)
                if old_status in {"warning", "critical"}
                else 0
            ),
            "detail": (
                f"既有停滯仍待釐清；{session_date} 正等待同日正式價格，暫不新增次數"
                if old_status in {"warning", "critical"}
                else f"{session_date} 正等待同日正式價格，暫不判為停滯"
            ),
        })
        return

    stalled = int(market_state.get("stalled_sessions") or 0) + 1
    level = "critical" if stalled >= 2 else "warning"
    market_state.update({
        "status": level,
        "last_completed_days": completed,
        "stalled_sessions": stalled,
        "detail": f"{session_date} 應增加但仍為 {completed} 天；連續 {stalled} 次",
    })
    if old_status != level:
        _queue(state, _alert_event(market, session_date, level, stalled, completed, updated_at))


def _weekly_summary(state: dict[str, Any], period: str, updated_at: str) -> None:
    try:
        current_date = datetime.fromisoformat(updated_at).date()
    except ValueError:
        return
    if period != "morning" or current_date.weekday() != 5:
        return
    if state.get("last_weekly_summary_date") == current_date.isoformat():
        return
    baseline = state.get("weekly_baseline") if isinstance(state.get("weekly_baseline"), dict) else {}
    if not baseline.get("date"):
        state["weekly_baseline"] = {
            "date": current_date.isoformat(),
            "trading_days_collected": state["current"]["trading_days_collected"],
            "eligible_samples": state["current"]["eligible_samples"],
        }
        return
    if str(baseline.get("date")) == current_date.isoformat():
        return
    days_delta = max(
        0,
        int(state["current"]["trading_days_collected"])
        - int(baseline.get("trading_days_collected") or 0),
    )
    samples_delta = max(
        0,
        int(state["current"]["eligible_samples"])
        - int(baseline.get("eligible_samples") or 0),
    )
    current_days = int(state["current"]["trading_days_collected"])
    target = int(state["current"]["target_trading_days"])
    _queue(state, {
        "id": f"weekly:{current_date.isoformat()}",
        "type": "validation_weekly_summary",
        "level": "info",
        "created_at": updated_at,
        "message": (
            f"📅 60日驗證週報：本週增加 {days_delta} 個真實交易日、"
            f"{samples_delta} 筆共識樣本；目前 {current_days}/{target}，"
            f"還差 {max(target - current_days, 0)} 個交易日。"
        ),
    })
    state["last_weekly_summary_date"] = current_date.isoformat()
    state["weekly_baseline"] = {
        "date": current_date.isoformat(),
        "trading_days_collected": current_days,
        "eligible_samples": int(state["current"]["eligible_samples"]),
    }


def update_validation_progress_monitor(
    reports_dir: Path,
    rows: list[dict[str, Any]],
    *,
    period: str,
    updated_at: str,
    intraday: bool = False,
) -> dict[str, Any]:
    reports_dir = Path(reports_dir)
    path = reports_dir / "validation_progress_monitor.json"
    validation = _read(reports_dir / "validation_60d.json")
    million = _read(reports_dir / "million_simulation.json")
    performance = _read(reports_dir / "performance.json")
    state = _load_state(path, updated_at, validation)
    state["updated_at"] = updated_at
    days = int(validation.get("trading_days_collected") or 0)
    state["current"] = {
        "trading_days_collected": days,
        "target_trading_days": int(validation.get("target_trading_days") or 60),
        "remaining_trading_days": int(validation.get("remaining_trading_days") or max(60 - days, 0)),
        "eligible_samples": int(validation.get("eligible_samples") or 0),
    }
    if not intraday:
        _sync_signal_contract_versions(state, performance, rows, updated_at)
        for market in MARKETS:
            if (
                completed_us_session(rows, updated_at) if market == "US"
                else period == CLOSED_PERIOD[market]
            ):
                _observe_market(state, validation, million, rows, market, updated_at)
                _observe_signal_health(
                    state,
                    performance,
                    market,
                    _market_session(rows, market),
                    updated_at,
                )
        _weekly_summary(state, period, updated_at)
    levels = [
        str(state["markets"][market].get("status") or "ok")
        for market in MARKETS
    ] + [
        str(state["signal_health"][market].get("status") or "ok")
        for market in MARKETS
    ]
    highest = max(levels, key=lambda value: LEVEL_ORDER.get(value, 0), default="ok")
    state["status"] = highest if highest in LEVEL_ORDER else "ok"
    _write(path, state)
    return state


def pending_notification_messages(state: dict[str, Any]) -> list[str]:
    return [
        str(item.get("message") or "")
        for item in state.get("pending_notifications", [])
        if isinstance(item, dict) and item.get("message")
    ]


def acknowledge_notifications(
    reports_dir: Path,
    event_ids: Iterable[str],
    *,
    delivered_at: str,
) -> dict[str, Any]:
    path = Path(reports_dir) / "validation_progress_monitor.json"
    state = _read(path)
    acknowledged = {str(value) for value in event_ids}
    acknowledged_events = [
        item
        for item in state.get("pending_notifications", [])
        if isinstance(item, dict) and str(item.get("id") or "") in acknowledged
    ]
    for event in acknowledged_events:
        market = str(event.get("market") or "")
        market_state = (state.get("markets") or {}).get(market)
        if not isinstance(market_state, dict):
            continue
        if event.get("type") in {"validation_stall", "validation_regression"}:
            market_state["alert_notified"] = True
        elif event.get("type") == "validation_recovery":
            market_state["alert_notified"] = False
        signal_state = (state.get("signal_health") or {}).get(market)
        if isinstance(signal_state, dict):
            if event.get("type") == "trade_signal_stagnation":
                signal_state["alert_notified"] = True
            elif event.get("type") == "trade_signal_recovery":
                signal_state["alert_notified"] = False
    state["pending_notifications"] = [
        item
        for item in state.get("pending_notifications", [])
        if not isinstance(item, dict) or str(item.get("id") or "") not in acknowledged
    ]
    if acknowledged:
        state["last_notification_delivered_at"] = delivered_at
        state["last_notification_ids"] = sorted(acknowledged)
    _write(path, state)
    return state
