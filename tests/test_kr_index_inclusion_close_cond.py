# -*- coding: utf-8 -*-
"""L7 종가 매도 예약(조건부지정가 02, 12-03): 전날 저녁 예약 → 아침 흡수 → 15:20은 예약이 죽었을 때만 시장가."""
from __future__ import annotations

import json
import sys
from datetime import date, datetime as _dt
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import kr_index_inclusion_live as L  # noqa: E402
import live_lane_common as C  # noqa: E402


def _at(y, m, d, hh, mm):
    class _D(_dt):
        @classmethod
        def now(cls, tz=None):
            base = _dt(y, m, d, hh, mm, tzinfo=L._KST)
            return base.astimezone(tz) if tz else base.replace(tzinfo=None)
    return _D


def test_upper_limit_floor_uses_tick_of_limit_price():
    assert C.kr_upper_limit_floor(13_690) == 17_790      # 17,797 → 10원 단위
    assert C.kr_upper_limit_floor(46_900) == 60_900      # 60,970 → 100원 단위(가격대가 5만 이상으로 올라감)
    assert C.kr_upper_limit_floor(3_190) == 4_145        # 4,147 → 5원
    assert C.kr_upper_limit_floor(1_500) == 1_950
    assert C.kr_upper_limit_floor(270_000) == 351_000
    assert C.kr_upper_limit_floor(0) == 0


class _Kis:
    def __init__(self, res=None):
        self.calls = []
        self.res = res or {"success": True, "rsvn_seq": "777", "msg": "ok"}

    def place_reserved_order_kr(self, ticker, qty, price, side, token, **kw):
        self.calls.append((ticker, qty, price, side, kw))
        return self.res


def test_reserve_close_cond_row_and_guards():
    now = _dt(2026, 12, 9, 17, 0, tzinfo=C.KST)
    k = _Kis()
    rows, why = C.reserve_close_cond_rows(k, "tok", [], "000001", 3, 13_690, now=now)
    assert k.calls == [("000001", 3, 17_790, "sell", {"ord_dvsn_cd": "02"})]
    r = rows[0]
    assert r["purpose"] == "close_cond" and r["ord_dvsn_cd"] == "02" and r["target_session"] == "2026-12-10" and r["state"] == "ok"
    again, why2 = C.reserve_close_cond_rows(k, "tok", rows, "000001", 3, 13_690, now=now)
    assert again == [] and "이미" in why2 and len(k.calls) == 1
    shut, why3 = C.reserve_close_cond_rows(k, "tok", [], "000001", 3, 13_690, now=_dt(2026, 12, 9, 15, 0, tzinfo=C.KST))
    assert shut == [] and "창 밖" in why3


def test_kis_reserved_body_default_unchanged_and_cond_validated(monkeypatch):
    import kis_api
    bodies = []

    class _Resp:
        status_code = 200

        def json(self):
            return {"rt_cd": "0", "msg1": "ok", "output": {"RSVN_ORD_SEQ": "1"}}
    monkeypatch.setattr(kis_api, "IS_PAPER", False)
    monkeypatch.setattr(kis_api, "ACCOUNT_NO", "12345678-01")
    monkeypatch.setattr(kis_api, "_headers", lambda token, tr, **k: {})
    monkeypatch.setattr(kis_api, "_attach_hashkey", lambda h, b, t: None)
    monkeypatch.setattr(kis_api, "_kis_post", lambda url, headers=None, json=None, timeout=0: bodies.append(json) or _Resp())
    kis_api.place_reserved_order_kr("000001", 3, 0, "sell", "tok")
    kis_api.place_reserved_order_kr("000001", 3, 17_790, "sell", "tok", ord_dvsn_cd="02")
    assert bodies[0]["ORD_DVSN_CD"] == "01" and bodies[0]["ORD_UNPR"] == "0"
    assert bodies[1]["ORD_DVSN_CD"] == "02" and bodies[1]["ORD_UNPR"] == "17790"
    with pytest.raises(ValueError):
        kis_api.place_reserved_order_kr("000001", 3, 0, "sell", "tok", ord_dvsn_cd="02")     # 가격 없는 조건부
    with pytest.raises(ValueError):
        kis_api.place_reserved_order_kr("000001", 3, 100, "sell", "tok", ord_dvsn_cd="03")   # 다른 주문구분 금지
    assert len(bodies) == 2


