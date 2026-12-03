# -*- coding: utf-8 -*-
"""국내 주문체결조회(12-03 커맨드센터 A안): 레거시 TTTC8001R fallback 제거 → 같은 공식 TR(TTTC0081R)을 짧게 쉬고 1회 재조회.
호출·대기 상한은 기존(2패스×3회·3.6초) 이하."""
from __future__ import annotations

from unittest.mock import Mock

import pytest

import kis_api


def _ok(rows):
    r = Mock()
    r.raise_for_status.return_value = None
    r.json.return_value = {"rt_cd": "0", "output1": rows}
    return r


@pytest.fixture()
def env(monkeypatch):
    calls, sleeps = [], []
    monkeypatch.setattr(kis_api, "IS_PAPER", False)
    monkeypatch.setattr(kis_api, "ACCOUNT_NO", "12345678-01")
    monkeypatch.setattr(kis_api, "_headers", lambda token, tr_id="", **k: {"tr_id": tr_id})
    monkeypatch.setattr(kis_api.time, "sleep", lambda s: sleeps.append(s))
    return calls, sleeps, monkeypatch


def test_uses_only_official_tr_and_returns_rows(env):
    calls, sleeps, mp = env
    mp.setattr(kis_api, "_kis_get", lambda url, headers=None, params=None, timeout=0: calls.append(headers["tr_id"]) or
               _ok([{"odno": "1", "pdno": "005930", "sll_buy_dvsn_cd": "01", "ord_qty": "1", "tot_ccld_qty": "1"}]))
    rows = kis_api.inquire_daily_ccld_kr("tok", "20261203", "20261203")
    assert calls == ["TTTC0081R"] and rows[0]["order_no"] == "1" and sleeps == []


def test_recheck_once_after_retries_then_succeeds(env):
    calls, sleeps, mp = env
    n = {"v": 0}

    def get(url, headers=None, params=None, timeout=0):
        calls.append(headers["tr_id"]); n["v"] += 1
        if n["v"] <= kis_api.KIS_QUERY_RETRY:
            raise ConnectionError("down")
        return _ok([])
    mp.setattr(kis_api, "_kis_get", get)
    assert kis_api.inquire_daily_ccld_kr("tok", "20261203") == []
    assert set(calls) == {"TTTC0081R"} and len(calls) == kis_api.KIS_QUERY_RETRY + 1


def test_total_calls_and_wait_not_above_old_two_pass(env):
    calls, sleeps, mp = env

    def get(url, headers=None, params=None, timeout=0):
        calls.append(headers["tr_id"])
        raise ConnectionError("down")
    mp.setattr(kis_api, "_kis_get", get)
    with pytest.raises(ConnectionError):
        kis_api.inquire_daily_ccld_kr("tok", "20261203")
    r = kis_api.KIS_QUERY_RETRY
    old_calls, old_wait = 2 * r, 2 * sum(0.6 * k for k in range(1, r))
    assert "TTTC8001R" not in calls
    assert len(calls) == r + 1 <= old_calls
    assert sum(sleeps) <= old_wait + 1e-9
