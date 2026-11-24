# -*- coding: utf-8 -*-
"""자사주 캐너리 11-24 보강 — 접수 불명 재시도·미접수 포지션 닫기·저녁 예약 매수. 가짜 kis, 네트워크·주문 없음."""
from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import kr_buyback_canary as c  # noqa: E402
import live_lane_common as L  # noqa: E402

CFG = {"order_krw": 400_000.0, "max_open": 4, "loss_limit": 200_000.0}
OK = {"success": True, "order_no": "0001", "msg": "주문 전송 완료"}
UNK = json.JSONDecodeError("Expecting value", "", 0)


class FakeKis:
    def __init__(self, place=(), truths=(), resv_rows=(), fills=None):
        self.place_results, self.truths, self.resv_rows = list(place), list(truths), list(resv_rows)
        self.fills = fills or {}
        self.placed, self.reserved, self.inquired, self.cancelled = [], [], [], []

    def place_order(self, ticker, qty, price, side, token, **kw):
        self.placed.append((ticker, qty, side))
        r = self.place_results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def find_kr_order_truth_by_session(self, token, *, ticker, side, session, qty=0):
        r = self.truths.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def get_balance(self, token, market="KR", force_refresh=False):
        return {"stocks": [], "orderable_cash": 5_000_000}

    def place_reserved_order_kr(self, ticker, qty, price, side, token):
        self.reserved.append((ticker, qty, side))
        return {"success": True, "rsvn_seq": "777", "msg": "예약주문이 접수되었습니다."}

    def inquire_reserved_orders_kr(self, token, a, b, *, ticker="", side=""):
        self.inquired.append((ticker, side))
        return [r for r in self.resv_rows if r.get("pdno") == ticker]

    def cancel_reserved_order_kr(self, token, seq, orgno, dt):
        self.cancelled.append(seq)
        return {"success": True}

    def get_order_fill_kr(self, token, order_no, ticker, session):
        return self.fills.get(order_no)


def _sig(code, close, dvol, day, rule="L1_lowliq"):
    return {"key": f"KR|{code}", "stock_code": code, "corp_name": code, "close_D": close, "dvol20_D": dvol,
            "entry_date": day, "rule": rule, "qualifies": True, "rcept_no": "r" + code, "ratio": 0.01}


def _write(p: Path, rows):
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _rows(p: Path):
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


def _recheck(kis, **kw):
    return L.place_buy_with_recheck(kis, "tok", "234340", 23, session="2026-11-24", sleep=lambda s: None,
                                    window_ok=kw.pop("window_ok", lambda: (True, "")), **kw)


# ------------------------------------------------------------------ 접수 불명 재시도
def test_recheck_ok_first_places_once_without_query():
    kis = FakeKis(place=[OK])
    assert _recheck(kis)["order_no"] == "0001" and len(kis.placed) == 1


def test_recheck_unknown_then_found_at_broker_recovers_without_second_order():
    kis = FakeKis(place=[UNK], truths=[None, {"order_no": "0099"}])
    res = _recheck(kis)
    assert res["success"] is True and res["order_no"] == "0099" and len(kis.placed) == 1
    assert "recovered_after_unknown" in res["msg"]


def test_recheck_unknown_and_absent_twice_resubmits_once():
    kis = FakeKis(place=[UNK, OK], truths=[None, None])
    res = _recheck(kis)
    assert res["success"] is True and res["retried"] and len(kis.placed) == 2
    kis = FakeKis(place=[UNK, UNK], truths=[None, None])            # 재시도도 불명이면 unknown 그대로, 세 번째는 없다
    res = _recheck(kis)
    assert L.order_state(res) == "unknown" and len(kis.placed) == 2


