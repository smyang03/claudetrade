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
