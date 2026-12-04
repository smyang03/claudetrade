# -*- coding: utf-8 -*-
"""KR 지수 정기변경 편입 실전 레인(10-30) — 배분·달력·멱등·청산 대상. 네트워크·주문 없음."""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import kr_index_inclusion_live as L  # noqa: E402
import risk_manager  # noqa: E402


def test_isolation_registered():
    assert "kr_index_inclusion" in risk_manager.ISOLATED_STRATEGY_SOURCES
    assert risk_manager.KR_INDEX_INCLUSION_SOURCE == L.SOURCE


def test_allocate_max_inclusion_then_equal_weight_top_up():
    plan = L.allocate(500_000, {"A": 10_000, "B": 20_000, "C": 400_000, "D": 1_200_000})
    # 싼 순 1주씩: A·B·C(합 43만) 포함, D 제외 → 몫 16.7만 목표: A 16주, B 8주까지(예산 안)
    assert set(plan) == {"A", "B", "C"} and plan["C"] == 1
    assert sum(q * p for q, p in ((plan["A"], 10_000), (plan["B"], 20_000), (plan["C"], 400_000))) <= 500_000
    assert plan["A"] >= 2 and plan["B"] >= 2
    assert L.allocate(500_000, {"X": 600_000}) == {}
    assert L.allocate(500_000, {}) == {}
    many = {f"T{i}": 15_000 + i * 500 for i in range(20)}          # 1주 합계 39.5만 — 20종목 모두 들어간다
    p2 = L.allocate(500_000, many)
    assert len(p2) == 20 and sum(q * many[t] for t, q in p2.items()) <= 500_000
    tight = {f"T{i}": 20_000 + i * 1_000 for i in range(20)}             # 1주 합계 59만 → 싼 17종목
    assert len(L.allocate(500_000, tight)) == 17


def test_calendar_entry_after_announce_exit_before_effective():
    assert L.entry_session(date(2026, 5, 22)) == date(2026, 5, 26)      # 05-25 휴장(대체공휴일)
    assert L.exit_session(date(2026, 6, 12)) == date(2026, 6, 11)
    assert L.entry_session(date(2026, 10, 2)) == date(2026, 10, 6)       # 10-05 휴장


def _csv(tmp_path):
    p = tmp_path / "chg.csv"
    p.write_text("index,announce_date,effective_date,ticker,name,action,source_url\n"
                 "KOSDAQ150,2026-11-20,2026-12-11,000001,가,add,u\n"
                 "KOSPI200,2026-11-20,2026-12-11,000002,나,add,u\n"
                 "KOSPI200,2026-11-20,2026-12-11,000003,다,delete,u\n", encoding="utf-8")
    return p


def test_load_rounds_adds_only_and_index_filter(tmp_path):
    p = _csv(tmp_path)
    r = L.load_rounds(p, {"KOSPI200", "KOSDAQ150"})
    assert list(r) == ["2026-11-20"] and [x["ticker"] for x in r["2026-11-20"]["adds"]] == ["000001", "000002"]
    assert [x["ticker"] for x in L.load_rounds(p, {"KOSDAQ150"})["2026-11-20"]["adds"]] == ["000001"]


def test_load_rounds_accepts_alphanumeric_codes_and_warns_on_bad_rows(tmp_path, capsys):
    p = tmp_path / "chg.csv"
    p.write_text("index,announce_date,effective_date,ticker,name,action,source_url\n"
                 "KOSDAQ150,2026-02-26,2026-03-13,0009K0,에임드바이오,add,u\n"
                 "KOSPI200,2026-02-26,2026-03-13,12345,다섯자리,add,u\n"
                 "KOSPI200,,2026-03-13,022100,발표일없음,add,u\n", encoding="utf-8")
    r = L.load_rounds(p, {"KOSPI200", "KOSDAQ150"})
    assert [x["ticker"] for x in r["2026-02-26"]["adds"]] == ["0009K0", "012345"]
    assert "발표일없음" in capsys.readouterr().out


