# -*- coding: utf-8 -*-
"""12-04 계좌 자산 대사·입출금 조정 NAV·월보 경고·수능일 표 점검 (네트워크 없음)."""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import account_monthly_report as a  # noqa: E402
import live_lane_common as llc  # noqa: E402


def _r(d, m, asset, unr=0.0, usd=1300.0, ncash=0.0, neval=0.0):
    return {"date": d, "market": m, "asset_krw": asset, "unrealized_krw": unr, "usd_krw": usd,
            "native_cash": ncash, "native_eval": neval}


HIST = [_r("2026-10-31", "KR", 1_000_000), _r("2026-10-31", "US", 1_300_000, usd=1300.0, ncash=1000.0),
        _r("2026-11-10", "KR", 1_500_000),                       # 11-10 입금 50만(US 결측 → 이월)
        _r("2026-11-30", "KR", 1_480_000, unr=-10_000), _r("2026-11-30", "US", 1_400_000, usd=1400.0, ncash=1000.0)]


def test_bridge_explains_month_with_flow_fx_and_realized():
    flows = [{"date": "2026-11-10", "amount_krw": 500_000}]
    br = a.asset_bridge(HIST, flows, "2026-11", realized_krw=-10_000)
    # 기말 2,880,000 − 기초 2,300,000 = 580,000 = 입금 500,000 + 실현 −10,000 + 평가 −10,000 + 환율 1000×100
    assert br["fx_translation_krw"] == 100_000 and br["unrealized_change_krw"] == -10_000
    assert br["residual_krw"] == 0 and br["ok"] is True
    mk = a.asset_bridge(HIST, flows, "2026-11", -10_000, {"KR": -10_000, "US": 0})["residual_by_market_ex_flow"]
    assert mk == {"KR": 500_000, "US": 0}                                     # 입금은 KR 쪽 잔차로 보인다
    assert br["return_ex_flow"] == round(80_000 / 2_300_000, 5)
    # 시간가중: 11-10 (1.5M+1.3M−0.5M)/2.3M = 1 → 11-30 2.88M/2.8M
    assert abs(br["twr"] - (2_880_000 / 2_800_000 - 1)) < 1e-4


def test_bridge_flags_unrecorded_deposit_and_stale_rows():
    br = a.asset_bridge(HIST, [], "2026-11", realized_krw=-10_000)
    assert br["residual_krw"] == 500_000 and br["ok"] is False
    stale = a.asset_bridge(HIST[:3], [], "2026-11", realized_krw=0)           # 월말 US 행 없음 → 10-31 이월
    assert "US@2026-10-31" in stale["stale"] and stale["ok"] is False
    assert a.asset_bridge(HIST[2:3], [], "2026-11", 0)["ok"] is None


def test_alert_lines_cover_recon_bridge_and_calendar():
    rep = {"reconcile": {"t1": {"ok": False, "ledger": -1, "broker": -5000, "diff": 4999, "missing_in_broker": []},
                         "l7": {"ok": True}},
           "bridge": {"ok": False, "residual_krw": 500_000, "tol_krw": 50_000, "stale": []},
           "ops_warnings": ["w"]}
    out = a.alert_lines(rep)
    assert len(out) == 3 and "t1" in out[0] and "500,000" in out[1] and out[2] == "w"
    assert a.alert_lines({"reconcile": {}, "bridge": {"ok": True}, "ops_warnings": []}) == []


def test_effective_day_uses_capture_time_vs_market_close():
    # 12-05 실측: US 07-31 행은 07-31 10:38 KST(= 07-30 21:38 ET, 장 마감 뒤) → 07-30까지 반영
    assert a.effective_day({"market": "US", "date": "2026-07-31", "captured_at": "2026-07-31T10:38:00+09:00"}) == "2026-07-30"
    # 08-29 행이 08-30 00:28 KST(= 08-29 11:28 ET, 장중) → 08-28까지만 확정
    assert a.effective_day({"market": "US", "date": "2026-08-29", "captured_at": "2026-08-30T00:28:00+09:00"}) == "2026-08-28"
    assert a.effective_day({"market": "KR", "date": "2026-11-27", "captured_at": "2026-11-27T23:59:00+09:00"}) == "2026-11-27"
    assert a.effective_day({"market": "KR", "date": "2026-11-27", "captured_at": "2026-11-27T10:00:00+09:00"}) == "2026-11-26"
    assert a.effective_day({"market": "KR", "date": "2026-11-27"}) == "2026-11-27"


def test_realized_between_windows_by_effective_day_and_converts_usd():
    kr = [{"trad_dt": "20261127", "rlzt_pfls": "1000"}, {"trad_dt": "20261130", "rlzt_pfls": "500"}]
    us = [{"trad_day": "20261130", "ovrs_rlzt_pfls_amt": "-90", "_fx": 1340.0},     # 월말 행 뒤 매도 → 제외
          {"trad_day": "20261125", "ovrs_rlzt_pfls_amt": "-10", "_fx": 1340.0}]
    got = a.realized_between(kr, us, {"KR": "2026-10-31", "US": "2026-10-30"}, {"KR": "2026-11-27", "US": "2026-11-27"})
    assert got == {"KR": 1000.0, "US": -13400.0}


def test_kr_delayed_open_gap_warns_sep_to_nov_without_this_year_entry():
    assert llc.kr_delayed_open_gap(date(2026, 10, 1)) is None               # 2026-11-19 등록됨
    assert llc.kr_delayed_open_gap(date(2027, 8, 1)) is None                # 9월 전
    assert llc.kr_delayed_open_gap(date(2027, 12, 1)) is None               # 지남
    w = llc.kr_delayed_open_gap(date(2027, 9, 1))
    assert w and "2027" in w and "KR_DELAYED_OPEN_MIN" in w
