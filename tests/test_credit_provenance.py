from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import market_calendar
import tw_official_data as official
from data_fetcher import _aggregate_credit_rows

FIELDS = "代號 名稱 買進 賣出 現金償還 前日餘額 今日餘額 次一營業日限額 買進 賣出 現券償還 前日餘額 今日餘額 次一營業日限額 資券互抵 註記".split()


def dated_payload(day="20261230", title="115年12月30日"):
    return {"stat": "OK", "date": day, "tables": [
        {"title": title + " 融資融券彙總", "fields": FIELDS,
         "data": [["2330", "test", 0, 0, 0, "10", "0", 0, 0, 0, 0, "2", "3", 0, 0, ""]]},
    ]}


def test_exchange_date_and_zero():
    rows = official._dated_twse_margin_rows(dated_payload())
    assert rows[0]["_date"] == "2026-12-30"
    assert official._number(rows[0]["融資今日餘額"]) == 0
    assert official._dated_twse_margin_rows(dated_payload(title="115年12月29日")) == []


def test_calendar_lookup_is_offline_and_completed(monkeypatch):
    class Calendar:
        def __init__(self, path, *, auto_refresh, allow_network):
            assert not auto_refresh and not allow_network

        def lookup(self, market, start, end):
            assert market == "TW" and end == "2026-12-31"
            return {"status": "verified", "sessions": ["2026-12-29", "2026-12-30", "2026-12-31"]}

        def session_complete(self, market, day, *, at_epoch):
            return day != "2026-12-31"

    monkeypatch.setattr(market_calendar, "OfficialMarketCalendar", Calendar)
    assert official._twse_credit_query_dates(datetime(2026, 12, 31, 10, tzinfo=ZoneInfo("Asia/Taipei"))) == [
        "2026-12-30", "2026-12-29",
    ]


@pytest.mark.parametrize("bad_response", [{"stat": "no data"}, dated_payload()])
def test_unavailable_or_wrong_date_tries_previous_session(monkeypatch, bad_response):
    monkeypatch.setattr(official, "_twse_credit_query_dates", lambda: ["2026-12-31", "2026-12-30"])
    calls = []

    def fake(url, *, params=None):
        assert url == official.TWSE_MARGIN
        calls.append(params["date"])
        return bad_response if len(calls) == 1 else dated_payload()

    monkeypatch.setattr(official, "_get_json", fake)
    assert official._safe_twse_credit_rows()[0]["_date"] == "2026-12-30"
    assert calls == ["20261231", "20261230"]


def test_bounded_fallback_without_date_is_not_relabelled(monkeypatch):
    monkeypatch.setattr(official, "_twse_credit_query_dates", lambda: ["2026-12-31", "2026-12-30"])
    calls = []
    monkeypatch.setattr(official, "_get_json", lambda url, params=None: calls.append(params["date"]) or {"stat": "no data"})
    monkeypatch.setattr(official, "_safe_rows", lambda url: [{"股票代號": "2330", "融資今日餘額": "10"}])
    rows = official._safe_twse_credit_rows()
    assert calls == ["20261231", "20261230"] and "_date" not in rows[0]


def test_new_margin_does_not_inherit_old_balances():
    old = {"credit_date": "2026-12-29", "credit_unit": "lots", "margin_balance": 10, "sbl_balance": 5}
    new = {"credit_date": "2026-12-30", "credit_unit": "lots", "short_balance": 3}
    merged = official._merge_latest_credit(old, new)
    assert merged["credit_date"] == "2026-12-30" and "margin_balance" not in merged and "sbl_balance" not in merged


def test_finmind_mixed_session_sbl_not_attached():
    margin = [{"stock_id": "2330", "date": "2026-12-29", "MarginPurchaseTodayBalance": 8}]
    sbl = [{"stock_id": "2330", "date": "2026-12-30", "SBLShortSalesCurrentDayBalance": 9}]
    result = _aggregate_credit_rows(margin, sbl, {"2330"})["2330"]
    assert result["credit_date"] == "2026-12-29" and "sbl_balance" not in result
