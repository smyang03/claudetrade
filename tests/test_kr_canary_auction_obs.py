# -*- coding: utf-8 -*-
"""12-05 캐너리 시가 동시호가 관측(관측 전용, 주문 로직 불변) — 대상 선정·재시도 1회·fail-open·중복 방지."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import kr_buyback_canary as c  # noqa: E402

LED = [
    {"kind": "position", "ticker": "093520", "rule": "L1_lowliq"},
    {"kind": "position", "ticker": "005490", "rule": "Y1"},
    {"kind": "order", "order_no": "1", "session": "2026-12-07", "ticker": "093520", "side": "buy"},
    {"kind": "fill", "order_no": "1", "ticker": "093520", "side": "buy", "filled_qty": 18, "fill_price": 22200.0},
    {"kind": "order", "order_no": "2", "session": "2026-12-04", "ticker": "005490", "side": "buy"},   # 오늘 아님
    {"kind": "fill", "order_no": "2", "ticker": "005490", "side": "buy", "filled_qty": 1, "fill_price": 265000.0},
]
SH = [{"qualifies": True, "backfill": False, "entry_date": "2026-12-07", "stock_code": "347770", "rule": "L1_lowliq"},
      {"qualifies": False, "entry_date": "2026-12-07", "stock_code": "111111"}]


def test_targets_today_live_fills_and_shadow_entries_with_share():
    calls = []

    def fetch(tk):
        calls.append(tk)
        return {"vol": 3600.0, "open": 22200.0}

    out = c.auction_obs_rows("2026-12-07", LED, SH, set(), fetch)
    assert [(r["source"], r["ticker"], r["rule"]) for r in out] == [("live", "093520", "L1_lowliq"),
                                                                       ("shadow", "347770", "L1_lowliq")]
    assert out[0]["my_share_of_bar0900"] == 18 / 3600 and out[0]["bar0900_value_krw"] == round(3600 * 22200)
    assert out[1]["my_share_of_bar0900"] is None and "상한" in out[0]["definition"]
    assert calls == ["093520", "347770"]


def test_retry_once_then_null_and_no_duplicates():
    n = {"k": 0}

    def flaky(tk):
        n["k"] += 1
        raise RuntimeError("500")

    done = set()
    out = c.auction_obs_rows("2026-12-07", LED, [], done, flaky)
    assert n["k"] == 2 and out[0]["bar0900_vol"] is None and out[0]["my_share_of_bar0900"] is None
    assert c.auction_obs_rows("2026-12-07", LED, [], done, flaky) == []          # 같은 날 재실행 → 중복 기록 없음