def test_season_warning():
    assert L.season_warning(date(2026, 11, 24), {}) is not None
    assert L.season_warning(date(2026, 11, 24), {"2026-11-20": {}}) is None
    assert L.season_warning(date(2026, 10, 30), {}) is None


def test_buy_dry_plans_due_round_and_is_idempotent(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(L, "CHANGES", _csv(tmp_path))
    led = tmp_path / "led.jsonl"
    monkeypatch.setattr(L, "LEDGER", led)
    monkeypatch.setattr(L, "_today", lambda: date(2026, 11, 23))
    monkeypatch.setattr(L, "_env_gate", lambda: (True, {"round_krw": 500_000, "loss_limit": 100_000,
                                                       "indexes": {"KOSPI200", "KOSDAQ150"}, "mismatch": {}, "enabled_flag": "true"}))
    monkeypatch.setattr(L, "_prev_close", lambda t, d: {"000001": 12_000.0, "000002": 300_000.0}[t])
    assert L.cmd_buy(True) == 0
    out = capsys.readouterr().out
    assert "편입 2 · 매수 2 · 예산상 제외 0" in out and "000002 x1" in out and "청산 2026-12-10" in out
    led.write_text("".join(json.dumps({"kind": "order", "side": "buy", "round": "2026-11-20", "ticker": t, "state": "ok"}) + "\n"
                           for t in ("000001", "000002")), encoding="utf-8")
    monkeypatch.setattr(L, "_bot_has_isolation", lambda: (True, ""))
    monkeypatch.setattr(L, "kr_order_window", lambda kind: (True, ""))
    assert L.cmd_buy(False) == 0 and "이미 있음" in capsys.readouterr().out


def test_buy_rerun_fills_only_missing_tickers(tmp_path, monkeypatch, capsys):
    """11-14 — 회차 일부만 주문된 뒤 재실행하면 빠진 종목(미주문·거부)만, 처음과 같은 수량으로 낸다."""
    monkeypatch.setattr(L, "CHANGES", _csv(tmp_path))
    led = tmp_path / "led.jsonl"
    monkeypatch.setattr(L, "LEDGER", led)
    monkeypatch.setattr(L, "_today", lambda: date(2026, 11, 23))
    monkeypatch.setattr(L, "_env_gate", lambda: (True, {"round_krw": 500_000, "loss_limit": 100_000,
                                                       "indexes": {"KOSPI200", "KOSDAQ150"}, "mismatch": {}, "enabled_flag": "true"}))
    px = {"000001": 12_000.0, "000002": 300_000.0}
    monkeypatch.setattr(L, "_prev_close", lambda t, d: px[t])
    monkeypatch.setattr(L, "_bot_has_isolation", lambda: (True, ""))
    monkeypatch.setattr(L, "kr_order_window", lambda kind: (True, ""))
    full = L.allocate(500_000, px)

    class _Kis:
        @staticmethod
        def get_balance(token, market, force_refresh):
            return {}

    sent = []

    def _place(kis, t, q, price, side, token, market):
        sent.append((t, q))
        return {"success": True, "order_no": "1", "msg": "ok"}

    monkeypatch.setattr(L, "_kis", lambda: (_Kis, "tok"))
    monkeypatch.setattr(L, "safe_cash_krw", lambda bal: 10_000_000.0)
    monkeypatch.setattr(L, "place_safely", _place)
    monkeypatch.setattr(L, "order_state", lambda res: "ok")

    def _row(t, st):
        return json.dumps({"kind": "order", "side": "buy", "round": "2026-11-20", "ticker": t, "state": st}) + "\n"

    # 000001은 접수됨(보유 OPEN), 000002는 거부됨 → 000002만 다시 낸다
    led.write_text(_row("000001", "ok")
                   + json.dumps({"kind": "position", "ticker": "000001", "status": "OPEN", "round": "2026-11-20"}) + "\n"
                   + _row("000002", "rejected"), encoding="utf-8")
    assert L.cmd_buy(False) == 0
    assert sent == [("000002", full["000002"])]
    assert "재실행" in capsys.readouterr().out
    sent.clear()                                                  # 한 번 더 — 이제 전부 주문됨 → 아무것도 안 낸다
    assert L.cmd_buy(False) == 0 and sent == []
    assert "이미 있음" in capsys.readouterr().out
    led.write_text(_row("000001", "ok") + _row("000002", "unknown"), encoding="utf-8")   # unknown은 다시 내지 않는다
    assert L.cmd_buy(False) == 0 and sent == []
    led.write_text(_row("000001", "ok"), encoding="utf-8")        # 첫 주문 뒤 죽은 경우 — 주문 기록이 없는 종목을 낸다
    assert L.cmd_buy(False) == 0 and sent == [("000002", full["000002"])]


def test_buy_sends_limit_at_prev_close_plus_12pct_and_checks_cash_at_limit(tmp_path, monkeypatch):
    """12-05 — 시장가(현금 ×1.30 확인) → 전일 종가 +12% 지정가(호가 내림), 현금 확인도 지정가 기준."""
    import live_lane_common as llc
    assert llc.kr_limit_floor(12_000, 0.12) == 13_440 and llc.kr_limit_floor(300_000, 0.12) == 336_000
    assert llc.kr_limit_floor(46_900, 0.12) == 52_500                     # 52,528 → 100원 단위 내림
    assert llc.kr_limit_floor(10_000, 0.30) == llc.kr_upper_limit_floor(10_000)
    monkeypatch.setattr(L, "CHANGES", _csv(tmp_path))
    led = tmp_path / "led.jsonl"
    monkeypatch.setattr(L, "LEDGER", led)
    monkeypatch.setattr(L, "_today", lambda: date(2026, 11, 23))
    monkeypatch.setattr(L, "_env_gate", lambda: (True, {"round_krw": 500_000, "loss_limit": 100_000,
                                                       "indexes": {"KOSPI200", "KOSDAQ150"}, "mismatch": {}, "enabled_flag": "true"}))
    px = {"000001": 12_000.0, "000002": 300_000.0}
    monkeypatch.setattr(L, "_prev_close", lambda t, d: px[t])
    monkeypatch.setattr(L, "_bot_has_isolation", lambda: (True, ""))
    monkeypatch.setattr(L, "kr_order_window", lambda kind: (True, ""))
    full = L.allocate(500_000, px)

    class _Kis:
        @staticmethod
        def get_balance(token, market, force_refresh):
            return {}

    sent = []
    monkeypatch.setattr(L, "_kis", lambda: (_Kis, "tok"))
    # 현금 = 지정가 기준 필요액 합 정확히 — 예전 ×1.30 확인이면 일부를 건너뛰었을 금액
    need = sum(q * llc.kr_limit_floor(px[t], 0.12) for t, q in full.items())
    monkeypatch.setattr(L, "safe_cash_krw", lambda bal: float(need))
    monkeypatch.setattr(L, "place_safely", lambda kis, t, q, price, side, token, market: sent.append((t, q, price))
                        or {"success": True, "order_no": "1", "msg": "ok"})
    monkeypatch.setattr(L, "order_state", lambda res: "ok")
    assert L.cmd_buy(False) == 0
    assert sorted(sent) == sorted((t, q, llc.kr_limit_floor(px[t], 0.12)) for t, q in full.items())
    orders = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines() if '"kind": "order"' in x]
    assert all(o["limit_price"] == llc.kr_limit_floor(px[o["ticker"]], 0.12) for o in orders)