def test_recheck_query_failure_or_closed_window_never_resubmits():
    kis = FakeKis(place=[UNK], truths=[RuntimeError("조회 실패")])
    res = _recheck(kis)
    assert L.order_state(res) == "unknown" and len(kis.placed) == 1 and "recheck_failed" in res["msg"]
    kis = FakeKis(place=[UNK], truths=[None, None])
    res = _recheck(kis, window_ok=lambda: (False, "주문 창 밖"))
    assert L.order_state(res) == "unknown" and len(kis.placed) == 1 and "retry_skipped" in res["msg"]


# ------------------------------------------------------------------ 미접수 확정 포지션 닫기 (11-24 실제 원장 모양)
def test_unsubmitted_unknown_buy_position_is_closed_and_frees_slot():
    rows = [{"kind": "order", "session": "2026-11-24", "ticker": "234340", "side": "buy", "qty": 23, "order_no": "",
             "success": None, "state": "unknown", "at": "t1"},
            {"kind": "position", "ticker": "234340", "status": "OPEN", "entry_session": "2026-11-24", "qty": 23,
             "order_state": "unknown"},
            {"kind": "position", "ticker": "223250", "status": "OPEN", "entry_session": "2026-11-20", "filled_qty": 31},
            {"kind": "order_resolved", "ref_at": "t1", "ticker": "234340", "side": "buy", "session": "2026-11-24",
             "result": "not_found"}]
    out = c.close_unsubmitted_rows(rows)
    assert [(r["ticker"], r["status"], r["close_reason"], r["pnl_krw"]) for r in out] == [("234340", "CLOSED", "not_submitted", 0)]
    assert c.close_unsubmitted_rows(rows + out) == []                 # 멱등
    accepted = rows + [{"kind": "order", "session": "2026-11-24", "ticker": "234340", "side": "buy", "success": True,
                        "order_no": "5"}]
    assert c.close_unsubmitted_rows(accepted) == []                   # 같은 세션에 접수된 매수가 있으면 닫지 않는다


# ------------------------------------------------------------------ 예약 매수
def test_resv_buy_action_table():
    am, pm = datetime(2026, 11, 25, 8, 40, tzinfo=L.KST), datetime(2026, 11, 25, 16, 10, tzinfo=L.KST)
    t = "2026-11-25"
    assert L.resv_buy_action("transmitted", t, am, morning=True) == "order"
    assert L.resv_buy_action("rejected", t, am, morning=True) == "fallback"
    assert L.resv_buy_action("cancelled", t, pm, morning=False) == "close"
    assert L.resv_buy_action("pending", t, am, morning=True) == "wait"      # 장전 미처리 — 일반 매수 안 냄(이중 매수 방지)
    assert L.resv_buy_action("missing", t, am, morning=True) == "wait"
    assert L.resv_buy_action("pending", t, pm, morning=False) == "close"
    assert L.resv_buy_action("missing", "2026-11-24", am, morning=True) == "close"
    # 지난 세션의 거부·취소는 다음 날 아침에 대체 매수하지 않는다(하루 늦은 진입 금지)
    assert L.resv_buy_action("rejected", "2026-11-24", am, morning=True) == "close"
    assert L.resv_buy_action("cancelled", "2026-11-24", am, morning=True) == "close"


def test_resv_buy_rows_are_invisible_to_sell_reservation_helpers():
    rows = [{"kind": "resv_buy", "ticker": "A", "side": "buy", "qty": 3, "state": "ok", "target_session": "2026-11-25", "at": "r1"}]
    assert L.live_resv_rows(rows) == [] and L.resv_rows_to_absorb(rows, "2026-11-25") == []
    assert L.orphan_resv_candidates(rows, "2026-11-24", {}) == []           # 보유 전이라고 고아로 취소되면 안 된다
    assert [r["ticker"] for r in L.live_resv_buys(rows, "2026-11-25")] == ["A"]
    assert L.live_resv_buys(rows, "2026-11-24") == []                       # 전송일 전에는 조회 대상 아님
    done = rows + [{"kind": "order", "session": "2026-11-25", "ticker": "A", "side": "buy", "resv_at": "r1", "order_no": "9",
                    "success": True}]
    assert L.live_resv_buys(done) == []


