# -*- coding: utf-8 -*-
"""buyback_shadow SEC 403 차단기 (12-02): 같은 URL 403 두 번이면 실패, 그런 URL 연속 2개면 차단 →
남은 조회 즉시 None, us_scan은 원장에 쓰지 않고 알림 + rc 1 (12-01 밤 3.5시간 매달림)."""
from __future__ import annotations

import sys
import urllib.error
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import buyback_shadow as B  # noqa: E402
import live_lane_common  # noqa: E402


def _http_err(code: int):
    return urllib.error.HTTPError("https://www.sec.gov/x", code, f"HTTP Error {code}", None, None)


# ---------------------------------------------------------------- 자사주 스캔 차단기
@pytest.fixture
def sec_reset(monkeypatch):
    monkeypatch.setattr(B, "_SEC_403_STREAK", [0])
    monkeypatch.setattr(B, "_SEC_BLOCKED", [False])
    monkeypatch.setattr(B, "_SEC_LAST", [0.0])
    monkeypatch.setattr(B, "_SEC_CALLS", [0])
    monkeypatch.setattr(B, "_SEC_BLOCK_REASON", [""])
    monkeypatch.setattr(B, "_SEC_DEADLINE", [None])
    monkeypatch.setattr(B.time, "sleep", lambda s: None)
    monkeypatch.setattr(B, "log", lambda tag, msg: None)


def _always(code):
    calls = []
    def http(url, headers, timeout):
        calls.append(url); raise _http_err(code)
    return http, calls


def test_429_per_url_cap_then_trip(monkeypatch, sec_reset):
    """429 백오프 60+120 = 180초 뒤 다음 180초는 상한 300초 초과 → URL 실패. 연속 2 URL → 차단."""
    http, calls = _always(429)
    monkeypatch.setattr(B, "HTTP", http)
    assert B.sec_get("u1") is None and len(calls) == 3 and not B._SEC_BLOCKED[0]
    assert B.sec_get("u2") is None and B._SEC_BLOCKED[0]
    assert "429" in B._SEC_BLOCK_REASON[0]


def test_deadline_passed_blocks_without_call(monkeypatch, sec_reset):
    http, calls = _always(500)
    monkeypatch.setattr(B, "HTTP", http)
    B._SEC_DEADLINE[0] = B.time.time() - 1
    assert B.sec_get("u") is None and calls == [] and B._SEC_BLOCKED[0]
    assert "예산" in B._SEC_BLOCK_REASON[0]


def test_backoff_beyond_deadline_blocks(monkeypatch, sec_reset):
    http, calls = _always(403)
    monkeypatch.setattr(B, "HTTP", http)
    B._SEC_DEADLINE[0] = B.time.time() + 10      # 60초 백오프가 예산을 넘는다
    assert B.sec_get("u") is None and len(calls) == 1 and B._SEC_BLOCKED[0]


def test_us_scan_sets_deadline(monkeypatch, tmp_path, sec_reset):
    monkeypatch.setattr(B, "US_LEDGER", tmp_path / "us.jsonl")
    monkeypatch.setattr(B, "fts_day", lambda q, d: [])
    before = B.time.time()
    assert B.us_scan(date(2026, 12, 1), date(2026, 12, 1), dry=True) == 0
    assert B._SEC_DEADLINE[0] >= before + B.SCAN_BUDGET_SEC - 1
    assert B.SCAN_BUDGET_SEC < 7200                # 작업 한도 2시간 안


def test_sec_get_trips_after_two_403_urls(monkeypatch, sec_reset):
    calls = []
    def http(url, headers, timeout):
        calls.append(url); raise _http_err(403)
    monkeypatch.setattr(B, "HTTP", http)
    assert B.sec_get("u1") is None and not B._SEC_BLOCKED[0]
    assert B.sec_get("u2") is None and B._SEC_BLOCKED[0]
    assert len(calls) == 4                     # URL당 2번(1회 백오프 재시도)
    assert B.sec_get("u3") is None and len(calls) == 4   # 차단 후엔 호출 없음


def test_sec_get_success_resets_streak(monkeypatch, sec_reset):
    seq = iter([_http_err(403), _http_err(403), b"ok", _http_err(403), _http_err(403)])
    def http(url, headers, timeout):
        x = next(seq)
        if isinstance(x, Exception):
            raise x
        return x
    monkeypatch.setattr(B, "HTTP", http)
    assert B.sec_get("u1") is None
    assert B.sec_get("u2") == b"ok"
    assert B.sec_get("u3") is None and not B._SEC_BLOCKED[0]


def test_sec_get_429_keeps_old_backoff(monkeypatch, sec_reset):
    seq = iter([_http_err(429), _http_err(429), b"ok"])
    def http(url, headers, timeout):
        x = next(seq)
        if isinstance(x, Exception):
            raise x
        return x
    monkeypatch.setattr(B, "HTTP", http)
    assert B.sec_get("u") == b"ok" and not B._SEC_BLOCKED[0]


def test_us_scan_blocked_does_not_write_and_alerts(monkeypatch, tmp_path, sec_reset):
    ledger = tmp_path / "us.jsonl"
    monkeypatch.setattr(B, "US_LEDGER", ledger)
    monkeypatch.setattr(B, "fts_day", lambda q, d: [])
    B._SEC_BLOCKED[0] = True
    sent = []
    monkeypatch.setattr(live_lane_common, "notify", lambda text, tag="lane": sent.append(text) or True)
    rc = B.us_scan(date(2026, 12, 1), date(2026, 12, 1), dry=False)
    assert rc == 1 and len(sent) == 1 and not ledger.exists()
