# -*- coding: utf-8 -*-
"""캐너리 비장내 취득 제외(11-27 운영자 승인) — 공개매수·증여·장외는 매수 안 함, 조회값이 없으면 통과."""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import buyback_shadow as B  # noqa: E402
import kr_buyback_canary as c  # noqa: E402

CFG = {"order_krw": 100_000.0, "max_open": 2, "loss_limit": 50_000.0}


@pytest.mark.parametrize("text,want", [
    ("장내매수", "market"), ("코스닥시장을 통한 장내 직접취득", "market"), ("유가증권시장을 통한 직접 취득", "market"),
    ("코스닥시장내 직접 매수 (직접 취득)", "market"), ("증권시장에서의 취득", "market"), ("장내 및 장외 취득", "market"),
    ("공개매수", "tender"), ("최대주주 무상증여", "gift"), ("증여", "gift"), ("장외직접매수", "offmarket"),
    ("장외취득", "offmarket"), ("시간외대량매매", "offmarket"), ("", "unknown"), (None, "unknown"), ("-", "unknown"),
    ("기타", "unknown"),
])
def test_kr_aq_method(text, want):
    assert B.kr_aq_method(text) == want


def _sig(code, meth=None, mth=None, dvol=9e9):
    s = {"key": f"KR|{code}", "stock_code": code, "corp_name": code, "close_D": 10_000, "dvol20_D": dvol,
         "entry_date": "2026-11-28", "rule": "Y1", "qualifies": True, "rcept_no": "r" + code, "ratio": 0.015}
    if meth is not None:
        s.update(aq_method=meth, aq_mth=mth)
    return s


def test_non_market_skipped_before_using_a_slot():
    """슬롯을 쓰기 전에 거른다 — 공개매수 건이 거래대금 1위여도 장내 건이 슬롯을 받는다."""
    sigs = [_sig("TND", "tender", "공개매수", dvol=9e9), _sig("GFT", "gift", "증여", dvol=8e9),
            _sig("OFF", "offmarket", "장외취득", dvol=7e9), _sig("MKT", "market", "장내매수", dvol=1e9)]
    plans, notes = c.plan_buys(sigs, {**CFG, "max_open": 1}, open_pos={}, held=set(), cash=1_000_000, realized=0)
    assert [p["ticker"] for p in plans] == ["MKT"]
    assert sum("비장내 취득" in n for n in notes) == 3 and not any("슬롯 가득" in n for n in notes)
    rows = c.skip_rows(notes, {s["stock_code"] for s in sigs}, "2026-11-28")
    assert {r["ticker"] for r in rows} == {"TND", "GFT", "OFF"}                 # 수율 점검이 '계약대로 건너뜀'으로 본다


def test_missing_or_unknown_method_passes():
    """11-27 이전 쉐도우 행에는 aq_method가 없다 — 신호를 잃지 않게 통과시킨다."""
    plans, _ = c.plan_buys([_sig("OLD"), _sig("UNK", "unknown", "")], CFG, {}, set(), 1_000_000, 0)
    assert {p["ticker"] for p in plans} == {"OLD", "UNK"}


def test_transient_skips_do_not_mark_handled():
    """12-01: 11-25 01:10 재부팅 보충 실행의 late_run이 08:40 정상 실행을 막았다 — 일시 사유는 처리 완료가 아니다."""
    s = "2026-11-25"
    rows = [{"kind": "skip", "session": s, "ticker": "030000", "reason": "late_run", "detail": "주문 창 밖(01:10)"},
            {"kind": "skip", "session": s, "ticker": "111111", "reason": "주문가능현금 부족(240,000 < 520,000)"},
            {"kind": "skip", "session": s, "ticker": "222222", "reason": "슬롯 가득"},
            {"kind": "skip", "session": s, "ticker": "333333", "reason": "이미 보유"},
            {"kind": "skip", "session": s, "ticker": "444444", "reason": "비장내 취득(tender: 공개매수)"},
            {"kind": "skip", "session": s, "ticker": "555555", "reason": "1주(450,000원)가 건당 한도 초과"},
            {"kind": "order", "session": s, "ticker": "666666", "side": "buy", "state": "ok", "order_no": "1"}]
    assert c.handled_tickers(rows, s) == {"333333", "444444", "555555", "666666"}


def test_cash_skip_alerts_once_per_ticker_per_day(tmp_path, monkeypatch):
    sent = []
    led, sh = tmp_path / "live.jsonl", tmp_path / "shadow.jsonl"
    sig = {"key": "KR|r1", "stock_code": "030000", "corp_name": "제일기획", "close_D": 18920, "dvol20_D": 7e9,
           "entry_date": "2026-11-25", "rule": "Y1", "qualifies": True, "rcept_no": "r1", "ratio": 0.012}
    sh.write_text(json.dumps(sig, ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(c, "LEDGER", led); monkeypatch.setattr(c, "SHADOW", sh)
    monkeypatch.setattr(c, "_today_kst", lambda: date(2026, 11, 25))
    monkeypatch.setattr(c, "_buy_gates", lambda dry: (None, {"order_krw": 400000.0, "max_open": 4, "loss_limit": 200000.0}))
    monkeypatch.setattr(c, "_settle_resv_buys", lambda rows, kis, token, morning: ([], []))
    monkeypatch.setattr(c, "notify", lambda text, tag="lane": sent.append(text) or True)

    class K:
        def get_balance(self, token, **kw):
            return {"stocks": [], "orderable_cash": 50000, "d1_settlement_krw": 50000, "d2_settlement_krw": 50000}
    monkeypatch.setattr(c, "_kis", lambda: (K(), "tok"))
    monkeypatch.setattr(c, "kr_order_window", lambda name: (True, ""))
    assert c.cmd_buy(False) == 0
    assert len(sent) == 1 and "030000" in sent[0]
    assert c.cmd_buy(False) == 0                                   # 08:50 — 다시 판단하되(처리 완료 아님) 알림은 한 번만
    assert len(sent) == 1
    skips = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines() if '"skip"' in x]
    assert len(skips) == 2 and all(r["reason"].startswith("주문가능현금 부족") for r in skips)
