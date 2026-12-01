# -*- coding: utf-8 -*-
"""DART 거래계획 수집 증분 조회(12-01) — 매일 365일 전체 재조회(하루 약 390회)를 마지막 조회일 −7일부터로 줄인다."""
from __future__ import annotations

import json
import sys
import types
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import dart_insider_ledger as L  # noqa: E402

TUE = date(2026, 12, 1)       # 화요일
MON = date(2026, 11, 30)


def test_scan_start_incremental_full_on_monday_and_fallbacks():
    full = TUE.replace(year=2025, month=12, day=1)
    assert L.plans_scan_start({}, TUE) == full                                        # 상태 없음 → 전체
    assert L.plans_scan_start({"plans_scanned_through": "garbage"}, TUE) == full
    assert L.plans_scan_start({"plans_scanned_through": "2026-11-28"}, TUE) == date(2026, 11, 21)
    assert L.plans_scan_start({"plans_scanned_through": "2026-11-28"}, MON).year == 2025  # 월요일 안전망
    assert L.plans_scan_start({"plans_scanned_through": "2024-01-01"}, TUE) == full     # 오래된 상태는 365일로 제한
    assert L.plans_scan_start({"plans_scanned_through": "2027-01-01"}, TUE) == date(2026, 11, 24)  # 미래 값은 오늘로


def _run(tmp_path, monkeypatch, st, today, fail=False):
    state, out = tmp_path / "st.json", tmp_path / "plan.jsonl"
    state.write_text(json.dumps(st), encoding="utf-8")
    monkeypatch.setattr(L, "STATE", state)
    monkeypatch.setattr(L, "OUT_PLAN", out)
    monkeypatch.setattr(L, "SLEEP", 0)
    monkeypatch.setattr(L.time, "sleep", lambda s: None)

    class D(date):
        @classmethod
        def today(cls):
            return today
    monkeypatch.setattr(L, "date", D)
    calls = []

    def get(url):
        calls.append(url)
        if fail:
            raise ConnectionError("timeout")
        return json.dumps({"status": "000", "total_page": 1, "list": [
            {"report_nm": "주식등의대량보유상황보고서(거래계획)", "rcept_no": f"R{len(calls)}", "stock_code": "005930",
             "corp_name": "x", "rcept_dt": "20261130", "flr_nm": "y"}]})
    monkeypatch.setattr(L, "_get", get)
    monkeypatch.setitem(sys.modules, "runtime.kr_event_lane", types.SimpleNamespace(dart_document_text=lambda rno, max_chars=0: ""))
    L.plans("key", None)
    return calls, json.loads(state.read_text(encoding="utf-8"))


def test_incremental_run_uses_few_list_calls_and_advances_state(tmp_path, monkeypatch):
    calls, st = _run(tmp_path, monkeypatch, {"plans_scanned_through": "2026-11-28"}, TUE)
    lists = [u for u in calls if "list.json" in u]
    assert len(lists) == 1 and "bgn_de=20261121" in lists[0]           # 창 하나(11-21~12-01)
    assert st["plans_scanned_through"] == "2026-12-01"


def test_failed_list_call_does_not_advance_state(tmp_path, monkeypatch):
    _, st = _run(tmp_path, monkeypatch, {"plans_scanned_through": "2026-11-28"}, TUE, fail=True)
    assert st["plans_scanned_through"] == "2026-11-28"
