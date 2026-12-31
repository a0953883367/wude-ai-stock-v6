"""Official Taiwan-market data adapters.

The module deliberately keeps Taiwan exchange data separate from US feeds.
TWSE/TPEx are the primary completed-session sources; FinMind and Yahoo remain
fallbacks in ``briefing.py``.  Every value carries a date and unit so stale or
mis-scaled data cannot silently enter the Taiwan ranking model.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import pandas as pd
import requests

from config import SETTINGS, TAIPEI
from tw_report_only_quotes import ReportOnlyQuoteCollector


LOG = logging.getLogger(__name__)
TWSE_BASE = "https://openapi.twse.com.tw/v1"
TWSE_MARGIN = "https://www.twse.com.tw/exchangeReport/MI_MARGN"
TWSE_T86 = "https://www.twse.com.tw/rwd/zh/fund/T86"
TPEX_BASE = "https://www.tpex.org.tw/openapi/v1"
TWSE_T86_SELECT_TYPE = "ALLBUT0999"
OFFICIAL_REQUEST_RETRY_DELAYS = (0.0, 1.0, 3.0)
MIN_INSTITUTION_COVERAGE_PCT = 95.0


def _number(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace(",", "").replace("+", "")
    if text in {"", "--", "---", "N/A", "nan", "除權", "除息"}:
        return None
    try:
        result = float(text)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _iso_date(value: Any) -> str | None:
    """Normalize YYYYMMDD, ROC YYYMMDD, or ISO dates."""
    text = str(value or "").strip().replace("-", "").replace("/", "")
    if len(text) == 7 and text.isdigit():
        return f"{int(text[:3]) + 1911:04d}-{text[3:5]}-{text[5:7]}"
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return None


def _get_json(url: str, *, params: dict[str, str] | None = None) -> Any:
    last_error: Exception | None = None
    for attempt, delay in enumerate(OFFICIAL_REQUEST_RETRY_DELAYS, 1):
        if delay:
            time.sleep(delay)
        try:
            response = requests.get(
                url,
                params=params,
                headers={"User-Agent": "WudeAIStock/1.0 official-market-data"},
                timeout=min(15, SETTINGS.request_timeout),
            )
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < len(OFFICIAL_REQUEST_RETRY_DELAYS):
                LOG.warning(
                    "Official Taiwan request attempt %s/%s failed (%s): %s",
                    attempt,
                    len(OFFICIAL_REQUEST_RETRY_DELAYS),
                    url,
                    exc,
                )
    raise RuntimeError(f"official Taiwan request failed after retries: {url}") from last_error


def _twse_t86_rows() -> list[dict[str, Any]]:
    # ALLBUT0999 is the full listed-security view used by TWSE's own T86 page.
    # The older ALL selector can return a partial/category-dependent response.
    payload = _get_json(
        TWSE_T86,
        params={"selectType": TWSE_T86_SELECT_TYPE, "response": "json"},
    )
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return []
    fields = payload.get("fields") or []
    trade_date = _iso_date(payload.get("date"))
    rows = []
    for values in payload.get("data") or []:
        row = dict(zip(fields, values))
        row["_date"] = trade_date
        rows.append(row)
    return rows


def _credit_report_date(value: Any) -> str | None:
    normalized = _iso_date(value)
    try:
        return datetime.fromisoformat(normalized).date().isoformat() if normalized else None
    except ValueError:
        return None


def _dated_twse_margin_rows(payload: Any) -> list[dict[str, Any]]:
    """Require the response's own date and the unambiguous detailed table."""
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return []
    report_date = _credit_report_date(payload.get("date"))
    if not report_date:
        return []
    expected = [
        "代號", "名稱", "買進", "賣出", "現金償還", "前日餘額", "今日餘額",
        "次一營業日限額", "買進", "賣出", "現券償還", "前日餘額", "今日餘額",
        "次一營業日限額", "資券互抵", "註記",
    ]
    tables = payload.get("tables") or []
    output = {}
    for table in tables:
        if not isinstance(table, dict) or table.get("fields") != expected:
            continue
        title_date = re.search(r"(\d{3,4})年(\d{1,2})月(\d{1,2})日", str(table.get("title", "")))
        if not title_date:
            continue
        y, m, d = map(int, title_date.groups())
        if y < 1911:
            y += 1911
        if _credit_report_date(f"{y:04d}{m:02d}{d:02d}") != report_date:
            continue
        for row in table.get("data") or []:
            if not isinstance(row, list) or len(row) != len(expected):
                continue
            sid = str(row[0]).strip()
            if not re.fullmatch(r"[0-9A-Z]{4,8}", sid):
                continue
            if sid in output:
                return []  # ambiguous duplicate even if values appear equal
            output[sid] = {
                "股票代號": sid, "融資前日餘額": row[5], "融資今日餘額": row[6],
                "融券前日餘額": row[11], "融券今日餘額": row[12],
                "_date": report_date, "_source": "TWSE dated MI_MARGN",
            }
    return list(output.values())


