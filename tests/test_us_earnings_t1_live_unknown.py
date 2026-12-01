# -*- coding: utf-8 -*-
"""T1 접수 불명 복구·즉시 알림(11-27) — 캐너리(0aa8cd8)와 같은 원칙: 조회로 복구만, 여기서 다시 내지 않는다."""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import us_earnings_t1_live as t1  # noqa: E402


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr(t1, "_order_window", lambda now_et=None: "ok")
    monkeypatch.setattr(t1, "LEDGER", tmp_path / "live.jsonl")
    sent = []
    monkeypatch.setattr(t1, "notify", lambda text, tag="lane": sent.append(text) or True)
    return sent


def _rows():
    p = t1.LEDGER
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


class K:
    def __init__(self, ccnl=None, boom=False):
        self.ccnl, self.boom, self.placed = ccnl or [], boom, []

    def inquire_ccnl_us(self, token, start_date, end_date, ticker=""):
        if self.boom:
            raise ConnectionError("dns")
        return [r for r in self.ccnl if not ticker or r["ticker"] == ticker]


def test_recover_unique_match_only():
    k = K([{"order_no": "0031", "ticker": "ABC", "side": "buy", "order_qty": 5}])
    assert t1.recover_unknown_us(k, "t", "ABC", "buy", 5, "2026-11-27", set()) == ("ok", "0031", "recovered_after_unknown")
    assert t1.recover_unknown_us(k, "t", "ABC", "buy", 5, "2026-11-27", {"0031"})[0] == "unknown"     # 이미 원장에 있는 번호
    assert t1.recover_unknown_us(k, "t", "ABC", "sell", 5, "2026-11-27", set())[2] == "not_found_after_recheck"
    k2 = K([{"order_no": "1", "ticker": "ABC", "side": "buy", "order_qty": 5},
            {"order_no": "2", "ticker": "ABC", "side": "buy", "order_qty": 5}])
    assert t1.recover_unknown_us(k2, "t", "ABC", "buy", 5, "2026-11-27", set()) == ("unknown", "", "ambiguous_after_unknown:2")
    assert t1.recover_unknown_us(K(boom=True), "t", "ABC", "buy", 5, "2026-11-27", set()) == ("unknown", "", "recheck_failed:ConnectionError")


def _due(monkeypatch, k):
    monkeypatch.setattr(t1, "_today_et", lambda: datetime(2026, 11, 30).date())
    monkeypatch.setattr(t1, "_positions", lambda: {"VRRM": {"status": "OPEN", "filled_qty": 62, "entry_session": "2026-10-30"}})
    monkeypatch.setattr(t1, "_sessions_between", lambda d0, d1: 20)
    monkeypatch.setattr(t1, "_kis", lambda: (k, "tok"))


def test_sell_unknown_recovered_writes_order_no_and_no_alert(monkeypatch, _env):
    k = K([{"order_no": "0099", "ticker": "VRRM", "side": "sell", "order_qty": 62}])
    _due(monkeypatch, k)
    monkeypatch.setattr(t1, "place_safely", lambda *a, **kw: {"success": None, "order_no": "", "msg": "unknown:ReadTimeout"})
    assert t1.cmd_sell(False) == 0
    o = [r for r in _rows() if r["kind"] == "order"][-1]
    assert (o["order_no"], o["success"], o["state"]) == ("0099", True, "ok") and "recovered_after_unknown" in o["msg"]
    assert _env == []


def test_sell_failure_alerts_and_rc3_without_resubmit(monkeypatch, _env):
    calls = []
    _due(monkeypatch, K())
    monkeypatch.setattr(t1, "place_safely", lambda *a, **kw: calls.append(1) or {"success": None, "order_no": "", "msg": "unknown:500"})
    assert t1.cmd_sell(False) == 3
    assert len(calls) == 1                                    # 다시 내지 않는다
    assert _env and "VRRM" in _env[0] and "not_found_after_recheck" in _env[0]
    assert [r for r in _rows() if r["kind"] == "order"][-1]["state"] == "unknown"