def test_due_sells_today_or_overdue_only():
    rows = [{"kind": "position", "ticker": "A", "status": "OPEN", "filled_qty": 3, "exit_session": "2026-12-10", "round": "r"},
            {"kind": "position", "ticker": "B", "status": "OPEN", "filled_qty": 2, "exit_session": "2026-12-11", "round": "r"},
            {"kind": "position", "ticker": "C", "status": "OPEN", "filled_qty": 0, "exit_session": "2026-12-01", "round": "r"},
            {"kind": "position", "ticker": "D", "status": "CLOSED", "filled_qty": 0, "exit_session": "2026-12-01", "round": "r"}]
    assert [p["ticker"] for p in L.due_sells(rows, date(2026, 12, 10))] == ["A"]
    assert [p["ticker"] for p in L.due_sells(rows, date(2026, 12, 14))] == ["A", "B"]


def test_close_pnl_includes_fee_and_tax():
    assert L.close_pnl(10_000, 11_000, 10) == round(10_000 - 21_000 * 10 * 0.00015 - 110_000 * 0.002)


def _clock(hh, mm):
    from datetime import datetime as _dt

    class _C(_dt):
        @classmethod
        def now(cls, tz=None):
            base = _dt(2026, 12, 10, hh, mm, tzinfo=L._KST)
            return base.astimezone(tz) if tz else base.replace(tzinfo=None)
    return _C


