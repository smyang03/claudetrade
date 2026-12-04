# -*- coding: utf-8 -*-
"""T1 US 실적 서프라이즈 — 소액 실운영 (2단계, 2026-09-29 운영자 지시 "백만원만 실운영").

설계서: docs/reports/T1_stage2_design_20260928.md · 신호: tools/us_earnings_t1_shadow.py 쉐도우 원장.
**실주문 도구다.** 켜기 조건(전부 충족해야 주문):
  1. T1_LIVE_ENABLED=true 가 .env.live 와 config/v2_start_config.json(env_overrides) **두 곳 모두**에 있다.
  2. 봇 격리 계약 존재: risk_manager.ISOLATED_STRATEGY_SOURCES 에 us_earnings_t1 (봇이 T1 종목을 팔지 않음).
  3. 금액 게이트: 총 한도 T1_LIVE_BUDGET_KRW(기본 100만) · 1종목 T1_LIVE_SLOT_KRW(기본 14만) ·
     동시 T1_LIVE_MAX_SLOTS(기본 7) · 하루 신규 T1_LIVE_MAX_NEW_PER_DAY(기본 1) · 거래대금 ≥ T1_LIVE_MIN_DVOL_USD(기본 $5M).
  4. 이미 계좌에 있는 종목(코어 SCHG·다른 전략 보유)은 사지 않는다. 달러 주문가능현금이 모자라면 건너뛴다.

명령 (운영 파이썬으로 실행 — kis_api 필요)
  buy        개장 전(09:20 ET — 예약 작업은 22:20·23:20 KST 둘 다, 창 밖 쪽은 무동작. 쉐도우 score 09:15 ET 뒤). 오늘 쉐도우 선택(I1·유동) 중 점수 최고 1종목을
             LOO(ORD_DVSN 32) 매수. 한도가 = 전일 종가 × 1.25(백테스트의 '시가 무조건 체결'에 최대한 맞춤).
  sell       개장 전(09:21 ET — 22:21·23:21 KST 둘 다, 창 밖 쪽은 무동작). 진입 후 20번째 세션인 보유를 MOO(ORD_DVSN 31) 매도.
  reconcile  장 마감 후(KST 07:40). 오늘 낸 주문의 체결을 확인하고, 체결가 − 공식 시가(yfinance) 차이 bp 기록.
  status     원장 요약.
  --dry      모든 게이트를 통과시키되 주문은 내지 않고 출력만.
원장: data/shadow/us_earnings_t1_live.jsonl — risk_manager.us_earnings_t1_manifest()가 이 파일로 봇 귀속을 복원한다.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from live_lane_common import notify, order_state, place_safely  # noqa: E402

SHADOW = ROOT / "data" / "shadow" / "us_earnings_t1_shadow.jsonl"
LEDGER = ROOT / "data" / "shadow" / "us_earnings_t1_live.jsonl"
START_CFG = ROOT / "config" / "v2_start_config.json"
HOLD = 20
LOO_CAP = 1.25
# 10-29 실측: 실적 시즌 후보 286건이라 채점(22:15 시작)이 22:20:44에 끝났고, 22:20:02 매수 작업은 그 전에 원장을 읽어
# 선정 9건을 "선택 없음"으로 놓쳤다. 매수는 오늘 채점 완료 행(kind=run)을 기다린다 — 채점은 signal 행과 run 행을 한 번에 쓴다.
# 마감은 LOO 접수 한계(09:28 ET) 앞 09:26 ET.
SCORE_WAIT_DEADLINE_ET = (9, 26)
SCORE_WAIT_POLL_SEC = 15
SOURCE = "us_earnings_t1"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today_et():
    import zoneinfo
    return datetime.now(zoneinfo.ZoneInfo("America/New_York")).date()


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _append(rows: list[dict]) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")


def _positions() -> dict[str, dict]:
    """티커별 마지막 position 행."""
    cur: dict[str, dict] = {}
    for r in _read(LEDGER):
        if r.get("kind") == "position":
            cur[r["ticker"]] = r
    return cur


# ------------------------------------------------------------------ gates
def _env_gate() -> tuple[bool, dict]:
    from dotenv import dotenv_values
    envfile = dotenv_values(str(ROOT / ".env.live"))
    try:
        overrides = (json.loads(START_CFG.read_text(encoding="utf-8")).get("env_overrides") or {})
    except (OSError, ValueError):
        overrides = {}
    keys = ["T1_LIVE_ENABLED", "T1_LIVE_BUDGET_KRW", "T1_LIVE_SLOT_KRW", "T1_LIVE_MAX_SLOTS",
            "T1_LIVE_MAX_NEW_PER_DAY", "T1_LIVE_MIN_DVOL_USD", "T1_LIVE_LOSS_LIMIT_KRW", "T1_LIVE_LOSS_BASELINE"]
    a = {k: str(envfile.get(k, "")).strip() for k in keys}
    b = {k: str(overrides.get(k, "")).strip() for k in keys}
    mismatch = {k: (a[k], b[k]) for k in keys if a[k] != b[k]}
    enabled = a["T1_LIVE_ENABLED"].lower() == "true" and not mismatch
    cfg = {"budget": float(a["T1_LIVE_BUDGET_KRW"] or 1_000_000), "slot": float(a["T1_LIVE_SLOT_KRW"] or 140_000),
           "max_slots": int(a["T1_LIVE_MAX_SLOTS"] or 7), "max_new": int(a["T1_LIVE_MAX_NEW_PER_DAY"] or 1),
           "min_dvol": float(a["T1_LIVE_MIN_DVOL_USD"] or 5e6), "mismatch": mismatch, "enabled_flag": a["T1_LIVE_ENABLED"],
           # 12-05: 누적 실현손실 한도(L7·캐너리와 같은 '신규 매수 정지'형). 빈 값이면 한도 없음(이전 동작 그대로).
           "loss_limit": float(a["T1_LIVE_LOSS_LIMIT_KRW"] or 0), "loss_baseline": a["T1_LIVE_LOSS_BASELINE"]}
    return enabled, cfg


def loss_limit_state(rows: list[dict], limit: float, baseline: str, fx_on=None) -> tuple[bool, float, int]:
    """(한도 도달, baseline 이후 만기 청산 원화 실현 합, 원화 미산출 건수). limit ≤ 0이면 한도 없음.
    L7·캐너리와 같은 구조 — 한 건의 손실을 막는 게 아니라, 누적 실현이 −limit 이하가 되면 새 매수를 멈춘다."""
    if limit <= 0:
        return False, 0.0, 0
    xs = [x for x in realized_closes(rows, fx_on) if str(x.get("exit_session") or "") >= str(baseline or "")]
    pnl = sum(float(x["pnl_krw"]) for x in xs if x.get("pnl_krw") is not None)
    return pnl <= -limit, pnl, sum(1 for x in xs if x.get("pnl_krw") is None)


def _isolation_gate() -> bool:
    import risk_manager
    return SOURCE in risk_manager.ISOLATED_STRATEGY_SOURCES


def _kis():
    from dotenv import load_dotenv
    load_dotenv(str(ROOT / ".env.live"), override=True)
    import kis_api
    if getattr(kis_api, "IS_PAPER_US", True):
        raise SystemExit("[T1 live] US가 모의투자 모드 — LOO/MOO 불가, 중단")
    return kis_api, kis_api.get_access_token(market="US")


# NYSE 한도 가드(11-16) — KIS의 NYSE 라우팅은 LOO 매수 한도가 제출 시점 NBBO의 +20%를 넘으면 거부한다
# (YSS 11-13 원문: "LimitPrice {8.25 > 40.78% Limit 20.00% thru nbbo } nbbo:5.85"). 전일종가×1.25 한도는
# 장전 호가가 전일종가 +4.2% 미만이면 전부 거부된다(쉐도우 선정 NYSE의 약 66%). NASDAQ은 같은 조건에서 체결(VRRM·UNIT).
NYSE_NBBO_CAP = 1.15          # 20% 상한 안쪽 여유 — 지연 호가(15분)와 제출 시점 호가 차이를 흡수
NBBO_GUARD_EXCHANGES = {"NYSE", "AMEX"}


def _premarket_ref_price(ticker: str) -> tuple[float | None, str]:
    """Alpaca delayed_sip 스냅샷(15분 지연, 장전 포함)의 기준가 = 양수인 bid·ask·최근 체결가의 중앙값
    (장전 호가는 한쪽이 멀리 떨어져 있기 쉽다 — 최소값을 쓰면 한도가 너무 낮아져 미체결, 최대값이면 거부).
    무료 구독은 실시간 SIP를 막고(403), IEX는 장전 호가가 비어 있다(11-16 실측). 실패하면 (None, 사유)."""
    try:
        import requests
        env = {}
        for line in (ROOT / ".env.alpaca").read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, _, v = line.partition("="); env[k.strip()] = v.strip()
        r = requests.get("https://data.alpaca.markets/v2/stocks/snapshots",
                         headers={"APCA-API-KEY-ID": env["ALPACA_API_KEY_ID"], "APCA-API-SECRET-KEY": env["ALPACA_API_SECRET_KEY"]},
                         params={"symbols": ticker, "feed": "delayed_sip"}, timeout=15)
        r.raise_for_status()
        snap = (r.json() or {}).get(ticker) or {}
        q, t = snap.get("latestQuote") or {}, snap.get("latestTrade") or {}
        vals = [float(x) for x in (q.get("bp"), q.get("ap"), t.get("p")) if x and float(x) > 0]
        if not vals:
            return None, "no_quote"
        import statistics
        return statistics.median(vals), f"bid={q.get('bp')} ask={q.get('ap')} last={t.get('p')} at={q.get('t') or t.get('t')}"
    except Exception as exc:  # noqa: BLE001 — 호가 실패가 주문 전체를 막지 않게
        return None, f"error:{type(exc).__name__}"


def loo_limit(close_a: float, exchange: str, ref: float | None) -> tuple[float, str]:
    """LOO 매수 한도. 기본 전일종가×LOO_CAP. NYSE/AMEX는 장전 기준가×NYSE_NBBO_CAP와 비교해 낮은 쪽.
    기준가가 없으면 기본 한도 그대로(거부될 수 있음 — 사유를 원장에 남긴다)."""
    base = round(float(close_a) * LOO_CAP, 2)
    if exchange not in NBBO_GUARD_EXCHANGES:
        return base, "base"
    if not ref:
        return base, "nbbo_missing"
    guarded = round(float(ref) * NYSE_NBBO_CAP, 2)
    return (guarded, "nbbo_guard") if guarded < base else (base, "base")


def _telegram(msg: str) -> bool:
    try:
        from dotenv import load_dotenv
        load_dotenv(str(ROOT / ".env.live"), override=False)
        import telegram_reporter as tg
        return bool(tg.send(msg, parse_mode=None, critical=True))
    except Exception as exc:  # noqa: BLE001
        print(f"[T1 live] 텔레그램 실패: {type(exc).__name__}")
        return False


def _usdkrw() -> float:
    import yfinance as yf
    fx = yf.download("KRW=X", period="10d", progress=False, auto_adjust=True)
    return float(fx["Close"].dropna().values.ravel()[-1])


def _score_ran(today: str) -> bool:
    return any(r.get("kind") == "run" and r.get("session") == today for r in _read(SHADOW))


def _wait_for_score(today: str, *, now_et=None, sleep=None) -> bool:
    """오늘 채점 run 행이 생길 때까지 기다린다. 마감(SCORE_WAIT_DEADLINE_ET)까지 없으면 False."""
    import time as _time
    import zoneinfo
    now_et = now_et or (lambda: datetime.now(zoneinfo.ZoneInfo("America/New_York")))
    sleep = sleep or _time.sleep
    waited = False
    while not _score_ran(today):
        t = now_et()
        if (t.hour, t.minute) >= SCORE_WAIT_DEADLINE_ET:
            return False
        if not waited:
            print(f"[T1 live] 오늘({today}) 채점 미완료 — 완료 대기(마감 {SCORE_WAIT_DEADLINE_ET[0]:02d}:{SCORE_WAIT_DEADLINE_ET[1]:02d} ET)")
            waited = True
        sleep(SCORE_WAIT_POLL_SEC)
    if waited:
        print("[T1 live] 채점 완료 확인 — 진행")
    return True


# 매수·청산이 실제로 일하는 ET 창의 시작. 예약 작업은 여름(22:20 KST)·겨울(23:20 KST) 트리거를 둘 다 갖고,
# 그날 계절에 맞지 않는 쪽은 이 창 밖이라 아무것도 하지 않는다(11-01 — 3월·11월 수동 이동 제거).
ORDER_WINDOW_START_ET = (9, 5)


def _order_window(now_et=None) -> str:
    """'early'(09:05 ET 전) | 'ok' | 'late'(SCORE_WAIT_DEADLINE_ET 이후 — LOO/MOO 접수 마감).

    late: 예약 작업이 놓친 실행을 PC 복귀 때 따라잡았거나 계절이 다른 트리거가 돈 경우다. 장 시작 뒤에 개장가 주문이
    나가지 않도록 막는다(청산은 다음 세션에 다시 만기로 잡힌다). 원장에는 쓰지 않는다 — 여름엔 23시대 트리거가
    매일 late로 돌기 때문에 skip 행을 쓰면 수율 추적이 오염된다. 로그(logs/t1/*.log)에만 남긴다."""
    import zoneinfo
    t = (now_et or (lambda: datetime.now(zoneinfo.ZoneInfo("America/New_York"))))()
    hm = (t.hour, t.minute)
    if hm < ORDER_WINDOW_START_ET:
        return "early"
    return "late" if hm >= SCORE_WAIT_DEADLINE_ET else "ok"


def _sessions_between(d0: str, d1) -> int:
    """d0(진입일) 다음 날부터 d1 전날까지 IWM 거래일 수 + 1(= d1이 진입 후 몇 번째 세션인지, d1이 거래일이라는 가정)."""
    import yfinance as yf
    iwm = yf.download("IWM", start=d0, progress=False, auto_adjust=True)
    days = [x.date() for x in iwm.index]
    # 12-01: 빈 결과·낡은 결과를 조용히 세면 만기를 '아직 아님'으로 잘못 보고 매도를 건너뛴다(알림 없음).
    # 마지막 거래일이 d1보다 7일 넘게 이르면 조회 실패로 본다 — 호출자가 알리고 rc 3으로 끝낸다.
    d1_date = d1 if isinstance(d1, date) else date.fromisoformat(str(d1))
    if not days or (d1_date - max(days)).days > 7:
        raise RuntimeError(f"IWM 거래일 조회 실패/낡음(행 {len(days)}, 마지막 {max(days) if days else '-'})")
    return sum(1 for x in days if str(x) > d0 and x < d1) + 1


def recover_unknown_us(kis, token, ticker: str, side: str, qty: int, session: str, known: set) -> tuple[str, str, str]:
    """접수 불명(예외·응답 없음) 주문을 브로커 해외 주문체결조회로 되짚는다(11-27, 캐너리 place_buy_with_recheck와 같은 원칙).
    같은 종목·방향·수량이고 원장에 없는 주문번호가 **정확히 하나**일 때만 복구한다. 여럿이면 모호(어느 것이 우리 것인지
    모름), 조회 실패면 불명 그대로 — 어느 경우도 여기서 다시 내지 않는다(kis_api가 HTTP 500 뒤 이미 1회 재제출한다).
    반환 (state, order_no, note): state ∈ ok / unknown."""
    dates = []
    for d in (str(session).replace("-", ""), datetime.now().strftime("%Y%m%d")):
        if d not in dates:
            dates.append(d)
    rows = []
    try:
        for d in dates:
            rows.extend(kis.inquire_ccnl_us(token, start_date=d, end_date=d, ticker=ticker) or [])
    except Exception as exc:  # noqa: BLE001
        return "unknown", "", f"recheck_failed:{type(exc).__name__}"
    cand = {str(r.get("order_no") or "").strip() for r in rows
            if str(r.get("ticker") or "").upper() == ticker.upper() and r.get("side") == side
            and int(r.get("order_qty") or r.get("qty") or 0) == int(qty)}
    cand = {c for c in cand if c and c not in known}
    if len(cand) == 1:
        return "ok", cand.pop(), "recovered_after_unknown"
    if len(cand) > 1:
        return "unknown", "", f"ambiguous_after_unknown:{len(cand)}"
    return "unknown", "", "not_found_after_recheck"


def _known_order_nos() -> set:
    return {str(r.get("order_no")).strip() for r in _read(LEDGER) if r.get("kind") == "order" and str(r.get("order_no") or "").strip()}


# ------------------------------------------------------------------ buy
def cmd_buy(dry: bool) -> int:
    enabled, cfg = _env_gate()
    if not dry and not enabled:
        print(f"[T1 live] 꺼짐 — flag={cfg['enabled_flag']!r} 두소스불일치={cfg['mismatch']}"); return 0
    if not _isolation_gate():
        print("[T1 live] 봇 격리 계약(us_earnings_t1) 없음 — 주문 거부(fail-closed)"); return 2
    today = str(_today_et())
    if any(r.get("kind") == "order" and r.get("side") == "buy" and r.get("session") == today for r in _read(LEDGER)):
        print("[T1 live] 오늘 매수 주문 이미 있음 — 멱등 종료"); return 0
    cfg.setdefault("loss_limit", 0.0)
    cfg.setdefault("loss_baseline", "")
    hit, lpnl, nmiss = loss_limit_state(_read(LEDGER), cfg["loss_limit"], cfg["loss_baseline"])
    if hit:
        msg = (f"[T1 live] 누적 실현손실 {lpnl:,.0f}원(기준일 {cfg['loss_baseline'] or '처음'} 이후) ≤ "
               f"−{cfg['loss_limit']:,.0f} — 신규 매수 중단(보유 만기 청산은 계속)")
        print(msg)
        if not dry and not any(r.get("kind") == "skip" and r.get("reason") == "loss_limit" for r in _read(LEDGER)):
            _append([{"kind": "skip", "session": today, "reason": "loss_limit", "pnl_krw": round(lpnl), "at": _now_iso()}])
            try:
                from dotenv import load_dotenv
                load_dotenv(str(ROOT / ".env.live"), override=False)
                import telegram_reporter as tg
                tg.send("⚠️ " + msg, parse_mode=None, critical=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[T1 live] 텔레그램 실패: {type(exc).__name__}")
        return 0
    if nmiss:
        print(f"[T1 live] 손실한도 계산에서 원화 미산출 {nmiss}건 제외")
    win = _order_window()
    if win != "ok":
        print(f"[T1 live] 주문 창(09:05~09:26 ET) 밖 실행({win}) — 매수 안 함(다른 계절 트리거·늦은 따라잡기)")
        return 0
    if not _wait_for_score(today):
        print(f"[T1 live] ⚠️ 오늘({today}) 채점이 마감까지 안 끝남 — 매수 안 함(선정 여부 모름, '선택 없음' 아님)")
        if not dry:
            _append([{"kind": "skip", "session": today, "reason": "score_not_ready", "at": _now_iso()}])
        return 3
    sigs = [r for r in _read(SHADOW) if r.get("kind") == "signal" and r.get("session") == today
            and r.get("selected_I1") and float(r.get("dvol20") or 0) >= cfg["min_dvol"]]
    if not sigs:
        print(f"[T1 live] 오늘({today}) 쉐도우 선택 종목 없음(유동 ≥ ${cfg['min_dvol']/1e6:.0f}M)"); return 0
    pos = _positions()
    open_pos = {t: p for t, p in pos.items() if p.get("status") == "OPEN"}
    used = sum(float(p.get("cost_krw") or cfg["slot"]) for p in open_pos.values())
    if len(open_pos) >= cfg["max_slots"] or used + cfg["slot"] > cfg["budget"]:
        print(f"[T1 live] 슬롯/한도 가득 — 보유 {len(open_pos)}/{cfg['max_slots']}, 사용 {used:,.0f}/{cfg['budget']:,.0f}")
        if not dry:                            # 용량 진단(T1_live_capacity_20260929) forward 검증용 기록 — 주문과 무관
            top = max(sigs, key=lambda r: float(r["score"]))
            _append([{"kind": "skip", "session": today, "reason": "slots_full", "ticker": str(top["ticker"]).upper(),
                      "score": top["score"], "close_a": top.get("close_a"), "n_candidates": len(sigs),
                      "open_slots": len(open_pos), "at": _now_iso()}])
        return 0
    kis, token = _kis()
    bal = kis.get_balance(token, market="US", force_refresh=True)
    held = {str(s["ticker"]).upper() for s in bal.get("stocks", [])}
    fx = _usdkrw()
    plans, skips = [], []
    ranked = sorted(sigs, key=lambda r: -float(r["score"]))
    for i, s in enumerate(ranked):
        tk = str(s["ticker"]).upper()
        if len(plans) >= cfg["max_new"]:               # 하루 한도에 밀린 후보도 수율 분모에 남긴다
            skips += [(str(x["ticker"]).upper(), x, "daily_cap") for x in ranked[i:]]
            break
        if tk in held or tk in open_pos:
            print(f"  건너뜀 {tk}: 이미 보유"); skips.append((tk, s, "already_held")); continue
        try:
            exch = kis._get_ovrs_excg_cd(tk, token=token)
        except Exception:  # noqa: BLE001 — 거래소 모름이면 가드 없이(기본 한도)
            exch = ""
        ref, ref_note = _premarket_ref_price(tk) if exch in NBBO_GUARD_EXCHANGES else (None, "")
        limit, limit_rule = loo_limit(float(s["close_a"]), exch, ref)
        if limit_rule != "base":
            print(f"  {tk} {exch} 한도 {limit_rule}: ${limit} (전일×{LOO_CAP} ${round(float(s['close_a']) * LOO_CAP, 2)}, 장전 {ref_note})")
        qty = int(math.floor(cfg["slot"] / (float(s["close_a"]) * fx)))
        if qty < 1:
            print(f"  건너뜀 {tk}: 1주 가격이 슬롯 초과"); skips.append((tk, s, "price_gt_slot")); continue
        if qty * limit > float(bal.get("orderable_cash") or 0):
            print(f"  건너뜀 {tk}: 달러 주문가능현금 부족({bal.get('orderable_cash')})"); skips.append((tk, s, "cash_short")); continue
        plans.append({"ticker": tk, "qty": qty, "limit": limit, "score": s["score"], "close_a": s["close_a"],
                      "cost_krw": round(qty * float(s["close_a"]) * fx), "exchange": exch,
                      "limit_rule": limit_rule, "ref_price": ref})
    if skips and not dry:                              # 실행 수율 추적(10-30) — 쉐도우 선정 → 실주문 → 사유
        _append([{"kind": "skip", "session": today, "reason": why, "ticker": tk, "score": x.get("score"),
                  "close_a": x.get("close_a"), "n_candidates": len(sigs), "at": _now_iso()} for tk, x, why in skips])
    failed = []
    for p in plans:
        print(f"[T1 live] {'(dry) ' if dry else ''}LOO 매수 {p['ticker']} x{p['qty']} 한도 ${p['limit']} "
              f"(전일종가 ${p['close_a']:.2f}, 약 {p['cost_krw']:,}원, score {p['score']:.4f})")
        if dry:
            continue
        res = place_safely(kis, p["ticker"], p["qty"], p["limit"], "buy", token, market="US", ord_dvsn="32")
        state = order_state(res)
        if state == "unknown":
            state, ono, note = recover_unknown_us(kis, token, p["ticker"], "buy", p["qty"], today, _known_order_nos())
            res = {**res, "order_no": ono or res.get("order_no", ""), "success": True if state == "ok" else None,
                   "msg": f"{note} | {res.get('msg', '')}"[:240]}
        _append([{"kind": "order", "session": today, "ticker": p["ticker"], "side": "buy", "ord_dvsn": "32",
                  "qty": p["qty"], "limit": p["limit"], "exchange": p["exchange"], "limit_rule": p["limit_rule"],
                  "ref_price": p["ref_price"], "order_no": res.get("order_no", ""), "success": res.get("success"),
                  "state": state, "msg": res.get("msg", ""), "at": _now_iso()}]
                + ([{"kind": "position", "ticker": p["ticker"], "status": "OPEN", "entry_session": today,
                     "qty": p["qty"], "cost_krw": p["cost_krw"], "close_a": p["close_a"], "fx_order": round(fx, 4),
                     "source": SOURCE, "order_state": state, "at": _now_iso()}]
                   if state != "rejected" else []))          # unknown도 OPEN(리뷰 H3)
        if state == "unknown":
            print(f"  ⚠️ {p['ticker']} 주문 접수 여부 불명 — 브로커 확인 필요: {res.get('msg')}")
        if state != "ok":
            failed.append(f"{p['ticker']} x{p['qty']} {state} {str(res.get('msg') or '')[:100]}")
    if failed:                                          # 11-27: 캐너리처럼 그 자리에서 알린다 — 전에는 print만 남았다
        notify("⚠️ T1 LOO 매수 실패/불명 — 브로커 미체결·체결 확인 필요\n" + "\n".join(failed), tag="t1")
        return 3
    return 0


# ------------------------------------------------------------------ sell
def cmd_sell(dry: bool) -> int:
    # 만기 청산은 ENABLED와 무관 — 플래그는 신규 매수만 막는다(봇은 격리로 팔지 않으므로, 리뷰 M3).
    win = _order_window()
    if win != "ok":
        print(f"[T1 live] 주문 창(09:05~09:26 ET) 밖 실행({win}) — MOO 안 냄" + (", 다음 세션에 청산" if win == "late" else ""))
        return 0
    today = _today_et()
    due = []
    for tk, p in _positions().items():
        if p.get("status") != "OPEN" or not p.get("filled_qty"):
            continue
        try:
            n = _sessions_between(p["entry_session"], today)
        except Exception as exc:  # noqa: BLE001 — 12-01: 그전에는 예외로 작업이 알림 없이 죽어 그날 만기 매도를 놓쳤다
            notify(f"⚠️ T1 만기 판정 실패 — 오늘 MOO 매도를 내지 못함({type(exc).__name__}: {str(exc)[:120]}). "
                   f"다음 세션에 다시 판정합니다. 보유 확인 필요.", tag="t1")
            print(f"[T1 live] 만기 판정 실패 {tk}: {exc}")
            return 3
        if n >= HOLD:
            due.append((tk, p, n))
    if not due:
        print("[T1 live] 오늘 만기 없음"); return 0
    kis, token = (None, None) if dry else _kis()
    failed = []
    for tk, p, n in due:
        if any(r.get("kind") == "order" and r.get("side") == "sell" and r.get("ticker") == tk
               and r.get("session") == str(today) for r in _read(LEDGER)):
            continue
        print(f"[T1 live] {'(dry) ' if dry else ''}MOO 매도 {tk} x{p['filled_qty']} (진입 {p['entry_session']}, {n}번째 세션)")
        if dry:
            continue
        res = place_safely(kis, tk, int(p["filled_qty"]), 0, "sell", token, market="US", ord_dvsn="31")
        if order_state(res) == "unknown":
            st, ono, note = recover_unknown_us(kis, token, tk, "sell", int(p["filled_qty"]), str(today), _known_order_nos())
            res = {**res, "order_no": ono or res.get("order_no", ""), "success": True if st == "ok" else None,
                   "msg": f"{note} | {res.get('msg', '')}"[:240]}
        _append([{"kind": "order", "session": str(today), "ticker": tk, "side": "sell", "ord_dvsn": "31",
                  "qty": int(p["filled_qty"]), "order_no": res.get("order_no", ""), "success": res.get("success"),
                  "state": order_state(res), "msg": res.get("msg", ""), "at": _now_iso()}])
        if order_state(res) != "ok":
            failed.append(f"{tk} x{p['filled_qty']} {order_state(res)} {str(res.get('msg') or '')[:100]}")
    if failed:                                          # 만기 매도 실패는 다음 세션까지 노출이 남는다 — 즉시 알림
        notify("⚠️ T1 MOO 만기 매도 실패/불명 — 브로커 확인 필요(같은 세션 재시도 없음, 다음 세션에 다시 냄)\n"
               + "\n".join(failed), tag="t1")
        return 3
    return 0


# ------------------------------------------------------------------ reconcile
FEE_ONE_WAY = 0.0025   # KIS 미국 수수료 편도(11-11 실측) — 추정치. 정본은 브로커 명세


def _usdkrw_or_none() -> float | None:
    try:
        return _usdkrw()
    except Exception:  # noqa: BLE001 — 환율 조회 실패가 체결 기록을 막지 않게
        return None


def _usdkrw_on(day: str) -> float | None:
    """진입 세션(ET 날짜)의 KRW=X 종가 — 매수 시 _usdkrw()와 같은 소스."""
    try:
        import yfinance as yf
        d = datetime.strptime(day, "%Y-%m-%d")
        fx = yf.download("KRW=X", start=(d - timedelta(days=7)).strftime("%Y-%m-%d"),
                         end=(d + timedelta(days=1)).strftime("%Y-%m-%d"), progress=False, auto_adjust=True)
        v = fx["Close"].dropna().values.ravel()
        return float(v[-1]) if len(v) else None
    except Exception:  # noqa: BLE001
        return None


def _signal_close_a(ticker: str, session: str) -> float | None:
    for r in reversed(_read(SHADOW)):
        if r.get("kind") == "signal" and r.get("session") == session and str(r.get("ticker")).upper() == ticker \
                and r.get("close_a"):
            return float(r["close_a"])
    return None


def _entry_fx(p: dict) -> tuple[float | None, str]:
    """진입 환율과 출처(12-04 커맨드센터 — cost_krw ÷ (주수 × 체결가) 역산이 실제보다 최대 145원 낮아 원화 손익이 왜곡됐다).
    cost_krw는 주수 × 전일종가(close_a) × 매수 시 환율로 계산됐으므로, 체결가가 아니라 close_a로 나눠야 매수 시 환율이 복원된다.
    우선순위: ① 체결 확인 때 기록한 fx_entry ② 매수 시 기록한 fx_order ③ cost_krw ÷ (주수 × close_a)(close_a는 행 또는 쉐도우 signal)
    ④ 진입 세션 KRW=X 종가 ⑤ cost_krw ÷ (주수 × 체결가) — 최후, 오차 큼(경고).
    KIS 체결 환율은 현재 쓰는 체결조회(inquire_ccnl_us) 응답에 없어 쓰지 않는다."""
    if p.get("fx_entry"):
        return float(p["fx_entry"]), "fill"
    if p.get("fx_order"):
        return float(p["fx_order"]), "order"
    n0 = int(p.get("qty") or p.get("filled_qty") or 0)                  # cost_krw는 주문 주수(qty) 기준으로 계산됐다
    cost = float(p.get("cost_krw") or 0)
    ca = p.get("close_a") or (_signal_close_a(str(p.get("ticker", "")).upper(), str(p.get("entry_session", "")))
                              if p.get("entry_session") else None)
    if cost and n0 and ca:
        return cost / (n0 * float(ca)), "order_from_cost"
    if p.get("entry_session"):
        fx = _usdkrw_on(str(p["entry_session"]))
        if fx:
            return fx, "entry_day_close"
    ep = float(p.get("entry_price") or 0)
    if cost and n0 and ep:
        print(f"  ⚠️ {p.get('ticker')} 진입 환율 근사(cost_krw÷체결가) — 오차 큼")
        return cost / (n0 * ep), "cost_krw_approx"
    return None, ""


def _close_krw(p: dict, filled: int, px: float, fx1: float | None = None) -> dict:
    """청산 원화 손익(12-02 운영자 "진행해" — 회계 대조에서 청산 행에 원화·환율·수수료가 없던 결함).
    진입 환율은 _entry_fx 우선순위. pnl_krw = 원화 회수 − 원화 투입 − 수수료(편도 FEE_ONE_WAY 양쪽, 추정).
    실패하면 None — 기록은 막지 않는다."""
    ep = float(p.get("entry_price") or 0)
    fx0, src = _entry_fx(p)
    fx1 = fx1 if fx1 is not None else _usdkrw_or_none()
    if not (ep and fx0 and fx1):
        return {"fx_exit": fx1, "pnl_krw": None}
    krw_in, krw_out = filled * ep * float(fx0), filled * px * fx1
    fee = (krw_in + krw_out) * FEE_ONE_WAY
    return {"fx_entry_used": round(float(fx0), 2), "fx_entry_source": src, "fx_exit": round(fx1, 2),
            "pnl_usd": round(filled * (px - ep), 2), "fee_krw_est": round(fee),
            "fx_pnl_krw": round(filled * px * (fx1 - float(fx0))), "pnl_krw": round(krw_out - krw_in - fee)}


def cmd_reconcile() -> int:
    import yfinance as yf
    rows = _read(LEDGER)
    done = {r["order_no"] for r in rows if r.get("kind") == "fill"}
    todo = [r for r in rows if r.get("kind") == "order" and r.get("success") and r.get("order_no")
            and r["order_no"] not in done]
    if not todo:
        print("[T1 live] 확인할 주문 없음"); return 0
    kis, token = _kis()
    pos = _positions()
    out = []
    for o in todo:
        f = kis.get_order_fill_us(token, o["order_no"], o["ticker"], o.get("at", ""))
        filled = int((f or {}).get("filled_qty") or 0)
        if f is None or (filled == 0 and o.get("session") == str(_today_et())):
            continue                           # 아직 결과 없음 — 다음 실행에서
        px = float(f.get("fill_price") or 0)
        try:                                   # 공식 시가 조회 실패가 체결 기록 전체를 막지 않게(리뷰 M4)
            bars = yf.download(o["ticker"], start=o["session"], progress=False, auto_adjust=False)
            off_open = float(bars["Open"].values.ravel()[0]) if len(bars) else float("nan")
        except Exception:  # noqa: BLE001
            off_open = float("nan")
        bp = (px / off_open - 1) * 1e4 if filled and off_open == off_open and off_open > 0 else None
        out.append({"kind": "fill", "order_no": o["order_no"], "ticker": o["ticker"], "side": o["side"],
                    "filled_qty": filled, "fill_price": px, "official_open": off_open, "slip_bp_vs_open": bp,
                    "at": _now_iso()})
        p = pos.get(o["ticker"], {})
        if o["side"] == "buy":
            if filled > 0:
                out.append({**p, "kind": "position", "status": "OPEN", "filled_qty": filled, "entry_price": px,
                            "fx_entry": _usdkrw_or_none(), "at": _now_iso()})
            else:                              # 거부와 미체결을 가른다(11-16) — 거부는 주문 응답이 '전송 완료'라 여기서만 보인다
                raw = (f or {}).get("raw") or {}
                rejected = "거부" in str(raw.get("prcs_stat_name") or "")
                reason = str(raw.get("rjct_rson_name") or raw.get("rjct_rson") or "")[:200]
                out.append({**p, "kind": "position", "status": "CLOSED",
                            "close_reason": "loo_rejected" if rejected else "loo_unfilled",
                            "reject_reason": reason or None, "at": _now_iso()})
                if rejected:
                    _telegram(f"⚠️ T1 매수 거부 {o['ticker']} x{o.get('qty')} 한도 ${o.get('limit')} — {reason or '사유 없음'}")
        elif filled > 0:
            ret = (px / float(p.get("entry_price") or px) - 1) if p else None
            remaining = int(p.get("filled_qty") or filled) - filled
            out.append({**p, "kind": "position", "status": "OPEN" if remaining > 0 else "CLOSED",   # 부분 체결(리뷰 M2)
                        "filled_qty": max(remaining, 0), "close_reason": None if remaining > 0 else "moo_exit",
                        "exit_price": px, "gross_ret": ret, **_close_krw(p, filled, px), "at": _now_iso()})
        print(f"  {o['side']} {o['ticker']} 체결 {filled}주 @ {px} (공식 시가 {off_open:.2f}, 차이 {bp if bp is None else round(bp, 1)}bp)")
    _append(out)
    return 0


def realized_closes(rows: list[dict], fx_on=None, month: str | None = None) -> list[dict]:
    """만기 청산(moo_exit) 원화 실현 목록 — 리포트용(12-04 커맨드센터: 월보가 T1을 없는 kind='close'로 읽어 늘 0이었다).
    청산 세션 = 진입 뒤 마지막 매도 주문 세션(ET). 원화 손익 우선순위: pnl_correction 보정값 → 원 행 pnl_krw →
    (12-02 이전 청산이라 원화 필드가 없으면) _close_krw 재계산(청산 환율 = 청산 세션 KRW=X 종가). 원본값은 pnl_krw_original로 병기."""
    fx_on = fx_on or _usdkrw_on
    corr = {(r.get("ticker"), r.get("entry_session")): r for r in rows if r.get("kind") == "pnl_correction"}
    sells = {r["order_no"]: r for r in rows if r.get("kind") == "order" and r.get("side") == "sell" and r.get("order_no")}
    last: dict[str, dict] = {}
    out = []
    for r in rows:
        if r.get("kind") != "position":
            continue
        prev, last[r["ticker"]] = last.get(r["ticker"]), r
        if not (r.get("status") == "CLOSED" and r.get("close_reason") == "moo_exit" and r.get("exit_price")
                and (prev or {}).get("status") != "CLOSED"):
            continue
        d0 = str(r.get("entry_session") or "")
        fills = [f for f in rows if f.get("kind") == "fill" and f.get("side") == "sell" and f.get("ticker") == r["ticker"]
                 and str(sells.get(f.get("order_no"), {}).get("session", "")) > d0]
        exit_s = max((str(sells[f["order_no"]]["session"]) for f in fills), default=None)
        if month and str(exit_s or "")[:7] != month:      # 그 달만 — 다른 달 청산 환율 조회를 하지 않게
            continue
        sold = sum(int(f.get("filled_qty") or 0) for f in fills) or int(r.get("qty") or 0)
        c = corr.get((r["ticker"], r.get("entry_session")))
        rec = {"ticker": r["ticker"], "entry_session": d0, "exit_session": exit_s, "qty": sold,
               "gross_ret": r.get("gross_ret"), "pnl_krw_original": r.get("pnl_krw")}
        if c and c.get("pnl_krw_corrected") is not None:
            rec.update(pnl_krw=c["pnl_krw_corrected"], source="pnl_correction", fx_entry_source=c.get("fx_entry_corrected_source"))
        elif r.get("pnl_krw") is not None:
            rec.update(pnl_krw=r["pnl_krw"], source="ledger", fx_entry_source=r.get("fx_entry_source"))
        else:
            fx1 = fx_on(exit_s) if exit_s else None
            k = _close_krw(r, sold, float(r["exit_price"]), fx1=fx1) if fx1 else {"pnl_krw": None}
            rec.update(pnl_krw=k.get("pnl_krw"), source="recomputed", fx_entry_source=k.get("fx_entry_source"),
                       fx_exit=k.get("fx_exit"))
        out.append(rec)
    return out


def cmd_fx_correct(dry: bool) -> int:
    """12-04: 근사 진입 환율(cost_krw_approx)로 기록된 CLOSED 행의 원화 손익 보정. 원장 원본은 건드리지 않고
    kind=pnl_correction 행을 덧붙인다(같은 티커·진입 세션에 이미 있으면 건너뜀). 청산 환율은 원 행의 fx_exit 그대로."""
    rows = _read(LEDGER)
    done = {(r.get("ticker"), r.get("entry_session")) for r in rows if r.get("kind") == "pnl_correction"}
    out = []
    for p in rows:
        if not (p.get("kind") == "position" and p.get("status") == "CLOSED" and p.get("fx_entry_source") == "cost_krw_approx"
                and p.get("exit_price") and p.get("fx_exit") and p.get("pnl_usd") is not None):
            continue
        key = (p["ticker"], p.get("entry_session"))
        if key in done:
            continue
        ep, px = float(p["entry_price"]), float(p["exit_price"])
        filled = round(float(p["pnl_usd"]) / (px - ep)) if px != ep else int(p.get("qty") or 0)
        base = {k: v for k, v in p.items() if k not in ("fx_entry_used", "fx_entry_source")}
        c = _close_krw(base, filled, px, fx1=float(p["fx_exit"]))
        if c.get("pnl_krw") is None or c.get("fx_entry_source") == "cost_krw_approx":
            print(f"  {p['ticker']} 보정 불가(진입 환율 출처 없음)"); continue
        out.append({"kind": "pnl_correction", "ticker": p["ticker"], "entry_session": p.get("entry_session"),
                    "filled_qty": filled, "fx_entry_original": p.get("fx_entry_used"),
                    "fx_entry_corrected": c["fx_entry_used"], "fx_entry_corrected_source": c["fx_entry_source"],
                    "fx_exit": c["fx_exit"], "fee_krw_est_corrected": c["fee_krw_est"],
                    "fx_pnl_krw_corrected": c["fx_pnl_krw"], "pnl_krw_original": p.get("pnl_krw"),
                    "pnl_krw_corrected": c["pnl_krw"], "at": _now_iso()})
        done.add(key)
        print(f"  {p['ticker']} 진입 환율 {p.get('fx_entry_used')} → {c['fx_entry_used']}({c['fx_entry_source']}), "
              f"원화 손익 {p.get('pnl_krw'):,} → {c['pnl_krw']:,}")
    if not out:
        print("[T1 live] 보정할 청산 행 없음"); return 0
    if not dry:
        _append(out)
    return 0


from live_lane_common import slip_line, slip_stats  # noqa: E402,F401 — 11-17 레인 공통으로 옮김(카나리아와 공유)


def cmd_status() -> int:
    enabled, cfg = _env_gate()
    pos = _positions()
    rows = _read(LEDGER)
    print(f"[T1 live] enabled={enabled} flag={cfg['enabled_flag']!r} 두소스불일치={cfg['mismatch']} 격리={_isolation_gate()}")
    print(f"  보유 {sum(1 for p in pos.values() if p.get('status') == 'OPEN')} · 종료 {sum(1 for p in pos.values() if p.get('status') == 'CLOSED')}")
    for line in slip_line(rows):
        print(line)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["buy", "sell", "reconcile", "status", "fx-correct"])
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    return {"buy": lambda: cmd_buy(a.dry), "sell": lambda: cmd_sell(a.dry),
            "reconcile": cmd_reconcile, "status": cmd_status, "fx-correct": lambda: cmd_fx_correct(a.dry)}[a.cmd]()


if __name__ == "__main__":
    raise SystemExit(main())