def _setup(tmp_path, monkeypatch, ledger_rows, shadow_rows, kis, today):
    led, sh = tmp_path / "led.jsonl", tmp_path / "shadow.jsonl"
    _write(led, ledger_rows); _write(sh, shadow_rows)
    monkeypatch.setattr(c, "LEDGER", led)
    monkeypatch.setattr(c, "SHADOW", sh)
    monkeypatch.setattr(c, "_buy_gates", lambda dry: (None, CFG))
    monkeypatch.setattr(c, "_kis", lambda: (kis, "tok"))
    monkeypatch.setattr(c, "_today_kst", lambda: today)
    monkeypatch.setattr(c, "kr_order_window", lambda kind, now=None: (True, ""))
    monkeypatch.setattr(c, "_reserve_and_overdue", lambda *a, **k: 0)
    monkeypatch.setattr(c, "_official_open", lambda t, d: float("nan"))
    return led


def test_reserve_buy_writes_resv_and_protective_position_and_is_idempotent(tmp_path, monkeypatch):
    kis = FakeKis()
    led = _setup(tmp_path, monkeypatch, [], [_sig("234340", 17000, 9e8, "2026-11-25")], kis, date(2026, 11, 24))
    monkeypatch.setattr(c, "kr_resv_window", lambda now=None: (True, ""))
    monkeypatch.setattr(c, "resv_target_session", lambda now=None: date(2026, 11, 25))
    assert c.cmd_reserve_buy(False) == 0
    rows = _rows(led)
    assert [(r["kind"], r.get("state") or r.get("status")) for r in rows] == [("resv_buy", "ok"), ("position", "OPEN")]
    assert rows[0]["target_session"] == "2026-11-25" and rows[0]["rsvn_seq"] == "777" and rows[0]["qty"] == 23
    assert rows[1]["entry_session"] == "2026-11-25" and rows[1]["source"] == c.SOURCE and not rows[1].get("filled_qty")
    assert kis.reserved == [("234340", 23, "buy")]
    assert c.cmd_reserve_buy(False) == 0 and len(kis.reserved) == 1 and len(_rows(led)) == 2     # 재실행해도 한 번만
    assert c.due_exits(c._positions(_rows(led)), date(2026, 12, 5)) == []                        # 체결 전에는 만기 매도 대상 아님


def test_reserve_buy_outside_window_does_nothing(tmp_path, monkeypatch):
    kis = FakeKis()
    led = _setup(tmp_path, monkeypatch, [], [_sig("234340", 17000, 9e8, "2026-11-25")], kis, date(2026, 11, 24))
    monkeypatch.setattr(c, "kr_resv_window", lambda now=None: (False, "예약주문 창 밖"))
    assert c.cmd_reserve_buy(False) == 0 and kis.reserved == [] and _rows(led) == []


def test_handled_tickers_ignores_reservation_voided_as_not_submitted():
    # 11-24 HPSP: hashkey 단계 실패로 미전송된 예약(unknown)이 처리분으로 남아 재예약·아침 매수를 막았다
    rows = [{"kind": "resv_buy", "ticker": "403870", "state": "unknown", "target_session": "2026-11-25", "at": "u1"}]
    assert c.handled_tickers(rows, "2026-11-25") == {"403870"}
    void = rows + [{"kind": "resv_buy_resolved", "ref_at": "u1", "ticker": "403870", "result": "not_submitted"}]
    assert c.handled_tickers(void, "2026-11-25") == set()
    other = rows + [{"kind": "resv_buy_resolved", "ref_at": "u1", "ticker": "403870", "result": "missing"}]
    assert c.handled_tickers(other, "2026-11-25") == {"403870"}       # 다른 종결 사유는 그대로 처리분