def _pos(exit_session="2026-12-10", qty=3):
    return {"kind": "position", "ticker": "000001", "status": "OPEN", "round": "2026-11-18", "entry_session": "2026-11-20",
            "exit_session": exit_session, "filled_qty": qty, "entry_price": 13_000.0}


def test_resv_close_reserves_eve_of_exit_with_base_close(tmp_path, monkeypatch):
    led = tmp_path / "led.jsonl"
    led.write_text(json.dumps(_pos()) + "\n" + json.dumps({**_pos(), "ticker": "000002", "exit_session": "2026-12-11"}) + "\n",
                   encoding="utf-8")
    monkeypatch.setattr(L, "LEDGER", led)
    monkeypatch.setattr(L, "datetime", _at(2026, 12, 9, 16, 20))
    monkeypatch.setattr(L, "_last_close_before", lambda tk, target: ("2026-12-09", 13_690.0))
    k = _Kis()
    monkeypatch.setattr(L, "_kis", lambda: (k, "tok"))
    assert L.cmd_resv_close(False) == 0
    assert [c[:3] for c in k.calls] == [("000001", 3, 17_790)]              # 12-11 청산분은 아직 아님
    assert L.cmd_resv_close(False) == 0 and len(k.calls) == 1               # 멱등
    last = json.loads(led.read_text(encoding="utf-8").splitlines()[-1])
    assert last["kind"] == "resv_order" and last["purpose"] == "close_cond"


def test_resv_close_skips_when_base_close_not_eve(tmp_path, monkeypatch, capsys):
    led = tmp_path / "led.jsonl"
    led.write_text(json.dumps(_pos()) + "\n", encoding="utf-8")
    monkeypatch.setattr(L, "LEDGER", led)
    monkeypatch.setattr(L, "datetime", _at(2026, 12, 9, 16, 20))
    monkeypatch.setattr(L, "_last_close_before", lambda tk, target: ("2026-12-08", 13_690.0))   # 오늘 봉 아직 없음
    k = _Kis()
    monkeypatch.setattr(L, "_kis", lambda: (k, "tok"))
    assert L.cmd_resv_close(False) == 0 and k.calls == []
    assert "15:20 시장가가 판다" in capsys.readouterr().out


def _cond_ledger(tmp_path, monkeypatch):
    led = tmp_path / "led.jsonl"
    rows = [_pos(),
            {"kind": "resv_order", "ticker": "000001", "side": "sell", "qty": 3, "rsvn_seq": "777", "success": True, "state": "ok",
             "placed_session": "2026-12-09", "target_session": "2026-12-10", "ord_dvsn_cd": "02", "price": 17_790,
             "purpose": "close_cond", "at": "2026-12-09T07:20:00+00:00"},
            {"kind": "order", "session": "2026-12-10", "ticker": "000001", "side": "sell", "qty": 3, "order_no": "0000555",
             "success": True, "state": "ok", "msg": "resv_transmitted", "via": "resv", "rsvn_seq": "777", "at": "2026-12-09T23:45:00+00:00"}]
    led.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(L, "LEDGER", led)
    monkeypatch.setattr(L, "_today", lambda: date(2026, 12, 10))
    monkeypatch.setattr(L, "cmd_reconcile", lambda reserve=True: 0)
    monkeypatch.setattr(L, "kr_order_window", lambda kind: (True, ""))
    return led


class _FillKis:
    def __init__(self, fill=None, boom=False):
        self.fill, self.boom = fill, boom

    def get_order_fill_kr(self, token, order_no, ticker, d):
        if self.boom:
            raise RuntimeError("down")
        return self.fill