def _twse_credit_query_dates(now: datetime | None = None) -> list[str]:
    """Use only completed sessions from the existing verified local calendar."""
    from market_calendar import OfficialMarketCalendar

    now = now or datetime.now(TAIPEI)
    today = now.astimezone(TAIPEI).date()
    calendar = OfficialMarketCalendar(SETTINGS.reports_dir / "official_market_calendar.json",
                                      auto_refresh=False, allow_network=False)
    result = calendar.lookup("TW", (today - timedelta(days=14)).isoformat(), today.isoformat())
    if result.get("status") != "verified":
        return []
    dates = [day for day in result.get("sessions", [])
             if calendar.session_complete("TW", day, at_epoch=now.timestamp())]
    return sorted(set(dates), reverse=True)[:2]


def _safe_twse_credit_rows() -> list[dict[str, Any]]:
    try:
        dates = _twse_credit_query_dates()
        # A same-day report may not be ready by the evening briefing. Try the
        # previous verified session at most once; freshness gates still apply.
        for day in dates or [None]:
            params = {"selectType": "ALL", "response": "json"}
            if day:
                params["date"] = day.replace("-", "")
            rows = _dated_twse_margin_rows(_get_json(TWSE_MARGIN, params=params))
            if rows and (day is None or all(row["_date"] == day for row in rows)):
                return rows
    except Exception as exc:
        LOG.warning("TWSE dated margin unavailable: %s", exc)
    # Date-less OpenAPI is diagnostic only; never infer a date from stock quotes.
    return _safe_rows(f"{TWSE_BASE}/exchangeReport/MI_MARGN")


def _safe_rows(url: str) -> list[dict[str, Any]]:
    """Keep one unavailable official dataset from discarding every other one."""
    try:
        payload = _get_json(url)
        return payload if isinstance(payload, list) else []
    except Exception as exc:
        LOG.warning("Official Taiwan dataset unavailable (%s): %s", url, exc)
        return []


def _safe_twse_t86_rows() -> list[dict[str, Any]]:
    try:
        return _twse_t86_rows()
    except Exception as exc:
        LOG.warning("TWSE T86 unavailable: %s", exc)
        return []


