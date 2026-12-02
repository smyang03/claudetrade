# -*- coding: utf-8 -*-
"""레인 중단·확대 조건 진행도(10-30) — 판정 시점 감지·벤치 실패 처리·조회 전용."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import lane_conditions as lc  # noqa: E402


def _t1_rows(n_fill, slip, n_exit=0, ret=0.0):
    rows = []
    for i in range(n_fill):
        rows.append({"kind": "fill", "side": "buy", "ticker": f"T{i}", "slip_bp_vs_open": slip})
    for i in range(n_exit):
        d0, d1 = f"2026-01-{(i % 28) + 1:02d}", f"2026-02-{(i % 28) + 1:02d}"
        rows.append({"kind": "position", "ticker": f"X{i}", "entry_session": d0, "status": "OPEN", "entry_price": 10.0})
        rows.append({"kind": "order", "side": "sell", "success": True, "ticker": f"X{i}", "session": d1})
        rows.append({"kind": "position", "ticker": f"X{i}", "entry_session": d0, "status": "CLOSED",
                     "close_reason": "moo_exit", "entry_price": 10.0, "exit_price": 10.0 * (1 + ret)})
    return rows


def test_t1_slip_not_reached_before_20_fills():
    c1, c2 = lc.t1_conditions(_t1_rows(19, 50.0), bench=lambda a, b: 0.0)
    assert not c1["reached"] and c1["verdict"] is None and c1["n"] == 19


def test_t1_slip_halt_reached_at_20():
    c1, _ = lc.t1_conditions(_t1_rows(20, 25.0), bench=lambda a, b: 0.0)
    assert c1["reached"] and c1["verdict"] == "중단 조건 도달"
    c1, _ = lc.t1_conditions(_t1_rows(20, 10.0), bench=lambda a, b: 0.0)
    assert c1["reached"] and c1["verdict"] == "통과"


def test_t1_exit_net_vs_bench_with_cost():
    # 수익 +1% − 비용 0.5% − IWM 0.2% = +0.3% → 확대 조건
    _, c2 = lc.t1_conditions(_t1_rows(0, 0, n_exit=50, ret=0.01), bench=lambda a, b: 0.002)
    assert c2["reached"] and c2["verdict"] == "확대 조건 도달" and abs(c2["value"] - 0.3) < 1e-9
    # 수익 +0.6% − 0.5% − 0.2% < 0 → 중단
    _, c2 = lc.t1_conditions(_t1_rows(0, 0, n_exit=50, ret=0.006), bench=lambda a, b: 0.002)
    assert c2["verdict"] == "중단 조건 도달"


def test_t1_bench_failure_is_not_silent():
    _, c2 = lc.t1_conditions(_t1_rows(0, 0, n_exit=50, ret=0.05), bench=lambda a, b: None)
    assert c2["n"] == 50 and c2["verdict"] == "벤치 산출 실패" and "벤치 산출 실패 50" in c2["line"]


def _panic_shadow(n, net, ticker="229200", mode="live"):
    return [{"kind": "trade", "mode": mode, "ticker": ticker, "status": "CLOSED", "net_pct": net,
             "session_date": f"2026-11-{i + 1:02d}"} for i in range(n)]


def _sessions(night_pct, days=30, signal_extra=None):
    """11-01부터 days 세션. 각 밤 지수 수익 = night_pct(%), signal_extra{날짜: %}로 특정 밤만 덮어쓴다."""
    rows, level = [], 1000.0
    for i in range(days):
        d = f"2026-11-{i + 1:02d}"
        rows.append({"kind": "session", "session_date": d, "index_open": level, "index_close": level})  # 낮 수익 0
        level *= 1 + (signal_extra or {}).get(d, night_pct) / 100                                    # 이 밤 수익
    return rows


def test_panic_forward_20_reject_grade():
    """20사건 평균 −1% < −0.248% 이고 신호 밤 지수가 무조건 밤보다 나쁨 → 기각 등급."""
    sig = {f"2026-11-{i + 1:02d}": -1.0 for i in range(20)}
    rows = _panic_shadow(20, -1.0) + _sessions(0.2, days=30, signal_extra=sig)
    (c,) = lc.panic_conditions(rows)
    assert c["reached"] and c["grade"] == "기각" and c["value"] == -1.0 and c["excess"] < 0
    assert "판정 등급 기각" in c["verdict"] and "20/20사건" in c["line"]


def test_panic_grade_table():
    assert lc.panic_grade(19, -5.0, -1.0, None) is None
    assert lc.panic_grade(20, -0.3, -0.1, None) == "기각"
    assert lc.panic_grade(20, -0.3, 0.1, None) == "보류"          # 평균 나쁘지만 시장 대비 플러스
    assert lc.panic_grade(20, -0.1, -0.1, None) == "보류"         # 기각선 위
    assert lc.panic_grade(20, 0.1, -0.1, None) == "보류"          # 부호 엇갈림
    assert lc.panic_grade(20, 0.1, 0.1, 5.0) == "후보"             # 60 미만이면 t 커도 확정 아님
    assert lc.panic_grade(40, -0.1, -0.1, None) == "기각"         # 40사건 선 −0.063
    assert lc.panic_grade(60, 0.4, 0.3, 2.1) == "확정"
    assert lc.panic_grade(60, 0.4, 0.3, 1.9) == "후보"


def test_panic_same_night_counts_once():
    rows = _panic_shadow(3, 1.0) + _panic_shadow(3, -3.0)       # 같은 날짜 229200 행 중복 → 밤 3개
    (c,) = lc.panic_conditions(rows)
    assert c["n"] == 3


def test_panic_counts_shadow_forward_not_stopped_live_ledger():
    """12-02 배선 오류: 실전 정지 원장 close 9건만 세면 20건에 영원히 못 닿는다 — 쉐도우 forward 행을 센다."""
    shadow = (_panic_shadow(16, 0.5) + _panic_shadow(5, 9.0, ticker="233740")
              + _panic_shadow(30, -5.0, mode="backfill") + [{"kind": "session", "ticker": "229200"}])
    live = [{"kind": "close", "entry_price": 10000.0, "qty": 10, "pnl_krw": -5000} for _ in range(9)]
    (c,) = lc.panic_conditions(shadow, live, loss_limit=50_000)
    assert c["n"] == 16 and not c["reached"] and c["value"] == 0.5
    assert "−45,000" not in c["line"] and "-45,000" in c["line"] and "16/20" in c["line"]


def test_all_conditions_uses_configured_loss_limits(tmp_path):
    out = lc.all_conditions(tmp_path, bench=lambda a, b: None,
                            env={"KR_BUYBACK_CANARY_LOSS_LIMIT_KRW": "200000", "KR_PANIC_MICRO_LOSS_LIMIT_KRW": "50000",
                                 "KR_INDEX_INCL_LOSS_LIMIT_KRW": "100000"})
    canary = next(c for c in out if c["lane"] == "L2")
    assert "자동 중단 −200,000" in canary["line"]


def test_canary_counts_only_h5_exits():
    rows = [{"kind": "position", "ticker": "A", "entry_session": "s1", "status": "CLOSED", "close_reason": "unfilled", "pnl_krw": 0},
            {"kind": "position", "ticker": "B", "entry_session": "s1", "status": "CLOSED", "close_reason": "h5_exit", "pnl_krw": 1200}]
    (c,) = lc.canary_conditions(rows)
    assert c["n"] == 1 and not c["reached"] and c["value"] == 1200


def test_index_incl_open_round_not_counted():
    rows = [{"kind": "close", "round": "r1", "pnl_krw": 5000},
            {"kind": "close", "round": "r2", "pnl_krw": -100},
            {"kind": "position", "ticker": "Z", "entry_session": "s", "round": "r2", "status": "OPEN"}]
    (c,) = lc.index_incl_conditions(rows)
    assert c["n"] == 1 and c["value"] == 4900


def test_all_conditions_survives_bad_lane(tmp_path):
    (tmp_path / "kr_index_etf_panic.jsonl").write_text(
        '{"kind": "trade", "mode": "live", "ticker": "229200", "status": "CLOSED", "net_pct": "x", "session_date": "s"}\n',
        encoding="utf-8")
    out = lc.all_conditions(tmp_path, bench=lambda a, b: None, env={})
    assert any(c["cond"] == "계산 실패" for c in out) and any(c["lane"] == "T1" for c in out)
