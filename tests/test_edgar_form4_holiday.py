# -*- coding: utf-8 -*-
"""edgar_form4_daily SEC 403 처리 (12-02): SEC 휴무일 인덱스는 404가 아니라 403 → 휴무일만 건너뛰고,
평일 403은 멈추고 알림 + rc 1 (2026-05-25 메모리얼데이에서 09-11경부터 매일 조용히 멈춰 있었다)."""
from __future__ import annotations

import json
import sys
import urllib.error
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import edgar_form4_daily as F  # noqa: E402
import live_lane_common  # noqa: E402


def _http_err(code: int):
    return urllib.error.HTTPError("https://www.sec.gov/x", code, f"HTTP Error {code}", None, None)


# ---------------------------------------------------------------- Form 4
def test_sec_closed_federal_holidays():
    assert F.sec_closed(date(2026, 5, 25))      # 메모리얼데이
    assert F.sec_closed(date(2026, 11, 11))     # 재향군인의 날(NYSE 개장·SEC 휴무)
    assert F.sec_closed(date(2026, 10, 12))     # 콜럼버스데이
    assert F.sec_closed(date(2025, 1, 9))       # 특별 휴무
    assert not F.sec_closed(date(2026, 5, 26))
    assert not F.sec_closed(date(2026, 11, 27))  # 추수감사절 다음날 — SEC 개장


def test_form4_filings_403_holiday_skips_weekday_raises(monkeypatch):
    def boom(url, timeout=60.0):
        raise _http_err(403)
    monkeypatch.setattr(F, "_get", boom)
    assert F.form4_filings(date(2026, 5, 25), {}) == []
    with pytest.raises(urllib.error.HTTPError):
        F.form4_filings(date(2026, 5, 26), {})


def test_form4_filings_404_any_day_skips(monkeypatch):
    def boom(url, timeout=60.0):
        raise _http_err(404)
    monkeypatch.setattr(F, "_get", boom)
    assert F.form4_filings(date(2026, 5, 26), {}) == []