def _institution_source_status(
    twse_ids: set[str],
    tpex_ids: set[str],
    twse_rows: dict[str, dict[str, Any]],
    tpex_rows: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Describe official full-market coverage without turning absence into zero."""
    expected = len(twse_ids) + len(tpex_ids)
    returned = len(twse_rows) + len(tpex_rows)
    dates = sorted({
        str(item.get("institution_date"))
        for item in (*twse_rows.values(), *tpex_rows.values())
        if item.get("institution_date")
    })
    coverage = returned / expected * 100 if expected else 100.0
    twse_ready = not twse_ids or bool(twse_rows)
    tpex_ready = not tpex_ids or bool(tpex_rows)
    same_session = len(dates) <= 1
    ready = bool(
        expected
        and twse_ready
        and tpex_ready
        and same_session
        and coverage >= MIN_INSTITUTION_COVERAGE_PCT
    )
    if ready:
        reason = "official_full_market_ready"
    elif not twse_ready or not tpex_ready:
        reason = "official_source_unavailable"
    elif not same_session:
        reason = "official_session_mismatch"
    else:
        reason = "official_coverage_insufficient"
    return {
        "available": ready,
        "ranking_eligible": ready,
        "reason": reason,
        "session_date": dates[-1] if dates else None,
        "expected_count": expected,
        "returned_count": returned,
        "coverage_pct": round(coverage, 1),
        "minimum_coverage_pct": MIN_INSTITUTION_COVERAGE_PCT,
        "twse": {
            "available": twse_ready,
            "expected_count": len(twse_ids),
            "returned_count": len(twse_rows),
        },
        "tpex": {
            "available": tpex_ready,
            "expected_count": len(tpex_ids),
            "returned_count": len(tpex_rows),
        },
    }


def _field(row: dict[str, Any], *candidates: str) -> Any:
    for key in candidates:
        if key in row:
            return row.get(key)
    return None


def _parse_twse(
    stock_ids: set[str],
    *, report_only: ReportOnlyQuoteCollector | None = None,
) -> tuple[dict[str, dict[str, Any]], ...]:
    prices: dict[str, dict[str, Any]] = {}
    institutions: dict[str, dict[str, Any]] = {}
    credit: dict[str, dict[str, Any]] = {}
    fundamentals: dict[str, dict[str, Any]] = {}
    announcements: dict[str, list[dict[str, Any]]] = {}

    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {
            "price": pool.submit(_safe_rows, f"{TWSE_BASE}/exchangeReport/STOCK_DAY_ALL"),
            "institution": pool.submit(_safe_twse_t86_rows),
            "credit": pool.submit(_safe_twse_credit_rows),
            "valuation": pool.submit(_safe_rows, f"{TWSE_BASE}/exchangeReport/BWIBBU_ALL"),
            "revenue": pool.submit(_safe_rows, f"{TWSE_BASE}/opendata/t187ap05_L"),
            "announcement": pool.submit(_safe_rows, f"{TWSE_BASE}/opendata/t187ap04_L"),
        }
        datasets = {name: job.result() for name, job in jobs.items()}

    if report_only is not None:
        report_only.observe("TWSE", datasets["price"])

    for row in datasets["price"]:
        sid = str(row.get("Code") or "").strip()
        if sid not in stock_ids:
            continue
        values = {
            "open": _number(row.get("OpeningPrice")),
            "high": _number(row.get("HighestPrice")),
            "low": _number(row.get("LowestPrice")),
            "close": _number(row.get("ClosingPrice")),
            "volume": _number(row.get("TradeVolume")),
        }
        if values["close"] is not None:
            prices[sid] = {
                **values,
                "date": _iso_date(row.get("Date")),
                "tw_official_price_available": True,
                "tw_price_source": "TWSE OpenAPI",
                "tw_price_unit": "TWD/shares",
            }

    for row in datasets["institution"]:
        sid = str(row.get("證券代號") or "").strip()
        if sid not in stock_ids:
            continue
        foreign = _number(_field(
            row,
            "外陸資買賣超股數(不含外資自營商)",
            "外陸資買賣超股數(不含外資自營商) ",
        )) or 0.0
        trust = _number(row.get("投信買賣超股數")) or 0.0
        dealer = _number(row.get("自營商買賣超股數")) or 0.0
        total = _number(row.get("三大法人買賣超股數"))
        total = foreign + trust + dealer if total is None else total
        institutions[sid] = {
            "foreign": foreign,
            "trust": trust,
            "dealer": dealer,
            "available": 1.0,
            "institution_1d": total,
            "institution_date": row.get("_date"),
            "institution_source": "TWSE T86",
            "institution_unit": "shares",
            "institution_official": True,
        }

    for row in datasets["credit"]:
        sid = str(row.get("股票代號") or "").strip()
        if sid not in stock_ids:
            continue
        margin_balance = _number(row.get("融資今日餘額"))
        margin_previous = _number(row.get("融資前日餘額"))
        short_balance = _number(row.get("融券今日餘額"))
        short_previous = _number(row.get("融券前日餘額"))
        if margin_balance is None and short_balance is None:
            continue
        credit[sid] = {
            "credit_available": 1.0,
            "margin_balance": margin_balance,
            "margin_1d_change": (
                margin_balance - margin_previous
                if margin_balance is not None and margin_previous is not None else None
            ),
            "short_balance": short_balance,
            "short_1d_change": (
                short_balance - short_previous
                if short_balance is not None and short_previous is not None else None
            ),
            "credit_date": _credit_report_date(row.get("_date") or row.get("Date")),
            "credit_source": row.get("_source") or "TWSE OpenAPI MI_MARGN",
            "credit_unit": "lots",
            "credit_official": True,
        }

    for row in datasets["valuation"]:
        sid = str(row.get("Code") or "").strip()
        if sid not in stock_ids:
            continue
        per = _number(row.get("PEratio"))
        pbr = _number(row.get("PBratio"))
        dividend = _number(row.get("DividendYield"))
        if all(value is None for value in (per, pbr, dividend)):
            continue
        fundamentals[sid] = {
            "fundamental_available": 1.0,
            "per": per,
            "pbr": pbr,
            "dividend_yield": dividend,
            "valuation_date": _iso_date(row.get("Date")),
            "valuation_source": "TWSE OpenAPI BWIBBU_ALL",
            "valuation_official": True,
        }
    for row in datasets["revenue"]:
        sid = str(row.get("公司代號") or "").strip()
        if sid not in stock_ids:
            continue
        period = str(row.get("資料年月") or "").strip()
        year = int(period[:3]) + 1911 if len(period) == 5 and period.isdigit() else None
        month = int(period[3:]) if year else None
        item = fundamentals.setdefault(sid, {})
        item.update({
            "fundamental_available": 1.0,
            "revenue_year": year,
            "revenue_month": month,
            "monthly_revenue": _number(row.get("營業收入-當月營收")),
            "revenue_mom_pct": _number(row.get("營業收入-上月比較增減(%)")),
            "revenue_yoy_pct": _number(row.get("營業收入-去年同月增減(%)")),
            "revenue_date": _iso_date(row.get("出表日期")),
            "revenue_source": "MOPS via TWSE OpenAPI",
            "revenue_unit": "TWD thousands",
            "revenue_official": True,
        })
    for row in datasets["announcement"]:
        sid = str(row.get("公司代號") or "").strip()
        if sid not in stock_ids:
            continue
        title = str(_field(row, "主旨 ", "主旨") or "").strip()
        if title:
            announcements.setdefault(sid, []).append({
                "date": _iso_date(row.get("發言日期")),
                "title": title,
                "source": "MOPS via TWSE OpenAPI",
                "official": True,
            })
    return prices, institutions, credit, fundamentals, announcements


def _parse_tpex(
    stock_ids: set[str],
    *, report_only: ReportOnlyQuoteCollector | None = None,
) -> tuple[dict[str, dict[str, Any]], ...]:
    prices: dict[str, dict[str, Any]] = {}
    institutions: dict[str, dict[str, Any]] = {}
    credit: dict[str, dict[str, Any]] = {}
    fundamentals: dict[str, dict[str, Any]] = {}
    announcements: dict[str, list[dict[str, Any]]] = {}

    with ThreadPoolExecutor(max_workers=7) as pool:
        jobs = {
            "price": pool.submit(_safe_rows, f"{TPEX_BASE}/tpex_mainboard_daily_close_quotes"),
            "institution": pool.submit(_safe_rows, f"{TPEX_BASE}/tpex_3insti_daily_trading"),
            "credit": pool.submit(_safe_rows, f"{TPEX_BASE}/tpex_mainboard_margin_balance"),
            "sbl": pool.submit(_safe_rows, f"{TPEX_BASE}/tpex_margin_sbl"),
            "valuation": pool.submit(_safe_rows, f"{TPEX_BASE}/tpex_mainboard_peratio_analysis"),
            "revenue": pool.submit(_safe_rows, f"{TPEX_BASE}/mopsfin_t187ap05_O"),
            "announcement": pool.submit(_safe_rows, f"{TPEX_BASE}/mopsfin_t187ap04_O"),
        }
        datasets = {name: job.result() for name, job in jobs.items()}

    if report_only is not None:
        report_only.observe("TPEx", datasets["price"])

    for row in datasets["price"]:
        sid = str(row.get("SecuritiesCompanyCode") or "").strip()
        if sid not in stock_ids:
            continue
        close = _number(row.get("Close"))
        if close is None:
            continue
        prices[sid] = {
            "open": _number(row.get("Open")),
            "high": _number(row.get("High")),
            "low": _number(row.get("Low")),
            "close": close,
            "volume": _number(row.get("TradingShares")),
            "date": _iso_date(row.get("Date")),
            "tw_official_price_available": True,
            "tw_price_source": "TPEx OpenAPI",
            "tw_price_unit": "TWD/shares",
        }

    for row in datasets["institution"]:
        sid = str(row.get("SecuritiesCompanyCode") or "").strip()
        if sid not in stock_ids:
            continue
        foreign = _number(_field(
            row,
            "ForeignInvestorsInclude MainlandAreaInvestors-Difference",
            "Foreign Investors include Mainland Area Investors (Foreign Dealers excluded)-Difference",
        )) or 0.0
        trust = _number(row.get("SecuritiesInvestmentTrustCompanies-Difference")) or 0.0
        dealer = _number(row.get("Dealers-Difference")) or 0.0
        total = _number(row.get("TotalDifference"))
        total = foreign + trust + dealer if total is None else total
        institutions[sid] = {
            "foreign": foreign,
            "trust": trust,
            "dealer": dealer,
            "available": 1.0,
            "institution_1d": total,
            "institution_date": _iso_date(row.get("Date")),
            "institution_source": "TPEx OpenAPI",
            "institution_unit": "shares",
            "institution_official": True,
        }

    for row in datasets["credit"]:
        sid = str(row.get("SecuritiesCompanyCode") or "").strip()
        if sid not in stock_ids:
            continue
        margin_balance = _number(row.get("MarginPurchaseBalance"))
        margin_previous = _number(row.get("MarginPurchaseBalancePreviousDay"))
        short_balance = _number(row.get("ShortSaleBalance"))
        short_previous = _number(row.get("ShortSaleBalancePreviousDay"))
        credit[sid] = {
            "credit_available": 1.0,
            "margin_balance": margin_balance,
            "margin_1d_change": (
                margin_balance - margin_previous
                if margin_balance is not None and margin_previous is not None else None
            ),
            "short_balance": short_balance,
            "short_1d_change": (
                short_balance - short_previous
                if short_balance is not None and short_previous is not None else None
            ),
            "credit_date": _credit_report_date(row.get("Date")),
            "credit_source": "TPEx OpenAPI",
            "credit_unit": "lots",
            "credit_official": True,
        }

    for row in datasets["sbl"]:
        sid = str(row.get("SecuritiesCompanyCode") or "").strip()
        if sid not in stock_ids:
            continue
        current = _number(row.get("SecuritiesBorrowingBalanceOfTheMarketDay"))
        previous = _number(row.get("SecuritiesBorrowingBalancePreviousDay"))
        item = credit.get(sid)
        sbl_date = _credit_report_date(row.get("Date"))
        if not item or not sbl_date or sbl_date != item.get("credit_date"):
            continue  # cannot attach SBL to another session or undated margin
        item.update({
            "sbl_balance": current,
            "sbl_1d_change": (
                current - previous
                if current is not None and previous is not None else None
            ),
            "sbl_date": sbl_date,
            "sbl_unit": "shares",
        })

    for row in datasets["valuation"]:
        sid = str(row.get("SecuritiesCompanyCode") or "").strip()
        if sid not in stock_ids:
            continue
        per = _number(row.get("PriceEarningRatio"))
        pbr = _number(row.get("PriceBookRatio"))
        dividend = _number(row.get("YieldRatio"))
        if all(value is None for value in (per, pbr, dividend)):
            continue
        fundamentals[sid] = {
            "fundamental_available": 1.0,
            "per": per,
            "pbr": pbr,
            "dividend_yield": dividend,
            "valuation_date": _iso_date(row.get("Date")),
            "valuation_source": "TPEx OpenAPI",
            "valuation_official": True,
        }
    for row in datasets["revenue"]:
        sid = str(row.get("公司代號") or "").strip()
        if sid not in stock_ids:
            continue
        period = str(row.get("資料年月") or "").strip()
        year = int(period[:3]) + 1911 if len(period) == 5 and period.isdigit() else None
        month = int(period[3:]) if year else None
        item = fundamentals.setdefault(sid, {})
        item.update({
            "fundamental_available": 1.0,
            "revenue_year": year,
            "revenue_month": month,
            "monthly_revenue": _number(row.get("營業收入-當月營收")),
            "revenue_mom_pct": _number(row.get("營業收入-上月比較增減(%)")),
            "revenue_yoy_pct": _number(row.get("營業收入-去年同月增減(%)")),
            "revenue_date": _iso_date(row.get("出表日期")),
            "revenue_source": "MOPS via TPEx OpenAPI",
            "revenue_unit": "TWD thousands",
            "revenue_official": True,
        })
    for row in datasets["announcement"]:
        sid = str(row.get("SecuritiesCompanyCode") or "").strip()
        if sid not in stock_ids:
            continue
        title = str(row.get("主旨") or "").strip()
        if title:
            announcements.setdefault(sid, []).append({
                "date": _iso_date(row.get("發言日期")),
                "title": title,
                "source": "MOPS via TPEx OpenAPI",
                "official": True,
            })
    return prices, institutions, credit, fundamentals, announcements


def _merge_latest_institution(
    fallback: dict[str, Any], official: dict[str, Any]
) -> dict[str, Any]:
    """Replace the latest session while preserving verified same-date windows."""
    merged = dict(fallback)
    fallback_date = str(fallback.get("institution_date") or "")
    official_date = str(official.get("institution_date") or "")
    old_one = _number(fallback.get("institution_1d"))
    new_one = _number(official.get("institution_1d"))
    history_ready = bool(fallback.get(
        "institution_multiday_available",
        fallback.get("institution_5d") is not None,
    ))
    if (
        fallback_date and fallback_date == official_date and history_ready
        and old_one is not None and new_one is not None
    ):
        delta = new_one - old_one
        for window in (3, 5, 10):
            key = f"institution_{window}d"
            previous = _number(fallback.get(key))
            if previous is not None:
                merged[key] = previous + delta
        for group in ("foreign", "trust", "dealer"):
            old_group = _number(fallback.get(group))
            new_group = _number(official.get(group))
            if old_group is None or new_group is None:
                continue
            group_delta = new_group - old_group
            for window in (1, 3, 5, 10):
                key = f"{group}_{window}d"
                previous = _number(fallback.get(key))
                if previous is not None:
                    merged[key] = previous + group_delta
        for group in ("foreign", "trust"):
            key = f"{group}_buy_days_5"
            previous = _number(fallback.get(key))
            old_group = _number(fallback.get(group))
            new_group = _number(official.get(group))
            if previous is not None and old_group is not None and new_group is not None:
                merged[key] = max(0, min(5, previous - int(old_group > 0) + int(new_group > 0)))
        prior_days = _number(fallback.get("institution_buy_days_5"))
        if prior_days is not None:
            merged["institution_buy_days_5"] = max(
                0,
                min(5, prior_days - int(old_one > 0) + int(new_one > 0)),
            )
        merged["institution_multiday_available"] = True
    else:
        # Never label a stale FinMind window as current official history.
        for window in (3, 5, 10):
            merged[f"institution_{window}d"] = None
        for group in ("foreign", "trust", "dealer"):
            for window in (3, 5, 10):
                merged[f"{group}_{window}d"] = None
        for key in ("foreign_buy_days_5", "trust_buy_days_5", "institution_buy_days_5"):
            merged[key] = None
        merged["institution_multiday_available"] = False
    merged.update(official)
    return merged


def _merge_latest_credit(
    fallback: dict[str, Any], official: dict[str, Any]
) -> dict[str, Any]:
    """Merge current official balances without presenting stale 5-day deltas."""
    old_date = _credit_report_date(fallback.get("credit_date"))
    new_date = _credit_report_date(official.get("credit_date"))
    # Prefer proven newer fallback rather than undated/older official balances.
    if old_date and (not new_date or old_date > new_date):
        return dict(fallback)
    same_date = bool(old_date and old_date == new_date)
    # Never splice older or undated balance fields into a newer record.
    if not same_date:
        merged = dict(official)
        for prefix in ("margin", "short", "sbl"):
            merged[f"{prefix}_5d_change"] = None
        merged["credit_multiday_available"] = False
        return merged
    # Only merge like-unit, same-day data. Keep SBL only if its own date is proven.
    merged = dict(fallback) if fallback.get("credit_unit") == official.get("credit_unit") == "lots" else {}
    history_ready = bool(merged.get("credit_multiday_available"))
    for prefix in ("margin", "short", "sbl"):
        if prefix == "sbl" and (
            merged.get("sbl_date") != old_date or merged.get("sbl_unit") != "shares"
        ):
            for suffix in ("balance", "1d_change", "5d_change", "date", "unit"):
                merged.pop(f"sbl_{suffix}", None)
        old_latest = _number(merged.get(f"{prefix}_1d_change"))
        new_latest = _number(official.get(f"{prefix}_1d_change"))
        old_window = _number(merged.get(f"{prefix}_5d_change"))
        if history_ready and old_window is not None and old_latest is not None and new_latest is not None:
            merged[f"{prefix}_5d_change"] = old_window + new_latest - old_latest
        elif new_latest is not None or not history_ready:
            merged[f"{prefix}_5d_change"] = None
    merged.update({k: v for k,v in official.items() if v is not None})
    merged["credit_multiday_available"] = bool(history_ready and any(
        merged.get(f"{prefix}_5d_change") is not None for prefix in ("margin", "short", "sbl")
    ))
    return merged


def merge_official_with_fallback(
    fallback: dict[str, dict[str, Any]],
    official: dict[str, dict[str, Any]],
    *,
    kind: str,
) -> dict[str, dict[str, Any]]:
    output = {sid: dict(values) for sid, values in fallback.items()}
    for sid, values in official.items():
        base = output.get(sid, {})
        if kind == "institution":
            output[sid] = _merge_latest_institution(base, values)
        elif kind == "credit":
            output[sid] = _merge_latest_credit(base, values)
        else:
            # An official endpoint can legitimately omit a field (for example
            # PE for a loss-making company). Do not erase a valid fallback
            # field with ``None``; provenance flags and dates still update.
            usable = {key: value for key, value in values.items() if value is not None}
            output[sid] = {**base, **usable}
    return output


def overlay_official_daily(
    frame: pd.DataFrame | None, snapshot: dict[str, Any] | None
) -> pd.DataFrame | None:
    """Overlay or append the exchange-completed daily bar to Yahoo history."""
    if frame is None or frame.empty or not snapshot or not snapshot.get("date"):
        return frame
    trade_date = pd.Timestamp(str(snapshot["date"]))
    output = frame.copy()
    output.columns = [str(column).lower() for column in output.columns]
    if isinstance(output.index, pd.DatetimeIndex) and output.index.tz is not None:
        trade_date = trade_date.tz_localize(output.index.tz)
    # Yahoo batch alignment can leave later rows with no close but zero-valued
    # corporate-action columns. They survive dropna(how="all") and are not
    # daily price bars. Match build_features' non-null-close session basis;
    # an empty tail must not veto a newer, actually observed official candle.
    if "close" not in output:
        return output
    priced_positions = output["close"].notna().to_numpy().nonzero()[0]
    if not len(priced_positions):
        # One exchange snapshot cannot manufacture a historical price series.
        return output
    last_priced_position = int(priced_positions[-1])
    latest_date = pd.Timestamp(output.index[last_priced_position]).date()
    if trade_date.date() < latest_date:
        return output
    # Only discard the non-price tail of this local copy after the snapshot
    # passes the non-regression comparison. Never alter the downloaded input.
    output = output.iloc[:last_priced_position + 1].copy()
    target = output.index[-1] if trade_date.date() == latest_date else trade_date
    if target not in output.index:
        output.loc[target] = {column: float("nan") for column in output.columns}
    for column in ("open", "high", "low", "close", "volume"):
        value = _number(snapshot.get(column))
        if value is not None:
            output.loc[target, column] = value
    if "adj close" in output.columns and pd.isna(output.loc[target, "adj close"]):
        output.loc[target, "adj close"] = output.loc[target, "close"]
    return output.sort_index()


def _invalidate_report_only_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    """Atomically replace only the auxiliary snapshot in an existing cache.

    A failed auxiliary write must never truncate the formal cached data.
    """
    temporary_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=cache_path.parent,
            prefix=f".{cache_path.name}.report-only-", suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(payload, temporary, ensure_ascii=False, indent=2)
        temporary_path.replace(cache_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def fetch_taiwan_official_data(
    universe: list[dict[str, Any]],
    cache_path: Path | None = None,
    *, use_open_data_fallback: bool = False,
) -> dict[str, Any]:
    """Fetch official completed-session data for all maintained Taiwan symbols."""
    cache_path = cache_path or (SETTINGS.reports_dir / "tw_official_cache.json")
    twse_ids = {
        str(item.get("symbol") or "").split(".")[0]
        for item in universe
        if item.get("market") == "TW" and str(item.get("symbol") or "").endswith(".TW")
    }
    tpex_ids = {
        str(item.get("symbol") or "").split(".")[0]
        for item in universe
        if item.get("market") == "TW" and str(item.get("symbol") or "").endswith(".TWO")
    }
    empty = {
        "prices": {}, "institutions": {}, "credit": {},
        "fundamentals": {}, "announcements": {},
        "institution_status": {
            "available": False,
            "ranking_eligible": False,
            "reason": "official_source_unavailable",
            "session_date": None,
            "expected_count": len(twse_ids) + len(tpex_ids),
            "returned_count": 0,
            "coverage_pct": 0.0,
            "minimum_coverage_pct": MIN_INSTITUTION_COVERAGE_PCT,
        },
    }
    report_only = ReportOnlyQuoteCollector()
    cached_payload = None
    try:
        cached_payload = json.loads(cache_path.read_text(encoding="utf-8"))
        cached_data = cached_payload.get("data") or {}
    except (OSError, ValueError, TypeError):
        cached_data = {}
    try:
        twse = _parse_twse(twse_ids, report_only=report_only) if twse_ids else ({}, {}, {}, {}, {})
        tpex = _parse_tpex(tpex_ids, report_only=report_only) if tpex_ids else ({}, {}, {}, {}, {})
        result = {
            name: {**twse[index], **tpex[index]}
            for index, name in enumerate(
                ("prices", "institutions", "credit", "fundamentals", "announcements")
            )
        }
        if use_open_data_fallback and twse_ids:
            from tw_open_data_fallback import supplement_twse_prices
            result["prices"], result["price_fallback_status"] = supplement_twse_prices(
                result["prices"], twse_ids, SETTINGS.reports_dir / "official_market_calendar.json"
            )
        result["institution_status"] = _institution_source_status(
            twse_ids, tpex_ids, twse[1], tpex[1]
        )
        # Individual OpenAPI datasets can fail independently.  Preserve only
        # slowly changing, date-labelled fundamentals from the last successful
        # response; never carry daily price, flow or announcements forward.
        cached_fundamentals = cached_data.get("fundamentals") or {}
        for sid, old_item in cached_fundamentals.items():
            if not isinstance(old_item, dict):
                continue
            result["fundamentals"][sid] = {
                **old_item,
                **result["fundamentals"].get(sid, {}),
            }
        if not any(result[name] for name in (
            "prices", "institutions", "credit", "fundamentals", "announcements"
        )):
            raise RuntimeError("official Taiwan endpoints returned no maintained symbols")
        payload = {
            "updated_at": datetime.now(TAIPEI).isoformat(timespec="seconds"),
            "data": result,
            "report_only_quotes": report_only.snapshot(
                datetime.now(TAIPEI).isoformat(timespec="seconds")
            ),
        }
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return result
    except Exception as exc:
        LOG.warning("Taiwan official data unavailable; using last cache: %s", exc)
        # Preserve the formal cache and its original updated_at on failure, but
        # invalidate any previous report-only snapshot. It is never a fallback.
        if isinstance(cached_payload, dict) and "report_only_quotes" in cached_payload:
            cached_payload["report_only_quotes"] = report_only.snapshot(
                datetime.now(TAIPEI).isoformat(timespec="seconds"), refresh_failed=True
            )
            try:
                _invalidate_report_only_cache(cache_path, cached_payload)
            except OSError as cache_exc:
                LOG.warning("Cannot invalidate report-only quotes; cache remains dated: %s", cache_exc)
        try:
            cached = cached_data
            # A cache is useful for slowly changing valuation/revenue context,
            # but cached daily price/flow must never masquerade as current.
            return {
                "prices": {},
                "institutions": {},
                "credit": {},
                "fundamentals": dict(cached.get("fundamentals") or {}),
                "announcements": {},
                "institution_status": dict(empty["institution_status"]),
            }
        except (OSError, ValueError, TypeError):
            return empty