def _resv_ledger(state="ok"):
    return [{"kind": "resv_buy", "ticker": "234340", "side": "buy", "qty": 23, "rsvn_seq": "777", "success": True, "state": state,
             "placed_session": "2026-11-24", "target_session": "2026-11-25", "at": "r1"},
            {"kind": "position", "ticker": "234340", "name": "헥토", "status": "OPEN", "entry_session": "2026-11-25", "qty": 23,
             "cost_krw": 391000, "rule": "L1_lowliq", "rcept_no": "r", "source": c.SOURCE, "order_state": "resv_ok"}]


def test_morning_buy_records_transmitted_reservation_and_buys_only_the_new_signal(tmp_path, monkeypatch):
    kis = FakeKis(place=[OK], resv_rows=[{"pdno": "234340", "rsvn_ord_seq": "777", "odno": "0000555500"}])
    shadow = [_sig("234340", 17000, 9e8, "2026-11-25"), _sig("111111", 10000, 8e8, "2026-11-25")]
    led = _setup(tmp_path, monkeypatch, _resv_ledger(), shadow, kis, date(2026, 11, 25))
    assert c.cmd_buy(False) == 0
    new = _rows(led)[2:]
    assert kis.inquired == [("234340", "buy")]                               # 매수 방향으로 조회
    assert kis.placed == [("111111", 40, "buy")]                             # 예약 전송분은 다시 내지 않는다
    o = [r for r in new if r["kind"] == "order"]
    assert [(r["ticker"], r["order_no"], r.get("via")) for r in o] == [("234340", "0000555500", "resv"), ("111111", "0001", None)]
    assert o[0]["resv_at"] == "r1" and o[0]["session"] == "2026-11-25"
    assert c.cmd_buy(False) == 0 and len(kis.placed) == 1                     # 재실행 멱등


def test_morning_buy_falls_back_when_reservation_rejected(tmp_path, monkeypatch):
    kis = FakeKis(place=[OK], resv_rows=[{"pdno": "234340", "rsvn_ord_seq": "777", "rjct_rson2": "증거금 부족"}])
    today = c.datetime.now(c.KST).date()          # 대체 매수는 진입일 당일에만 — resv_buy_action은 실제 시계를 본다
    ledger = _resv_ledger()
    ledger[0]["target_session"] = ledger[1]["entry_session"] = today.isoformat()
    led = _setup(tmp_path, monkeypatch, ledger, [_sig("234340", 17000, 9e8, today.isoformat())], kis, today)
    assert c.cmd_buy(False) == 0
    new = _rows(led)[2:]
    assert kis.placed == [("234340", 23, "buy")]
    assert [r["kind"] for r in new] == ["resv_buy_resolved", "order", "position"]
    assert new[0]["result"] == "rejected" and new[1]["order_no"] == "0001" and new[2]["status"] == "OPEN"


def test_morning_buy_places_nothing_when_reservation_query_fails(tmp_path, monkeypatch):
    kis = FakeKis()
    kis.inquire_reserved_orders_kr = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("조회 실패"))
    led = _setup(tmp_path, monkeypatch, _resv_ledger(), [_sig("234340", 17000, 9e8, "2026-11-25")], kis, date(2026, 11, 25))
    assert c.cmd_buy(False) == 0
    assert kis.placed == [] and len(_rows(led)) == 2                          # 예약이 살아 있을 수 있다 — 일반 매수 안 냄


def test_reconcile_absorbs_transmitted_reservation_when_morning_run_missed(tmp_path, monkeypatch):
    kis = FakeKis(resv_rows=[{"pdno": "234340", "rsvn_ord_seq": "777", "odno": "0000555500"}],
                  fills={"0000555500": {"filled_qty": 23, "fill_price": 17800.0}})
    led = _setup(tmp_path, monkeypatch, _resv_ledger(), [], kis, date(2026, 11, 25))
    assert c.cmd_reconcile() == 0
    pos = c._positions(_rows(led))["234340"]
    assert pos["status"] == "OPEN" and pos["filled_qty"] == 23 and pos["entry_price"] == 17800.0
    assert kis.placed == []


