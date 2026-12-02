# -*- coding: utf-8 -*-
"""DART 소유보고 수집 증분 조회(12-02) — 전 종목 약 1,900회 재조회(817초, 단계 한도 900초)를
최근 소유보고 공시 종목 + 처음 보는 종목 + 오늘 차례 안전망 조(1/5)로 줄인다."""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import dart_insider_ledger as L  # noqa: E402

WED = date(2026, 12, 2)


def test_scan_start_bootstrap_and_fallbacks():
    assert L.holdings_scan_start({}, WED) is None                                            # 상태 없음 → 전 종목
    assert L.holdings_scan_start({"holdings_fetched_at": {"a": "2026-12-01T12:05:00+00:00",
                                                          "b": "2026-11-30T12:05:00+00:00"}}, WED) == date(2026, 11, 23)
    assert L.holdings_scan_start({"holdings_scanned_through": "2026-12-01"}, WED) == date(2026, 11, 24)
    assert L.holdings_scan_start({"holdings_scanned_through": "2026-10-01"}, WED) is None      # 30일 넘게 끊김 → 전 종목
    assert L.holdings_scan_start({"holdings_scanned_through": "garbage"}, WED) is None
    assert L.holdings_scan_start({"holdings_scanned_through": "2027-01-01"}, WED) == date(2026, 11, 25)


def _run(tmp_path, monkeypatch, st, tickers, filings, list_fail=False, today=WED, full=False):
    kr = tmp_path / "kr"; kr.mkdir()
    for t in tickers:
        (kr / f"kr_{t}.csv").write_text("x", encoding="utf-8")
    cmap = tmp_path / "corp.json"; cmap.write_text(json.dumps({t: f"C{t}" for t in tickers}), encoding="utf-8")
    state = tmp_path / "st.json"; state.write_text(json.dumps(st), encoding="utf-8")
    for k, v in {"KR_DIR": kr, "CORP_MAP": cmap, "STATE": state, "OUT_HOLD": tmp_path / "h.jsonl", "SLEEP": 0}.items():
        monkeypatch.setattr(L, k, v)
    monkeypatch.setattr(L.time, "sleep", lambda s: None)

    class D(date):
        @classmethod
        def today(cls):
            return today
    monkeypatch.setattr(L, "date", D)
    calls = []

    def get(url):
        calls.append(url)
        if "list.json" in url:
            if list_fail:
                raise ConnectionError("timeout")
            return json.dumps({"status": "000", "total_page": 1, "list": [
                {"report_nm": nm, "stock_code": sc, "rcept_dt": dt} for sc, dt, nm in filings]})
        return json.dumps({"status": "013", "list": []})
    monkeypatch.setattr(L, "_get", get)
    L.holdings("key", None, 1, full=full)
    elestock = sorted(u.split("corp_code=C")[1] for u in calls if "elestock" in u)
    return calls, elestock, json.loads(state.read_text(encoding="utf-8"))


def _st(tickers, fetched="2026-12-01T12:05:00+00:00"):
    return {"holdings_done": list(tickers), "holdings_fetched_at": {t: fetched for t in tickers},
            "holdings_scanned_through": "2026-12-01"}


def test_incremental_fetches_only_new_filers_new_tickers_and_today_bucket(tmp_path, monkeypatch):
    tickers = [f"{i:06d}" for i in range(1, 41)]
    known = tickers[:-1]                                    # 마지막 종목은 처음 본다
    filings = [("000003", "20261202", "임원\u318d주요주주특정증권등소유상황보고서"),
               ("000004", "20261202", "[기재정정]임원\u318d주요주주특정증권등소유상황보고서"),
               ("000005", "20261130", "임원\u318d주요주주특정증권등소유상황보고서"),      # 12-01에 이미 불러옴 → 안 부른다
               ("000006", "20261202", "주식등의대량보유상황보고서(일반)")]            # 다른 보고서 → 무시
    calls, got, st = _run(tmp_path, monkeypatch, _st(known), tickers, filings)
    bucket = {t for t in known if L._bucket(t) == WED.weekday()}
    assert set(got) == {"000003", "000004", "000040"} | bucket
    assert len(got) < len(tickers)
    assert sum("list.json" in u for u in calls) == 1 and "bgn_de=20261124" in calls[0]
    assert st["holdings_scanned_through"] == "2026-12-02"


def test_list_failure_falls_back_to_full_refresh_days(tmp_path, monkeypatch):
    tickers = [f"{i:06d}" for i in range(1, 11)]
    _, got, st = _run(tmp_path, monkeypatch, _st(tickers, "2026-11-30T12:05:00+00:00"), tickers, [], list_fail=True)
    assert got == tickers                                   # 이틀 전 조회 → refresh_days=1 기준 전부
    assert st["holdings_scanned_through"] == "2026-12-02"   # 전 종목을 끝까지 돌았으면 앞으로 민다


def test_weekend_has_no_bucket(tmp_path, monkeypatch):
    tickers = [f"{i:06d}" for i in range(1, 21)]
    _, got, _ = _run(tmp_path, monkeypatch, _st(tickers), tickers, [], today=date(2026, 12, 5))   # 토요일
    assert got == []


def test_full_flag_scans_all(tmp_path, monkeypatch):
    tickers = [f"{i:06d}" for i in range(1, 21)]
    calls, got, _ = _run(tmp_path, monkeypatch, _st(tickers, "2026-11-30T12:05:00+00:00"), tickers, [], full=True)
    assert got == tickers and not any("list.json" in u for u in calls)


def test_buckets_cover_every_ticker_in_a_week():
    tickers = [f"{i:06d}" for i in range(1, 2001)]
    sizes = [sum(L._bucket(t) == b for t in tickers) for b in range(L.HOLD_BUCKETS)]
    assert sum(sizes) == len(tickers) and min(sizes) > 300
