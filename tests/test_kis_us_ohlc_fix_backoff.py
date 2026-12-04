# -*- coding: utf-8 -*-
"""12-05 US 현재가 OHLC 보정(일봉 조회) 500 백오프 — 실패 종목은 30분간 다시 부르지 않고 현재가는 그대로 돌려준다."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kis_api as k  # noqa: E402


class _Resp:
    def raise_for_status(self):
        return None

    def json(self):
        return {"rt_cd": "0", "output": {"last": "10.5", "diff": "0.5", "base": "10.0",
                                          "open": "10.5", "high": "10.5", "low": "10.5", "tvol": "100"}}


def test_ohlc_fix_failure_backs_off_and_keeps_price(monkeypatch):
    calls = []
    monkeypatch.setattr(k, "_get_us_quote_codes", lambda t, tok: ("NAS", "NAS"))
    monkeypatch.setattr(k, "_kis_get", lambda *a, **kw: _Resp())
    monkeypatch.setattr(k, "_headers", lambda *a, **kw: {})
    monkeypatch.setattr(k, "_require_kis_success", lambda *a, **kw: None)

    def _daily(t, tok, lookback_days=1):
        calls.append(t)
        raise RuntimeError("500 Server Error")

    monkeypatch.setattr(k, "_daily_ohlcv_us_kis", _daily)
    monkeypatch.setattr(k, "_US_OHLC_FIX_FAIL_AT", {})
    now = [1_000_000.0]
    monkeypatch.setattr(k.time, "time", lambda: now[0])
    q1 = k._get_price_us_kis("MRVL", "tok")
    q2 = k._get_price_us_kis("MRVL", "tok")              # 30분 안 — 일봉 재조회 안 함
    assert q1["price"] == q2["price"] == 10.5 and calls == ["MRVL"]
    now[0] += k.US_OHLC_FIX_BACKOFF_SEC + 1
    k._get_price_us_kis("MRVL", "tok")
    assert calls == ["MRVL", "MRVL"]