def test_sell_rejected_alerts(monkeypatch, _env):
    _due(monkeypatch, K())
    monkeypatch.setattr(t1, "place_safely", lambda *a, **kw: {"success": False, "order_no": "", "msg": "매도가능수량 부족"})
    assert t1.cmd_sell(False) == 3 and "rejected" in _env[0]


def test_buy_unknown_alerts_rc3(monkeypatch, _env, tmp_path):
    sh = tmp_path / "shadow.jsonl"
    sh.write_text(json.dumps({"kind": "signal", "session": "2026-11-27", "ticker": "ALKT", "selected_I1": True, "dvol20": 9e6,
                              "score": 0.05, "close_a": 15.5}) + "\n" + json.dumps({"kind": "run", "session": "2026-11-27"}) + "\n",
                  encoding="utf-8")
    monkeypatch.setattr(t1, "SHADOW", sh)
    monkeypatch.setattr(t1, "_env_gate", lambda: (True, {"enabled_flag": "true", "mismatch": False, "min_dvol": 5e6,
                                                         "budget": 2e6, "slot": 28e4, "max_slots": 7, "max_new": 1}))
    monkeypatch.setattr(t1, "_isolation_gate", lambda: True)
    monkeypatch.setattr(t1, "_today_et", lambda: datetime(2026, 11, 27).date())
    monkeypatch.setattr(t1, "_usdkrw", lambda: 1336.0)

    class KB(K):
        def get_balance(self, token, **kw):
            return {"stocks": [], "orderable_cash": 1500.0}
    monkeypatch.setattr(t1, "_kis", lambda: (KB(), "tok"))
    monkeypatch.setattr(t1, "place_safely", lambda *a, **kw: {"success": None, "order_no": "", "msg": "unknown:ReadTimeout"})
    assert t1.cmd_buy(False) == 3
    assert _env and "ALKT" in _env[0]
    rows = _rows()
    assert any(r["kind"] == "position" and r["ticker"] == "ALKT" and r["status"] == "OPEN" for r in rows)   # 불명도 OPEN 보호 유지

def test_sessions_between_raises_on_empty_or_stale_iwm(monkeypatch):
    """12-01: 빈·낡은 IWM 결과를 조용히 세면 만기를 '아직 아님'으로 잘못 봐 매도를 건너뛴다."""
    import types
    import pandas as pd
    fake = types.SimpleNamespace(download=lambda *a, **k: pd.DataFrame())
    monkeypatch.setitem(sys.modules, "yfinance", fake)
    with pytest.raises(RuntimeError):
        t1._sessions_between("2026-10-30", datetime(2026, 11, 30).date())
    stale = pd.DataFrame({"Close": [1.0, 1.0]}, index=pd.to_datetime(["2026-11-02", "2026-11-03"]))
    fake.download = lambda *a, **k: stale
    with pytest.raises(RuntimeError):
        t1._sessions_between("2026-10-30", datetime(2026, 11, 30).date())
    ok = pd.DataFrame({"Close": [1.0] * 3}, index=pd.to_datetime(["2026-11-25", "2026-11-26", "2026-11-27"]))
    fake.download = lambda *a, **k: ok
    assert t1._sessions_between("2026-11-24", datetime(2026, 11, 30).date()) == 4


def test_sell_alerts_rc3_when_session_count_fails(monkeypatch, _env):
    _due(monkeypatch, K())
    monkeypatch.setattr(t1, "_sessions_between", lambda d0, d1: (_ for _ in ()).throw(RuntimeError("IWM 거래일 조회 실패")))
    monkeypatch.setattr(t1, "place_safely", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("주문 금지")))
    assert t1.cmd_sell(False) == 3
    assert _env and "만기 판정 실패" in _env[0]