def _run_main(monkeypatch, tmp_path, get, frm, to, ciks=None, extra=()):
    monkeypatch.setattr(F, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(F, "OUT", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(F, "SLEEP", 0)
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    monkeypatch.setattr(F, "cik_map", lambda: ciks or {})
    monkeypatch.setattr(F, "_get", get)
    sent = []
    monkeypatch.setattr(live_lane_common, "notify", lambda text, tag="lane": sent.append(text) or True)
    monkeypatch.setattr(sys, "argv", ["x", "--from", frm, "--to", to, *extra])
    rc = F.main()
    st = json.loads((tmp_path / "state.json").read_text(encoding="utf-8")) if (tmp_path / "state.json").exists() else {}
    return rc, st.get("days_done", []), sent


def test_main_passes_holiday_and_continues(monkeypatch, tmp_path):
    def get(url, timeout=60.0):
        if "20260525" in url:
            raise _http_err(403)
        return b"Form Type   Company Name   CIK   Date Filed   File Name\n"
    rc, done, sent = _run_main(monkeypatch, tmp_path, get, "2026-05-22", "2026-05-27")
    assert rc == 0 and sent == []
    assert done == ["2026-05-22", "2026-05-25", "2026-05-26", "2026-05-27"]


def test_main_weekday_403_stops_and_alerts(monkeypatch, tmp_path):
    def get(url, timeout=60.0):
        if "20260526" in url:
            raise _http_err(403)
        return b""
    rc, done, sent = _run_main(monkeypatch, tmp_path, get, "2026-05-22", "2026-05-27")
    assert rc == 1 and len(sent) == 1 and "2026-05-26" in sent[0]
    assert done == ["2026-05-22", "2026-05-25"]   # 05-26부터 다음 실행 재시도


def test_sleep_keeps_worst_case_under_sec_limit():
    # 응답이 가장 빠른 구간(0.05초)에서도 SEC 한도 10 req/s 아래(12-02 커맨드센터: 0.05 기각, 0.08 채택)
    assert F.SLEEP >= 0.08 and 1 / (0.05 + F.SLEEP) < 8.0


# ---------------------------------------------------------------- 시간 예산(12-02)
_IDX = ("Form Type   Company Name   CIK   Date Filed   File Name\n"
        + "".join(f"4   CO{i}   100   2026-05-26   edgar/data/100/a{i}.txt\n" for i in range(5))).encode()


def _clock(monkeypatch, step):
    t = {"v": 0.0}

    def mono():
        t["v"] += step
        return t["v"]
    monkeypatch.setattr(F.time, "monotonic", mono)


def test_budget_stops_mid_day_without_marking_done_rc0(monkeypatch, tmp_path, capsys):
    _clock(monkeypatch, 10.0)    # 시계를 부를 때마다 10초 — 예산 75초면 둘째 날 도중에 끊긴다
    rc, done, sent = _run_main(monkeypatch, tmp_path, lambda url, timeout=60.0: _IDX if url.endswith(".idx") else b"",
                               "2026-05-26", "2026-05-29", ciks={"100": "AAA"}, extra=("--budget-sec", "75"))
    out = capsys.readouterr().out
    assert rc == 0 and sent == []
    assert done == ["2026-05-26"]                         # 끊긴 날은 완료 표시 안 함 → 다음 실행이 같은 날부터
    assert "따라잡기 진행 중" in out and "남은 평일 3일" in out


def test_budget_zero_is_unlimited(monkeypatch, tmp_path):
    _clock(monkeypatch, 1000.0)
    rc, done, _ = _run_main(monkeypatch, tmp_path, lambda url, timeout=60.0: _IDX if url.endswith(".idx") else b"",
                            "2026-05-26", "2026-05-27", ciks={"100": "AAA"}, extra=("--budget-sec", "0"))
    assert rc == 0 and done == ["2026-05-26", "2026-05-27"]


def _idx(n):
    return ("Form Type   Company Name   CIK   Date Filed   File Name\n"
            + "".join(f"4   CO{i}   100   2026-05-26   edgar/data/100/a{i}.txt\n" for i in range(n))).encode()


def _docs(n, bad):
    def get(url, timeout=60.0):
        if url.endswith(".idx"):
            return _idx(n)
        name = url.rsplit("/", 1)[-1].replace(".txt", "")
        if name in bad:
            raise bad[name]
        return b""
    return get


def test_three_consecutive_blocked_docs_stop_day_alert_rc1(monkeypatch, tmp_path):
    bad = {f"a{i}": _http_err(403) for i in (3, 4, 5)}
    rc, done, sent = _run_main(monkeypatch, tmp_path, _docs(100, bad), "2026-05-26", "2026-05-27", ciks={"100": "AAA"})
    assert rc == 1 and done == [] and len(sent) == 1 and "연속 3건" in sent[0]


def test_scattered_failures_at_5pct_stop_day(monkeypatch, tmp_path):
    bad = {f"a{i}": ConnectionError("reset") for i in (1, 10, 20, 30, 40)}   # 5/100 = 5%, 차단 아님·비연속
    rc, done, sent = _run_main(monkeypatch, tmp_path, _docs(100, bad), "2026-05-26", "2026-05-26", ciks={"100": "AAA"})
    assert rc == 1 and done == [] and "5/100" in sent[0]


def test_one_or_two_failures_pass_and_log_accessions(monkeypatch, tmp_path, capsys):
    bad = {"a7": _http_err(429), "a9": _http_err(403)}                        # 2건 — 비연속, 10건 중 20%여도 3건 미만
    rc, done, sent = _run_main(monkeypatch, tmp_path, _docs(10, bad), "2026-05-26", "2026-05-26", ciks={"100": "AAA"})
    out = capsys.readouterr().out
    assert rc == 0 and done == ["2026-05-26"] and sent == []
    assert "문서 실패 2건 넘어감: a7, a9" in out


def test_blocked_counter_resets_on_success(monkeypatch, tmp_path):
    bad = {f"a{i}": _http_err(403) for i in (1, 2, 4, 5)}                     # 2연속·성공·2연속 → 연속 3 미달, 4/100 < 5%
    rc, done, _ = _run_main(monkeypatch, tmp_path, _docs(100, bad), "2026-05-26", "2026-05-26", ciks={"100": "AAA"})
    assert rc == 0 and done == ["2026-05-26"]


def test_weekday_403_still_alerts_under_budget(monkeypatch, tmp_path):
    def get(url, timeout=60.0):
        raise _http_err(403)
    rc, _, sent = _run_main(monkeypatch, tmp_path, get, "2026-05-26", "2026-05-27")
    assert rc == 1 and len(sent) == 1
