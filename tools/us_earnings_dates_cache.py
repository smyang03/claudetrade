# -*- coding: utf-8 -*-
"""US 어닝 발표일 캐시 (yfinance `earnings_dates`, 종목당 최대 40행) — 신규 전략 P7 US 어닝 가격반응 PEAD 백필용 (2026-09-07).

- 추정치·서프라이즈는 PIT가 아니므로 전략에 쓰지 않는다. 쓰는 것은 **발표일·시각(BMO/AMC)** 뿐이다.
- Reported EPS가 비어 있는 과거 행은 발표일 신뢰 불가(추정 일정)로 `confirmed=false` 표시 → 풀에서 제외.
- 반응일: BMO(09:30 ET 이전) = 당일, AMC(16:00 이후) = 다음 거래일, 장중(DMH) = 당일(보수적으로 다음 거래일 진입).
- 재개 가능(종목 단위). 원장: data/analysis/us_earnings_dates.jsonl
사용: python tools/us_earnings_dates_cache.py [--max N] [--refresh-days D]

2026-11-26 개정 — 전용 예약 작업 `claudetrade_us_earnings_dates`(평일 17:00·19:30, 한 번에 --max 650)로 분리.
  그전에는 21:05 `refresh_event_ledgers`의 한 단계(15분 제한)였는데, 종목당 1요청·약 1.5초라 600종목쯤에서 잘렸고
  알파벳 순으로 돌아 뒤쪽(O~Z)이 최대 10일 묵었다(11-24~26 사흘 연속 시간 초과). 이 원장은 T1 후보의 원천이다.
  · 처리 순서 = **오래된 순**(한 번도 안 받은 종목 먼저). 상한에서 끊겨도 뒤쪽이 굶지 않는다.
  · 실패한 종목은 시도 시각(`tried`)을 남겨 맨 뒤로 보낸다 — 안 그러면 늘 실패하는 종목이 매번 앞줄에서 상한을 먹는다.
  · 갱신 대상 판정은 **달력 날짜 차**(시각 차가 아님) — 17:00 실행이 지난주 21:05 수집분을 6일로 보지 않게.
  · 종목 한 건의 행은 한 번에 쓰고 flush — 읽는 쪽(us_earnings_t1_shadow._candidates/_history)은 깨진 줄을 못 견딘다.
  쓰는 프로세스는 이 작업 하나뿐이어야 한다(동시 실행은 예약 작업 MultipleInstances=IgnoreNew가 막는다).

2026-11-27 — `--soon-days N`: 발표가 N일 안에 잡혔거나 이틀 안에 지난 종목은 **매일** 다시 받고 맨 먼저 처리한다
  (나머지는 --refresh-days 주기 그대로). 발표일이 바뀐 종목을 T1 후보에서 놓치지 않으려는 것 — soon_tickers 참조.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
US_DIR = ROOT / "data" / "price" / "us"
OUT = ROOT / "data" / "analysis" / "us_earnings_dates.jsonl"
STATE = ROOT / "data" / "analysis" / "us_earnings_dates.state.json"
CALENDAR = ROOT / "data" / "earnings_calendar.json"          # Finnhub D-3~D+14(runtime/earnings_calendar.py) — 임박 힌트 보조
SLEEP = 0.25


def _hour(ts) -> str:
    h, m = ts.hour, ts.minute
    if (h, m) < (9, 30):
        return "BMO"
    if (h, m) >= (16, 0):
        return "AMC"
    return "DMH"


def _load_state(path: Path) -> dict:
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    if not isinstance(st, dict):
        st = {}
    st.setdefault("done", {})
    st.setdefault("tried", {})
    return st


def _save_state(path: Path, st: dict) -> None:
    """임시 파일에 쓰고 교체 — 쓰다 죽어도 상태 파일이 반쪽으로 남지 않는다."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    os.replace(tmp, path)


def soon_tickers(out: Path, calendar: Path | None, today, soon_days: int, back_days: int = 2) -> set[str]:
    """발표가 임박했거나 막 지난 종목(today-back_days ~ today+soon_days) — 이들만 매일 다시 받는다(11-27).
    근거 두 가지의 합집합:
      ① 이 원장 자체 — 티커별 최신 수집분에 든 예정일(T1 후보 판정과 같은 규칙).
      ② Finnhub 캘린더(data/earnings_calendar.json, 봇이 D-3~D+14로 유지) — 야후에 아직 안 잡혔거나 날짜가 당겨진 종목 보완.
    Finnhub 단독은 실제 발표의 87.5%만 미리 잡아(11-26 실측, 외국 발행인 누락) 우선순위 근거로 못 쓴다 — 합집합이어야 한다.
    힌트일 뿐이다: 후보 원장에 들어가는 행은 여전히 야후에서 받은 것뿐이라, 힌트 날짜가 틀려도 잘못된 후보가 생기지 않는다."""
    from datetime import timedelta
    lo, hi = (today - timedelta(days=back_days)).isoformat(), (today + timedelta(days=soon_days)).isoformat()
    latest: dict[str, str] = {}
    near: dict[str, set[str]] = {}
    try:
        with out.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                tk, fa, d = r.get("ticker"), str(r.get("fetched_at") or ""), str(r.get("date") or "")
                if not tk:
                    continue
                if fa > latest.get(tk, ""):
                    latest[tk] = fa; near[tk] = set()
                if fa == latest[tk] and lo <= d <= hi:
                    near[tk].add(d)
    except OSError:
        pass
    soon = {tk for tk, ds in near.items() if ds}
    if calendar is not None:
        try:
            by = (json.loads(calendar.read_text(encoding="utf-8")) or {}).get("by_symbol") or {}
            soon |= {str(tk) for tk, v in by.items() if isinstance(v, dict) and lo <= str(v.get("date") or "") <= hi}
        except (OSError, ValueError):
            pass
    return soon


