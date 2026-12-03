# -*- coding: utf-8 -*-
"""T1 NYSE LOO 한도 가드·거부 감지(11-16). YSS 11-13: NYSE가 NBBO +20% 넘는 한도를 거부. 네트워크·주문 없음."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import us_earnings_t1_live as T  # noqa: E402


def test_loo_limit_nyse_gapdown_uses_nbbo_guard():
    # YSS 재현: 전일 6.60 → 한도 8.25는 장전 5.85의 +41% → 거부됐다. 가드 후 5.85×1.15 = 6.73(+15%, 20% 안쪽)
    lim, rule = T.loo_limit(6.60, "NYSE", 5.85)
    assert rule == "nbbo_guard" and lim == round(5.85 * T.NYSE_NBBO_CAP, 2)
    assert lim / 5.85 - 1 < 0.20


def test_loo_limit_nyse_gapup_keeps_base_and_nasdaq_untouched():
    assert T.loo_limit(32.09, "NYSE", 36.0) == (round(32.09 * 1.25, 2), "base")      # KRMN 갭업: 기본이 더 낮음
    assert T.loo_limit(3.34, "NASD", 3.10) == (round(3.34 * 1.25, 2), "base")        # VRRM: NASDAQ은 가드 없음
    assert T.loo_limit(6.60, "NYSE", None) == (8.25, "nbbo_missing")                 # 호가 없으면 기본(기록만)
    assert T.loo_limit(6.60, "AMEX", 5.85)[1] == "nbbo_guard"


def test_reconcile_marks_reject_and_alerts(tmp_path, monkeypatch):
    led = tmp_path / "led.jsonl"
    led.write_text(json.dumps({"kind": "order", "session": "2026-11-13", "ticker": "YSS", "side": "buy", "qty": 15,
                               "limit": 8.25, "order_no": "0031109224", "success": True, "at": "2026-11-13T14:20:03+00:00"}) + "\n"
                   + json.dumps({"kind": "position", "ticker": "YSS", "status": "OPEN", "qty": 15}) + "\n", encoding="utf-8")
    monkeypatch.setattr(T, "LEDGER", led)
    monkeypatch.setattr(T, "_today_et", lambda: "2026-11-16")

    class _Kis:
        @staticmethod
        def get_order_fill_us(token, order_no, ticker, at):
            return {"filled_qty": 0, "fill_price": 8.25, "raw": {"prcs_stat_name": "거부",
                    "rjct_rson_name": "LimitPrice {8.25 > 40.78% Limit 20.00% thru nbbo } nbbo:5.85"}}

    sent = []
    monkeypatch.setattr(T, "_kis", lambda: (_Kis, "tok"))
    monkeypatch.setattr(T, "_telegram", lambda m: sent.append(m) or True)
    import types
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(download=lambda *a, **k: []))
    assert T.cmd_reconcile() == 0
    pos = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines()][-1]
    assert pos["status"] == "CLOSED" and pos["close_reason"] == "loo_rejected" and "20.00%" in pos["reject_reason"]
    assert len(sent) == 1 and "YSS" in sent[0]


def test_close_krw_uses_fill_fx_and_estimates_fee(monkeypatch):
    """12-02 회계 대조: 청산 행에 원화 손익·환율·수수료가 없었다."""
    monkeypatch.setattr(T, "_usdkrw", lambda: 1400.0)
    p = {"entry_price": 10.0, "filled_qty": 10, "qty": 10, "fx_entry": 1300.0, "cost_krw": 999}
    r = T._close_krw(p, 10, 12.0)
    krw_in, krw_out = 10 * 10.0 * 1300.0, 10 * 12.0 * 1400.0
    assert r["fx_entry_source"] == "fill" and r["pnl_usd"] == 20.0
    assert r["fee_krw_est"] == round((krw_in + krw_out) * T.FEE_ONE_WAY)
    assert r["pnl_krw"] == round(krw_out - krw_in - (krw_in + krw_out) * T.FEE_ONE_WAY)
    assert r["fx_pnl_krw"] == round(10 * 12.0 * 100.0)


def test_close_krw_legacy_position_approximates_and_fx_failure_is_none(monkeypatch):
    monkeypatch.setattr(T, "_usdkrw", lambda: 1400.0)
    p = {"entry_price": 4.0, "filled_qty": 25, "qty": 25, "cost_krw": 25 * 4.0 * 1350.0}
    r = T._close_krw(p, 25, 5.0)
    assert r["fx_entry_source"] == "cost_krw_approx" and r["fx_entry_used"] == 1350.0 and r["pnl_krw"] is not None

    def boom():
        raise OSError("net")
    monkeypatch.setattr(T, "_usdkrw", boom)
    assert T._close_krw(p, 25, 5.0)["pnl_krw"] is None


def test_reconcile_sell_writes_krw_fields(tmp_path, monkeypatch):
    led = tmp_path / "led.jsonl"
    led.write_text(json.dumps({"kind": "position", "ticker": "LBTYA", "entry_session": "2026-11-03", "status": "OPEN",
                               "qty": 25, "filled_qty": 25, "entry_price": 8.36, "cost_krw": 300000}) + "\n"
                   + json.dumps({"kind": "order", "session": "2026-12-02", "ticker": "LBTYA", "side": "sell", "qty": 25,
                                 "order_no": "9", "success": True, "at": "2026-12-02T14:20:00+00:00"}) + "\n", encoding="utf-8")
    sh = tmp_path / "sh.jsonl"
    sh.write_text(json.dumps({"kind": "signal", "session": "2026-11-03", "ticker": "LBTYA", "close_a": 8.0}) + "\n",
                  encoding="utf-8")
    monkeypatch.setattr(T, "LEDGER", led)
    monkeypatch.setattr(T, "SHADOW", sh)
    monkeypatch.setattr(T, "_today_et", lambda: "2026-12-03")
    monkeypatch.setattr(T, "_usdkrw", lambda: 1450.0)

    class _Kis:
        @staticmethod
        def get_order_fill_us(token, order_no, ticker, at):
            return {"filled_qty": 25, "fill_price": 10.5}

    monkeypatch.setattr(T, "_kis", lambda: (_Kis, "tok"))
    import types
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(download=lambda *a, **k: []))
    assert T.cmd_reconcile() == 0
    pos = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines()][-1]
    assert pos["status"] == "CLOSED" and pos["close_reason"] == "moo_exit" and pos["fx_exit"] == 1450.0
    # 12-04: cost_krw는 전일종가(close_a) 기준 — 체결가가 아니라 close_a로 나눠야 매수 시 환율(300000/(25×8)=1500)
    assert isinstance(pos["pnl_krw"], int) and pos["fx_entry_source"] == "order_from_cost" and pos["fx_entry_used"] == 1500.0


def test_entry_fx_priority(tmp_path, monkeypatch):
    """12-04 커맨드센터: ① fill ② fx_order ③ cost_krw÷(주수×close_a) ④ 진입일 KRW=X ⑤ cost_krw÷(주수×체결가)."""
    sh = tmp_path / "sh.jsonl"
    sh.write_text("", encoding="utf-8")
    monkeypatch.setattr(T, "SHADOW", sh)
    monkeypatch.setattr(T, "_usdkrw_on", lambda d: 1340.0)
    base = {"ticker": "X", "entry_session": "2026-11-04", "qty": 24, "entry_price": 9.41, "cost_krw": 275027}
    assert T._entry_fx({**base, "fx_entry": 1350.0, "fx_order": 1338.0}) == (1350.0, "fill")
    assert T._entry_fx({**base, "fx_order": 1338.0}) == (1338.0, "order")
    fx, src = T._entry_fx({**base, "close_a": 8.56})
    assert src == "order_from_cost" and abs(fx - 275027 / (24 * 8.56)) < 1e-9          # NVTS 실측 1338.72
    assert T._entry_fx(base) == (1340.0, "entry_day_close")
    monkeypatch.setattr(T, "_usdkrw_on", lambda d: None)
    fx, src = T._entry_fx(base)
    assert src == "cost_krw_approx" and round(fx, 1) == 1217.8                           # 옛 근사(오차 −121원)


def test_fx_correct_appends_correction_without_touching_original(tmp_path, monkeypatch):
    closed = {"kind": "position", "ticker": "NVTS", "status": "CLOSED", "entry_session": "2026-11-04", "qty": 24,
              "cost_krw": 275027, "filled_qty": 0, "entry_price": 9.41, "exit_price": 8.33, "gross_ret": -0.1148,
              "fx_entry_used": 1217.8, "fx_entry_source": "cost_krw_approx", "fx_exit": 1319.28, "pnl_usd": -25.92,
              "fee_krw_est": 1347, "fx_pnl_krw": 20289, "pnl_krw": -12623}
    led = tmp_path / "led.jsonl"
    led.write_text(json.dumps(closed) + "\n", encoding="utf-8")
    sh = tmp_path / "sh.jsonl"
    sh.write_text(json.dumps({"kind": "signal", "session": "2026-11-04", "ticker": "NVTS", "close_a": 8.56}) + "\n",
                  encoding="utf-8")
    monkeypatch.setattr(T, "LEDGER", led)
    monkeypatch.setattr(T, "SHADOW", sh)
    monkeypatch.setattr(T, "_usdkrw", lambda: (_ for _ in ()).throw(AssertionError("청산 환율은 원 행 값")))
    assert T.cmd_fx_correct(dry=False) == 0
    rows = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines()]
    assert rows[0] == closed and len(rows) == 2
    c = rows[1]
    fx0 = 275027 / (24 * 8.56)
    krw_in, krw_out = 24 * 9.41 * fx0, 24 * 8.33 * 1319.28
    assert c["kind"] == "pnl_correction" and c["filled_qty"] == 24 and c["fx_entry_corrected_source"] == "order_from_cost"
    assert c["pnl_krw_original"] == -12623
    assert c["pnl_krw_corrected"] == round(krw_out - krw_in - (krw_in + krw_out) * T.FEE_ONE_WAY)
    assert T.cmd_fx_correct(dry=False) == 0                                              # 멱등
    assert len(led.read_text(encoding="utf-8").splitlines()) == 2
    assert T._positions()["NVTS"] == closed                                              # manifest 복원 행 불변