def test_reconcile_closes_position_when_reservation_rejected_after_open(tmp_path, monkeypatch):
    kis = FakeKis(resv_rows=[{"pdno": "234340", "rsvn_ord_seq": "777", "rjct_rson2": "증거금 부족"}])
    led = _setup(tmp_path, monkeypatch, _resv_ledger(), [], kis, date(2026, 11, 25))
    monkeypatch.setattr(c, "kr_order_window", lambda kind, now=None: (False, "주문 창 밖"))   # 16:10 정산 — 대체 매수 창 지남
    assert c.cmd_reconcile() == 0
    rows = _rows(led)
    pos = c._positions(rows)["234340"]
    assert pos["status"] == "CLOSED" and pos["close_reason"] == "resv_rejected" and pos["pnl_krw"] == 0
    rej = [r for r in rows if r["kind"] == "order"][-1]
    assert rej["success"] is False and "증거금 부족" in rej["msg"]            # 수율 점검(lane_yield)이 '매수 거부'로 잡는다
    assert kis.placed == [] and L.live_resv_buys(rows) == []


def test_reconcile_never_places_a_buy_even_inside_open_auction(tmp_path, monkeypatch):
    """08:40 buy와 08:42 sell(→정산)이 PC 기상 직후 함께 뜨면 둘 다 대체 매수를 낼 수 있다 — 매수는 buy 작업만."""
    kis = FakeKis(place=[OK], resv_rows=[{"pdno": "234340", "rsvn_ord_seq": "777", "rjct_rson2": "증거금 부족"}])
    led = _setup(tmp_path, monkeypatch, _resv_ledger(), [], kis, date(2026, 11, 25))   # kr_order_window → 창 안
    assert c.cmd_reconcile() == 0
    assert kis.placed == [] and len(_rows(led)) == 2                           # 그대로 둔다 — buy 작업이 대체 매수


def _past_resv():
    """전송일이 실제 시계로도 지난 예약(resv_buy_action은 실제 시각을 본다) — 예약번호 없는 unknown."""
    rows = json.loads(json.dumps(_resv_ledger("unknown")).replace("2026-11-25", "2026-11-20").replace("2026-11-24", "2026-11-19"))
    rows[0]["rsvn_seq"] = ""
    return rows


def test_missing_reservation_is_not_closed_when_broker_has_the_buy_order(tmp_path, monkeypatch):
    kis = FakeKis(resv_rows=[], truths=[{"order_no": "0000777700"}], fills={"0000777700": {"filled_qty": 23, "fill_price": 17800.0}})
    led = _setup(tmp_path, monkeypatch, _past_resv(), [], kis, date(2026, 11, 23))   # 전송일(11-20) 다음 세션
    monkeypatch.setattr(c, "kr_order_window", lambda kind, now=None: (False, "주문 창 밖"))
    assert c.cmd_reconcile() == 0
    pos = c._positions(_rows(led))["234340"]
    assert pos["status"] == "OPEN" and pos["filled_qty"] == 23                 # 닫지 않고 체결로 흡수
    kis = FakeKis(resv_rows=[], truths=[RuntimeError("조회 실패")])
    led = _setup(tmp_path, monkeypatch, _past_resv(), [], kis, date(2026, 11, 23))
    monkeypatch.setattr(c, "kr_order_window", lambda kind, now=None: (False, "주문 창 밖"))
    assert c.cmd_reconcile() == 0 and len(_rows(led)) == 2                     # 조회 실패 → 판정 보류
    kis = FakeKis(resv_rows=[], truths=[None])
    led = _setup(tmp_path, monkeypatch, _past_resv(), [], kis, date(2026, 11, 23))
    monkeypatch.setattr(c, "kr_order_window", lambda kind, now=None: (False, "주문 창 밖"))
    assert c.cmd_reconcile() == 0
    assert c._positions(_rows(led))["234340"]["close_reason"] == "resv_missing"
