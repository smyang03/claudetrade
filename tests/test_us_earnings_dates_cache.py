# -*- coding: utf-8 -*-
"""us_earnings_dates_cache — 오래된 순·상한·실패 종목 뒤로·행 형식 불변(2026-11-26 전용 작업 분리)."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import us_earnings_dates_cache as C  # noqa: E402

NOW = datetime(2026, 11, 26, 8, 0, tzinfo=timezone.utc)      # 17:00 KST


def _ed(act=1.0):
    idx = pd.DatetimeIndex([pd.Timestamp("2026-11-24 16:05", tz="America/New_York"),
                            pd.Timestamp("2027-02-23 08:00", tz="America/New_York")])
    return pd.DataFrame({"EPS Estimate": [0.9, float("nan")], "Reported EPS": [act, float("nan")]}, index=idx)


def _run(tmp_path, tickers, done=None, tried=None, argv=(), fetch=None, now=NOW):
    out, state = tmp_path / "e.jsonl", tmp_path / "e.state.json"
    if done is not None or tried is not None:
        state.write_text(json.dumps({"done": done or {}, "tried": tried or {}}), encoding="utf-8")
    calls = []

    def f(tk):
        calls.append(tk)
        return (fetch or (lambda t: _ed()))(tk)

    rc = C.main(list(argv), fetch=f, tickers=tickers, out=out, state=state, now=now, sleep=lambda s: None)
    rows = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()] if out.exists() else []
    return rc, calls, rows, json.loads(state.read_text(encoding="utf-8"))


def test_oldest_first_and_cap_do_not_starve_late_alphabet(tmp_path):
    """11-24~26: 알파벳 순 + 15분 제한이라 O~Z가 최대 10일 묵었다. 오래된 순이면 상한에 걸려도 뒤쪽이 먼저 돈다."""
    done = {"AAA": "2026-11-19T12:05:00+00:00", "BBB": "2026-11-19T12:05:00+00:00",
            "XXX": "2026-11-16T12:05:00+00:00", "ZZZ": "2026-11-17T12:05:00+00:00", "NEW1": "2026-11-25T12:05:00+00:00"}
    rc, calls, _, st = _run(tmp_path, ["AAA", "BBB", "NEW0", "NEW1", "XXX", "ZZZ"], done=done, argv=["--max", "3"])
    assert rc == 0
    assert calls == ["NEW0", "XXX", "ZZZ"]                    # 받은 적 없는 종목 → 가장 오래된 순, NEW1(1일 전)은 대상 아님
    assert set(st["done"]) >= {"NEW0", "XXX", "ZZZ"} and st["done"]["AAA"].startswith("2026-11-19")


def test_due_is_calendar_days_not_elapsed_hours(tmp_path):
    """17:00 KST 실행이 지난주 21:05 KST 수집분(6일 20시간 전)을 '6일'로 보고 건너뛰면 주기가 8일이 된다."""
    done = {"AAA": "2026-11-19T12:05:00+00:00"}               # 11-19 21:05 KST
    _, calls, _, _ = _run(tmp_path, ["AAA"], done=done)
    assert calls == ["AAA"]
    _, calls, _, _ = _run(tmp_path, ["AAA"], done={"AAA": "2026-11-20T00:10:00+00:00"})
    assert calls == []


def test_failing_ticker_goes_to_back_and_is_not_marked_done(tmp_path):
    """실패를 기록하지 않으면 늘 실패하는 종목이 매번 맨 앞에서 상한을 먹는다."""
    def boom(tk):
        if tk == "BAD":
            raise RuntimeError("404")
        return _ed()

    rc, calls, rows, st = _run(tmp_path, ["BAD", "OK1", "OK2"], argv=["--max", "2"], fetch=boom)
    assert rc == 1 and calls == ["BAD", "OK1"]               # 처리 2건 중 1건 실패(50%) — 데이터 실패로 rc 1
    assert "BAD" not in st["done"] and "BAD" in st["tried"] and {r["ticker"] for r in rows} == {"OK1"}
    later = datetime(2026, 11, 27, 8, 0, tzinfo=timezone.utc)
    out, state = tmp_path / "e.jsonl", tmp_path / "e.state.json"
    calls2 = []
    C.main(["--max", "1"], fetch=lambda tk: (calls2.append(tk), _ed())[1], tickers=["BAD", "OK1", "OK2"], out=out, state=state,
           now=later, sleep=lambda s: None)
    assert calls2 == ["OK2"]                                  # 한 번도 안 건드린 OK2가 실패했던 BAD보다 먼저
    st2 = json.loads(state.read_text(encoding="utf-8"))
    calls3 = []
    C.main(["--max", "1"], fetch=lambda tk: (calls3.append(tk), _ed())[1], tickers=["BAD", "OK1", "OK2"], out=out, state=state,
           now=later, sleep=lambda s: None)
    assert calls3 == ["BAD"] and "BAD" in json.loads(state.read_text(encoding="utf-8"))["done"]
    assert "BAD" in st2["tried"]


def test_row_format_unchanged_and_whole_lines(tmp_path):
    """읽는 쪽(us_earnings_t1_shadow._candidates/_history)이 기대하는 열과, 한 실행의 fetched_at이 하나라는 계약."""
    _, _, rows, st = _run(tmp_path, ["AAA", "BBB"])
    assert len(rows) == 4 and {r["fetched_at"] for r in rows} == {"2026-11-26T08:00:00+00:00"}
    r = rows[0]
    assert set(r) == {"ticker", "ts", "date", "hour", "eps_est", "eps_act", "confirmed", "fetched_at"}
    assert (r["date"], r["hour"], r["eps_act"], r["confirmed"]) == ("2026-11-24", "AMC", 1.0, True)
    assert rows[1]["eps_act"] is None and rows[1]["confirmed"] is False and rows[1]["hour"] == "BMO"
    assert st["tried"] == {}


def test_old_state_without_tried_and_empty_result(tmp_path):
    """기존 상태 파일({'done': ...}만 있음)을 그대로 읽고, 결과가 없는 종목도 받은 것으로 표시한다(매번 다시 받지 않게)."""
    (tmp_path / "e.state.json").write_text(json.dumps({"done": {"AAA": "2026-11-25T12:00:00+00:00"}}), encoding="utf-8")
    rc = C.main([], fetch=lambda tk: None, tickers=["AAA", "ETF"], out=tmp_path / "e.jsonl", state=tmp_path / "e.state.json",
                now=NOW, sleep=lambda s: None)
    st = json.loads((tmp_path / "e.state.json").read_text(encoding="utf-8"))
    assert rc == 0 and "ETF" in st["done"] and st["done"]["AAA"].startswith("2026-11-25")
    assert (tmp_path / "e.jsonl").read_text(encoding="utf-8") == ""


def test_event_ledgers_no_longer_runs_earnings_dates():
    """쓰는 프로세스가 둘이 되면 원장 줄이 섞인다 — 21:05 묶음 작업에 다시 넣지 말 것."""
    import refresh_event_ledgers as R
    assert all("us_earnings_dates_cache" not in " ".join(args) for _, args in R.STEPS)

def _seed(out, rows):
    out.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_soon_tickers_union_of_own_latest_batch_and_finnhub(tmp_path):
    """임박 판정 = 원장의 티커별 최신 수집분 예정일 ∪ Finnhub 캘린더. Finnhub 단독은 87.5%만 잡았다(11-26)."""
    out, cal = tmp_path / "e.jsonl", tmp_path / "cal.json"
    _seed(out, [
        {"ticker": "OWN", "date": "2026-11-30", "fetched_at": "2026-11-20T00:00:00+00:00"},      # 4일 뒤 — 임박
        {"ticker": "FAR", "date": "2027-01-20", "fetched_at": "2026-11-20T00:00:00+00:00"},      # 멀다
        {"ticker": "MOVED", "date": "2026-11-28", "fetched_at": "2026-11-10T00:00:00+00:00"},    # 옛 수집분의 날짜
        {"ticker": "MOVED", "date": "2027-01-05", "fetched_at": "2026-11-20T00:00:00+00:00"},    # 최신 수집분에서 밀림 → 임박 아님
        {"ticker": "JUST", "date": "2026-11-25", "fetched_at": "2026-11-20T00:00:00+00:00"},     # 하루 전 발표 — 실적치 받으러
    ])
    cal.write_text(json.dumps({"by_symbol": {"FH": {"date": "2026-12-01"}, "FHFAR": {"date": "2026-12-10"}}}), encoding="utf-8")
    got = C.soon_tickers(out, cal, NOW.date(), 7)
    assert got == {"OWN", "JUST", "FH"}
    assert C.soon_tickers(out, tmp_path / "missing.json", NOW.date(), 7) == {"OWN", "JUST"}       # 캘린더가 없어도 돈다


def test_soon_tickers_refresh_daily_and_go_first(tmp_path):
    """임박 종목은 하루만 지나도 대상이고 상한 안에서 맨 먼저 — 나머지는 7일 주기 그대로."""
    out, cal = tmp_path / "e.jsonl", tmp_path / "cal.json"
    _seed(out, [{"ticker": "SOON", "date": "2026-11-30", "fetched_at": "2026-11-25T08:00:00+00:00"},
                {"ticker": "FAR", "date": "2027-01-20", "fetched_at": "2026-11-25T08:00:00+00:00"}])
    cal.write_text("{}", encoding="utf-8")
    state = tmp_path / "e.state.json"
    state.write_text(json.dumps({"done": {"SOON": "2026-11-25T08:00:00+00:00", "FAR": "2026-11-25T08:00:00+00:00",
                                          "OLD": "2026-11-10T08:00:00+00:00", "DONE_TODAY": "2026-11-26T01:00:00+00:00"}}), encoding="utf-8")
    calls = []
    C.main(["--soon-days", "7", "--max", "1"], fetch=lambda tk: (calls.append(tk), _ed())[1],
           tickers=["DONE_TODAY", "FAR", "OLD", "SOON"], out=out, state=state, now=NOW, sleep=lambda s: None, calendar=cal)
    assert calls == ["SOON"]                                  # 16일 묵은 OLD보다 임박 종목이 먼저
    calls.clear()
    C.main(["--soon-days", "7"], fetch=lambda tk: (calls.append(tk), _ed())[1],
           tickers=["DONE_TODAY", "FAR", "OLD", "SOON"], out=out, state=state, now=NOW, sleep=lambda s: None, calendar=cal)
    assert calls == ["OLD"]                                   # SOON은 오늘 이미 받음, FAR는 하루 전이라 7일 주기 미달


def test_soon_off_by_default_keeps_plain_cycle(tmp_path):
    out = tmp_path / "e.jsonl"
    _seed(out, [{"ticker": "SOON", "date": "2026-11-30", "fetched_at": "2026-11-25T08:00:00+00:00"}])
    state = tmp_path / "e.state.json"
    state.write_text(json.dumps({"done": {"SOON": "2026-11-25T08:00:00+00:00"}}), encoding="utf-8")
    calls = []
    C.main([], fetch=lambda tk: (calls.append(tk), _ed())[1], tickers=["SOON"], out=out, state=state, now=NOW, sleep=lambda s: None)
    assert calls == []

def test_empty_response_for_soon_ticker_is_retried_and_fails_rc(tmp_path):
    """임박 종목의 빈 응답을 받은 것으로 치면 옛 예정일이 최신으로 남고 하루 더 안 받는다(11-27 Codex)."""
    out, cal, state = tmp_path / "e.jsonl", tmp_path / "cal.json", tmp_path / "e.state.json"
    _seed(out, [{"ticker": "SOON", "date": "2026-11-30", "fetched_at": "2026-11-20T08:00:00+00:00"}])
    cal.write_text("{}", encoding="utf-8")
    rc = C.main(["--soon-days", "7"], fetch=lambda tk: None, tickers=["SOON", "ETF"], out=out, state=state, now=NOW,
                sleep=lambda s: None, calendar=cal)
    st = json.loads(state.read_text(encoding="utf-8"))
    assert rc == 1
    assert "SOON" not in st["done"] and "SOON" in st["tried"]
    assert "ETF" in st["done"]                                # 원래 실적이 없는 종목은 받은 것으로


def test_many_failures_return_rc1(tmp_path):
    def boom(tk):
        raise RuntimeError("429")
    rc, calls, _, _ = _run(tmp_path, ["A", "B", "C"], fetch=boom)
    assert rc == 1 and calls == ["A", "B", "C"]
