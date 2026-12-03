# -*- coding: utf-8 -*-
"""12-04: KIS 해외 기간손익 NASD 조회가 전체 — 거래소별 행 합산은 이중 계상. 합집합 중복 제거 가드."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "research"))

import research_live_history_broker as B  # noqa: E402 — import만으로 조회가 돌지 않아야 한다


def _r(tk, pnl):
    return {"trad_day": "20260610", "ovrs_pdno": tk, "slcl_qty": "10", "pchs_avg_pric": "1000",
            "avg_sll_unpr": "900", "ovrs_rlzt_pfls_amt": str(pnl)}


def test_union_dedup_counts_nyse_once():
    nasd = [_r("AAPL", -100), _r("STLA", -50)]                 # NASD 조회가 NYSE 종목(STLA)까지 돌려준다
    out = {"KR": {"rows": [{"x": 1}]}, "US_NASD": {"rows": nasd}, "US_NYSE": {"rows": [_r("STLA", -50)]},
           "US_AMEX": {"rows": []}, "US_ALL": {"rows": list(nasd)}}
    rows = B.us_union_dedup(out)
    assert len(rows) == 2 and sum(float(r["ovrs_rlzt_pfls_amt"]) for r in rows) == -150
