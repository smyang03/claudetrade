# -*- coding: utf-8 -*-
"""월보 T1(12-04 커맨드센터): T1 원장엔 kind='close'가 없어 월보 T1이 늘 0이었다 + 거래소별 조회 중복(STLA 이중 계상)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import account_monthly_report as A  # noqa: E402
import us_earnings_t1_live as T  # noqa: E402


def _rows():
    return [
        # 11월 청산, 원화 필드 없음(12-02 이전) → 재계산
        {"kind": "position", "ticker": "STLA", "status": "OPEN", "entry_session": "2026-10-28", "qty": 50,
         "cost_krw": 50 * 4.5 * 1340.0, "close_a": 4.5, "filled_qty": 50, "entry_price": 4.55},
        {"kind": "order", "session": "2026-11-25", "ticker": "STLA", "side": "sell", "qty": 50, "order_no": "s1", "success": True},
        {"kind": "fill", "order_no": "s1", "ticker": "STLA", "side": "sell", "filled_qty": 50, "fill_price": 3.54},
        {"kind": "position", "ticker": "STLA", "status": "CLOSED", "entry_session": "2026-10-28", "qty": 50,
         "cost_krw": 50 * 4.5 * 1340.0, "close_a": 4.5, "filled_qty": 0, "entry_price": 4.55, "exit_price": 3.54,
         "close_reason": "moo_exit", "gross_ret": -0.222},
        # 12월 청산, 원 행 pnl_krw + 보정 행 → 보정값 우선, 원본 병기
        {"kind": "position", "ticker": "NVTS", "status": "OPEN", "entry_session": "2026-11-04", "qty": 24, "filled_qty": 24,
         "entry_price": 9.41, "cost_krw": 275027},
        {"kind": "order", "session": "2026-12-03", "ticker": "NVTS", "side": "sell", "qty": 24, "order_no": "s2", "success": True},
        {"kind": "fill", "order_no": "s2", "ticker": "NVTS", "side": "sell", "filled_qty": 24, "fill_price": 8.33},
        {"kind": "position", "ticker": "NVTS", "status": "CLOSED", "entry_session": "2026-11-04", "qty": 24, "filled_qty": 0,
         "entry_price": 9.41, "exit_price": 8.33, "close_reason": "moo_exit", "pnl_krw": -12623,
         "fx_entry_source": "cost_krw_approx"},
        {"kind": "pnl_correction", "ticker": "NVTS", "entry_session": "2026-11-04", "pnl_krw_original": -12623,
         "pnl_krw_corrected": -40002, "fx_entry_corrected_source": "order_from_cost"},
        # 미체결 종료는 청산 아님
        {"kind": "position", "ticker": "YSS", "status": "CLOSED", "entry_session": "2026-11-13", "qty": 15,
         "close_reason": "loo_unfilled"},
    ]


def test_t1_month_reads_closed_positions_not_close_kind():
    fx_days = []
    nov = A.t1_month("2026-11", _rows(), fx_on=lambda d: fx_days.append(d) or 1342.65)
    assert nov["n"] == 1 and fx_days == ["2026-11-25"]
    x = nov["items"][0]
    krw_in, krw_out = 50 * 4.55 * 1340.0, 50 * 3.54 * 1342.65
    assert x["source"] == "recomputed" and x["fx_entry_source"] == "order_from_cost"
    assert nov["pnl_krw"] == round(krw_out - krw_in - (krw_in + krw_out) * T.FEE_ONE_WAY) != 0

    dec = A.t1_month("2026-12", _rows(), fx_on=lambda d: (_ for _ in ()).throw(AssertionError("재계산 불필요")))
    assert dec["n"] == 1 and dec["pnl_krw"] == -40002 and dec["pnl_krw_original_sum"] == -12623
    assert dec["items"][0]["source"] == "pnl_correction"


def test_t1_loss_limit_counts_only_closes_since_baseline():
    fx = lambda d: 1342.65  # noqa: E731
    assert T.loss_limit_state(_rows(), 0, "", fx) == (False, 0.0, 0)                 # 빈 값 = 한도 없음
    hit, pnl, miss = T.loss_limit_state(_rows(), 30_000, "2026-12-01", fx)            # NVTS(12-03) −40,002만 셈
    assert hit and pnl == -40002 and miss == 0
    hit, pnl, _ = T.loss_limit_state(_rows(), 50_000, "2026-12-01", fx)
    assert not hit and pnl == -40002
    hit, pnl, _ = T.loss_limit_state(_rows(), 50_000, "", fx)                         # 기준일 없음 = 처음부터(STLA 포함)
    assert hit and pnl < -50_000


def test_t1_month_fx_failure_counts_missing_not_zero():
    nov = A.t1_month("2026-11", _rows(), fx_on=lambda d: None)
    assert nov["n"] == 1 and nov["missing_krw"] == 1 and nov["items"][0]["pnl_krw"] is None


def test_dedupe_us_rows_drops_cross_exchange_duplicate():
    stla = {"trad_day": "20261125", "ovrs_pdno": "STLA", "slcl_qty": "50", "pchs_avg_pric": "6113.38",
            "avg_sll_unpr": "4756.344", "ovrs_rlzt_pfls_amt": "-68456.42", "stck_sll_tlex": "604.62"}
    vrrm = {**stla, "ovrs_pdno": "VRRM", "ovrs_rlzt_pfls_amt": "-120913.576"}
    rows = A.dedupe_us_rows([stla, vrrm, dict(stla)])
    assert len(rows) == 2
    assert A.summarize_broker([], rows)["US"]["realized"] == round(-68456.42 - 120913.576)


def test_l7_lane_in_monthly_and_canary_last_closed_only(tmp_path, monkeypatch):
    # 12-04: L7 레인이 월보에서 빠져 있었다 + 캐너리 재시도로 CLOSED가 두 번(미접수 0 → 실청산) 써진 보유는 마지막만
    import json
    (tmp_path / "kr_index_inclusion_live.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"kind": "close", "ticker": "115180", "exit_session": "2026-12-10", "pnl_krw": 15000},
        {"kind": "close", "ticker": "252990", "exit_session": "2026-12-10", "pnl_krw": -2000}]), encoding="utf-8")
    (tmp_path / "kr_buyback_canary_live.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"kind": "position", "ticker": "403870", "entry_session": "2026-11-25", "status": "CLOSED", "pnl_krw": 0,
         "at": "2026-12-01T09:00:00+00:00"},
        {"kind": "position", "ticker": "403870", "entry_session": "2026-11-25", "status": "CLOSED", "pnl_krw": 26114,
         "at": "2026-12-02T00:10:03+00:00"}]), encoding="utf-8")
    monkeypatch.setattr(A, "SH", tmp_path)
    lanes = A.lane_closes("2026-12")
    assert lanes["l7"] == {"n": 2, "pnl_krw": 13000, "tickers": ["115180", "252990"]}
    assert lanes["canary"]["n"] == 1 and lanes["canary"]["pnl_krw"] == 26114


def test_reconcile_lanes_flags_mismatch_and_missing():
    lanes = {"l7": {"pnl_krw": 13000, "tickers": ["115180", "252990"]},
             "canary": {"pnl_krw": 26114, "tickers": ["403870"]},
             "t1": {"pnl_krw": -189887, "tickers": ["STLA", "VRRM"]},
             "panic": {"pnl_krw": 0, "tickers": []}}
    by_code = {"KR:115180": 14800, "KR:252990": -2100, "KR:403870": 20000,
               "US:STLA": -68456, "US:VRRM": -120914}
    rc = A.reconcile_lanes(lanes, by_code)
    assert rc["l7"]["ok"] and rc["l7"]["diff"] == 300              # 허용 3,000원 안
    assert not rc["canary"]["ok"] and rc["canary"]["diff"] == 6114  # 3,000·3% 초과 → 깃발
    assert rc["t1"]["ok"]                                            # −517, 11월 실측 차이
    assert "panic" not in rc                                         # 마감 없는 레인은 대사 생략
    rc2 = A.reconcile_lanes({"l7": {"pnl_krw": 1000, "tickers": ["999999"]}}, by_code)
    assert not rc2["l7"]["ok"] and rc2["l7"]["missing_in_broker"] == ["999999"]