@pytest.mark.parametrize("fill,boom,expect", [
    ({"order_status": "open", "filled_qty": 0}, False, []),                            # 살아 있음 → 맡긴다
    ({"order_status": "filled", "filled_qty": 3}, False, []),
    ({"order_status": "cancelled", "filled_qty": 0}, False, [("000001", 3)]),           # 죽음 → 전량 시장가
    ({"order_status": "partial_cancelled", "filled_qty": 1}, False, [("000001", 2)]),   # 남은 수량만
    (None, False, [("000001", 3)]),                                                     # 조회에 없음
    (None, True, [("000001", 3)]),                                                      # 조회 실패 — 종가를 놓치지 않는다
])
def test_sell_trusts_live_cond_order_else_sells_remaining(tmp_path, monkeypatch, fill, boom, expect):
    _cond_ledger(tmp_path, monkeypatch)
    sold = []
    monkeypatch.setattr(L, "_kis", lambda: (_FillKis(fill, boom), "tok"))
    monkeypatch.setattr(L, "place_safely", lambda kis, tk, q, px, side, token, **k: sold.append((tk, q)) or
                        {"success": True, "order_no": "9", "msg": "ok"})
    monkeypatch.setattr(L, "_alert", lambda m: None)
    assert L.cmd_sell(False) == 0
    assert sold == expect


def test_plain_sell_order_still_blocks_resell(tmp_path, monkeypatch):
    led = _cond_ledger(tmp_path, monkeypatch)
    rows = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines()]
    rows[2].pop("via"); rows[2].pop("rsvn_seq")                                        # 일반 15:20 주문이 이미 나간 경우
    led.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    sold = []
    monkeypatch.setattr(L, "_kis", lambda: (_FillKis({"order_status": "cancelled"}), "tok"))
    monkeypatch.setattr(L, "place_safely", lambda *a, **k: sold.append(a) or {"success": True})
    assert L.cmd_sell(False) == 0 and sold == []


def _absorb_ledger(tmp_path, monkeypatch):
    led = tmp_path / "led.jsonl"
    rows = [_pos(),
            {"kind": "resv_order", "ticker": "000001", "side": "sell", "qty": 3, "rsvn_seq": "777", "success": True, "state": "ok",
             "placed_session": "2026-12-09", "target_session": "2026-12-10", "ord_dvsn_cd": "02", "price": 17_790,
             "purpose": "close_cond", "at": "2026-12-09T07:20:00+00:00"}]
    led.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(L, "LEDGER", led)
    monkeypatch.setattr(L, "_today", lambda: date(2026, 12, 10))
    return led


def test_absorb_records_order_no_before_bot_session_open(tmp_path, monkeypatch):
    led = _absorb_ledger(tmp_path, monkeypatch)
    monkeypatch.setattr(L, "_kis", lambda: (object(), "tok"))

    def fake_absorb(kis, token, rows, today):
        return [{"kind": "order", "session": today, "ticker": "000001", "side": "sell", "qty": 3, "order_no": "0000555",
                 "success": True, "state": "ok", "msg": "resv_transmitted", "via": "resv", "rsvn_seq": "777", "at": "x"}], []
    monkeypatch.setattr(L, "absorb_transmitted_resv_rows", fake_absorb)
    assert L.cmd_absorb(False, sleep=lambda s: None) == 0
    rows = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["order_no"] == "0000555"
    assert L.close_cond_order(rows, "2026-12-10", "000001")["order_no"] == "0000555"
    import risk_manager
    assert "0000555" in risk_manager.kr_index_inclusion_manifest(led)["order_nos"]     # 봇이 우리 주문으로 안다


def test_absorb_alerts_when_not_transmitted_by_deadline(tmp_path, monkeypatch):
    _absorb_ledger(tmp_path, monkeypatch)
    monkeypatch.setattr(L, "_kis", lambda: (object(), "tok"))
    monkeypatch.setattr(L, "absorb_transmitted_resv_rows", lambda kis, token, rows, today: ([], ["pending"]))
    monkeypatch.setattr(L, "datetime", _at(2026, 12, 10, 8, 49))
    sent = []
    monkeypatch.setattr(L, "_alert", sent.append)
    assert L.cmd_absorb(False, sleep=lambda s: None) == 3 and len(sent) == 1 and "000001" in sent[0]