def _held_ledger(tmp_path, monkeypatch):
    led = tmp_path / "led.jsonl"
    led.write_text(json.dumps({"kind": "position", "ticker": "000001", "status": "OPEN", "round": "2026-11-20",
                               "entry_session": "2026-11-23", "exit_session": "2026-12-10", "filled_qty": 7,
                               "entry_price": 12000.0}) + "\n", encoding="utf-8")
    monkeypatch.setattr(L, "LEDGER", led)
    monkeypatch.setattr(L, "_today", lambda: date(2026, 12, 10))
    return led


def test_sell_failure_alerts_and_returns_nonzero(tmp_path, monkeypatch):
    # 11-24 저녁: 청산 매도 실패가 로그에만 남던 것 — 그 자리에서 알리고 종료 코드 3
    led = _held_ledger(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(L, "cmd_reconcile", lambda reserve=True: 0)
    monkeypatch.setattr(L, "kr_order_window", lambda kind: (True, ""))
    monkeypatch.setattr(L, "_kis", lambda: (object(), "tok"))
    monkeypatch.setattr(L, "place_safely", lambda *a, **k: {"success": False, "order_no": "", "msg": "매도가능수량 부족"})
    monkeypatch.setattr(L, "_alert", sent.append)
    assert L.cmd_sell(False) == 3
    assert len(sent) == 1 and "000001" in sent[0] and "rejected" in sent[0]
    assert json.loads(led.read_text(encoding="utf-8").splitlines()[-1])["state"] == "rejected"


def test_reconcile_alerts_when_broker_holds_less_than_ledger(tmp_path, monkeypatch):
    _held_ledger(tmp_path, monkeypatch)
    sent = []
    monkeypatch.setattr(L, "datetime", _clock(16, 15))
    monkeypatch.setattr(L, "kr_resv_window", lambda now=None: (False, "창 밖"))
    monkeypatch.setattr(L, "_alert", sent.append)

    class Bal:
        qty = 4

        def get_balance(self, token, market="KR", force_refresh=False):
            return {"stocks": [{"ticker": "000001", "qty": self.qty}]}
    bal = Bal()
    monkeypatch.setattr(L, "_kis", lambda: (bal, "tok"))
    assert L.cmd_reconcile() == 3 and len(sent) == 1 and "000001 원장 7주 > 브로커 4주" in sent[0]
    sent.clear(); bal.qty = 7
    monkeypatch.setattr(L, "due_sells", lambda rows, today: [])               # 보유 대조만 본다
    assert L.cmd_reconcile() == 0 and sent == []
    sent.clear(); bal.qty = 4
    assert L.cmd_reconcile(reserve=False) == 0 and sent == []                 # 매도 작업 경유 정산에서는 대조하지 않는다
