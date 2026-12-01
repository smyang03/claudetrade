# -*- coding: utf-8 -*-
"""봇 KR 주문가능현금 판정 — 결제 기준(D+1·D+2) 최솟값(12-01). 11-26 실측: 예수금 607,521 vs D+2 247,508."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import trading_bot  # noqa: E402
import daily_ops_report as R  # noqa: E402


def _bot(summary):
    bot = trading_bot.TradingBot.__new__(trading_bot.TradingBot)
    bot._broker_state = {}
    bot._broker_truth_market_snapshot = lambda market, force=False, ttl_sec=60: {
        "missing": False, "stale": False, "error": "", "account_summary": summary}
    return bot


def test_kr_uses_settlement_minimum():
    info = _bot({"cash": 607521.0, "orderable_cash": 607521.0, "d1_settlement_krw": 247508.0,
                 "d2_settlement_krw": 247508.0})._broker_orderable_cash_info_krw("KR")
    assert info["amount_krw"] == 247508.0


def test_kr_zero_settlement_blocks_instead_of_falling_back():
    info = _bot({"cash": 300000.0, "orderable_cash": 300000.0, "d1_settlement_krw": 0.0,
                 "d2_settlement_krw": 0.0})._broker_orderable_cash_info_krw("KR")
    assert info["amount_krw"] == 0.0


def test_kr_without_settlement_fields_keeps_old_behavior():
    info = _bot({"cash": 300000.0, "orderable_cash": 250000.0})._broker_orderable_cash_info_krw("KR")
    assert info["amount_krw"] == 250000.0


def test_ops_report_shows_settled_cash():
    assert R.kr_settled_cash({"cash": 607521, "orderable_cash": 607521, "d1_settlement_krw": 247508,
                              "d2_settlement_krw": 247508}) == 247508
    assert R.kr_settled_cash({"cash": 100000}) == 100000
    assert R.kr_settled_cash({}) == 0.0