def due_order(tickers: list[str], st: dict, now: datetime, refresh_days: int, soon: set[str] | None = None,
              soon_refresh_days: int = 1) -> list[str]:
    """갱신 대상을 처리 순서대로. 대상 = 받은 적 없거나 마지막 수집이 달력 기준 refresh_days일 이상 전
    (발표 임박 종목 soon은 soon_refresh_days일). 순서 = 임박 종목 먼저, 그 안에서는 마지막으로 건드린 시각
    (수집·시도 중 늦은 쪽) 오름차순 — 받은 적도 시도한 적도 없는 종목이 맨 앞."""
    done, tried = st.get("done", {}), st.get("tried", {})
    soon = soon or set()
    due = []
    for tk in tickers:
        last = done.get(tk)
        need = soon_refresh_days if tk in soon else refresh_days
        if last and (now.date() - datetime.fromisoformat(last).date()).days < need:
            continue
        due.append(tk)
    return sorted(due, key=lambda tk: (tk not in soon, max(done.get(tk) or "", tried.get(tk) or ""), tk))


def _rows(tk: str, ed, fetched_at: str) -> list[dict]:
    out = []
    for ts, r in ed.iterrows():
        try:
            est = r.get("EPS Estimate"); act = r.get("Reported EPS")
            est = None if est != est else float(est); act = None if act != act else float(act)
        except Exception:  # noqa: BLE001
            est = act = None
        out.append({"ticker": tk, "ts": ts.isoformat(), "date": ts.date().isoformat(), "hour": _hour(ts),
                    "eps_est": est, "eps_act": act, "confirmed": act is not None, "fetched_at": fetched_at})
    return out


def _yf_fetch(tk: str):
    import yfinance as yf
    return yf.Ticker(tk).get_earnings_dates(limit=40)


def main(argv: list[str] | None = None, *, fetch=None, tickers: list[str] | None = None, out: Path | None = None,
         state: Path | None = None, now: datetime | None = None, sleep=time.sleep, calendar: Path | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    max_n = int(args[args.index("--max") + 1]) if "--max" in args else None
    refresh_days = int(args[args.index("--refresh-days") + 1]) if "--refresh-days" in args else 7
    soon_days = int(args[args.index("--soon-days") + 1]) if "--soon-days" in args else 0      # 0 = 임박 우선 끔
    fetch = fetch or _yf_fetch
    out = out or OUT
    state = state or STATE
    st = _load_state(state)
    now = now or datetime.now(timezone.utc)
    stamp, fetched_at = now.isoformat(), now.isoformat(timespec="seconds")
    if tickers is None:
        tickers = sorted(p.stem[3:] for p in US_DIR.glob("us_*.csv"))
    soon = soon_tickers(out, calendar if calendar is not None else CALENDAR, now.date(), soon_days) if soon_days > 0 else set()
    soon &= set(tickers)
    todo = due_order(tickers, st, now, refresh_days, soon)
    left = len(todo)
    if soon_days > 0:
        print(f"[EARN] 발표 임박(±{soon_days}일) {len(soon)}종목 · 그중 오늘 대상 {sum(1 for t in todo if t in soon)} · 전체 대상 {left}")
    if max_n is not None:
        todo = todo[:max_n]
    n = 0; rows = 0; fails = 0; soon_bad: list[str] = []
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("a", encoding="utf-8", buffering=1 << 16) as fh:   # 종목 한 건(약 6KB)이 OS 쓰기 한 번에 들어가게
        for tk in todo:
            n += 1
            try:
                ed = fetch(tk)
            except Exception as exc:  # noqa: BLE001
                fails += 1; st["tried"][tk] = stamp
                if tk in soon:
                    soon_bad.append(tk)
                print(f"[EARN] {tk} 실패 {exc}"); sleep(1.0); continue
            if ed is None or not len(ed):
                # 빈 응답(11-27 Codex): ETF처럼 원래 없는 종목이면 받은 것으로 친다. 발표 임박 종목의 빈 응답은 일시 장애일
                # 수 있어 받은 것으로 치지 않는다 — 그러면 소비자가 옛 예정일을 최신으로 보고, 주기만큼 다시 안 받는다.
                if tk in soon:
                    st["tried"][tk] = stamp; soon_bad.append(tk); fails += 1
                    print(f"[EARN] {tk} 빈 응답(발표 임박 — 다음 회차 재시도)"); sleep(SLEEP); continue
                st["tried"].pop(tk, None); st["done"][tk] = stamp
                sleep(SLEEP); continue
            st["tried"].pop(tk, None)
            recs = _rows(tk, ed, fetched_at)
            fh.write("".join(json.dumps(r) + "\n" for r in recs)); fh.flush()      # 종목 단위로 한 번에 — 반쪽 줄 방지
            rows += len(recs)
            st["done"][tk] = stamp
            if n % 50 == 0:
                _save_state(state, st); print(f"[EARN] {n}종목 · {rows}행 · 실패 {fails}")
            sleep(SLEEP)
    _save_state(state, st)
    print(f"[EARN] 완료 — 종목 {n} · 행 {rows} · 실패 {fails} · 남은 대상 {left - n}")
    # 작업 성공 = 데이터 성공이 되게(11-27 Codex): 발표 임박 종목 실패가 있거나 실패가 처리분의 20% 이상이면 rc 1 —
    # 08:00 아침 요약의 실패 작업에 뜬다.
    if soon_bad or (n and fails / n >= 0.2):
        print(f"[EARN] ⚠️ 데이터 실패 — 임박 종목 {len(soon_bad)}개({', '.join(soon_bad[:10])}) · 실패율 {fails}/{n}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
