# -*- coding: utf-8 -*-
"""KR 자사주 canary — 소액 실운영 (2026-09-30 운영자 지시 "다하고! 진행해", 권한 승인 후 작성).

규칙은 쉐도우 원장(tools/buyback_shadow.py, data/shadow/kr_buyback_shadow.jsonl)의 채택 행을 그대로 따른다:
자기주식 직접취득결정, 취득 주식 ≥ 발행주식 1%, dvol20 ≥ 5억(Y1 ≥20억 / L1_lowliq 5~20억) → 다음 거래일 시가 진입, 5세션 보유.
근거: docs/reports/kr_event_20260930.md (OOS h5 +2.29% t 3.34, 저유동 L1 +2.12% t 2.66, 2024 밸류업 편중).
목적은 수익보다 **실체결 + 전략 동시 검증**이다. 손실은 작게 묶는다.

**실주문 도구다.** 켜기 조건(전부 충족해야 주문):
  1. KR_BUYBACK_CANARY_ENABLED=true 가 .env.live 와 config/v2_start_config.json(env_overrides) 두 곳 모두에 있다.
  2. 봇 격리 계약: risk_manager.ISOLATED_STRATEGY_SOURCES 에 kr_buyback_canary (봇이 이 종목을 팔지 않음).
  3. 금액 게이트: 건당 KR_BUYBACK_CANARY_ORDER_KRW(기본 10만) · 동시 KR_BUYBACK_CANARY_MAX_OPEN(기본 2)
     · 누적 실현손실 한도 KR_BUYBACK_CANARY_LOSS_LIMIT_KRW(기본 5만) — 한도 도달 시 신규 매수 자동 중단(fail-closed).
  4. 이미 계좌에 있는 종목(코어 ETF 등)은 사지 않는다. 원화 주문가능현금이 모자라면 건너뛴다.

명령 (운영 파이썬 — kis_api 필요)
  reserve_buy  전날 저녁(KST 18:45, 자사주 KR 스캔 18:30 뒤). 다음 영업일이 진입일인 채택 행을 KIS 예약주문으로 시가 시장가 매수
             예약(2026-11-24) — 아침에 PC가 꺼져 있거나 KIS 응답이 깨져도 산다. 원장 행 kind=resv_buy + OPEN 포지션(봇 격리 보호).
             예약 창(15:40~23:40·00:10~07:30) 밖이면 아무것도 안 하고 아침 buy에 맡긴다.
  buy        장전(KST 08:40·08:50 두 번 — 종목 단위 멱등, 자사주 KR 스캔 08:30 뒤). ① 오늘 전송될 예약 매수의 처리결과부터: 전송됨 → 주문 행만 기록 /
             거부·취소 → 일반 매수로 대체 / 미처리·조회 실패 → 일반 매수 안 냄(이중 매수 방지).
             ② 예약에 안 걸린 오늘 진입 채택 행(아침 스캔에서 처음 잡힌 것 등)을 dvol 큰 순으로 시장가 매수
             → 08:30~09:00 장전 동시호가에 접수돼 09:00 시가에 체결된다. 접수 불명이면 브로커 조회 후 1회 재시도.
  sell       장전(KST 08:41·09:10). 진입 후 5번째 세션이 된 보유를 시장가 매도(같은 방식으로 시가 체결).
             예약매도가 있으면 처리결과부터: 전송됨 → 일반 매도 안 냄 / 거부·취소 → 일반 매도 / 미처리(09:05 전) → 09:10 재확인
             / 조회 실패 → 매도 안 냄(rc 3).
  reconcile  장 마감 후(KST 16:10). 오늘 주문 체결 확인, 체결가 − 공식 시가(네이버 일봉) 차이 bp 기록, 손익 기록.
             + 4번째 세션 저녁에 다음 영업일(만기) 시가 시장가 매도 예약(KIS 예약주문, 2026-10-21 A1) + unknown 주문 되짚기
             + 만기 지연 탐지(rc 3).
  reserve_sell  수동 — 다음 영업일이 만기인 보유분을 지금 예약 매도.
  status     원장 요약.
  --dry      게이트를 통과시키되 주문은 내지 않고 출력만.
원장: data/shadow/kr_buyback_canary_live.jsonl — risk_manager.kr_buyback_canary_manifest()가 봇 귀속 복원에 쓴다.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from live_lane_common import (KST as _KST, absorb_transmitted_resv_rows, active_resv, cancel_orphan_resv,  # noqa: E402
                              check_resv, classify_resv_row, fill_pending, find_resv_row, holdings_shortfall,
                              kr_order_window, kr_resv_window, live_resv_buys, live_sell_order_exists, notify,
                              orphan_resv_candidates,
                              order_state, place_buy_with_recheck, place_safely, reserve_exit_rows, reserve_safely,
                              resolve_unknown_order_rows, resv_buy_action,
                              resv_exit_decision, resv_rows_to_absorb, resv_target_session, safe_cash_krw,
                              unresolved_unknown_orders)

SHADOW = ROOT / "data" / "shadow" / "kr_buyback_shadow.jsonl"
LEDGER = ROOT / "data" / "shadow" / "kr_buyback_canary_live.jsonl"
START_CFG = ROOT / "config" / "v2_start_config.json"
HOLD = 5
SOURCE = "kr_buyback_canary"
MARKET_BUFFER = 1.30          # 시장가 매수 증거금은 상한가 기준 — 전일 종가 × 1.3까지 현금 확인
MIN_DOWNSIZE_KRW = 100_000    # 현금 부족으로 수량을 줄일 때의 최소 주문 금액(이전 건당 금액)
# 접수 불명 매수를 이만큼 지난 뒤에도 브로커 조회에 없으면 미접수 확정 → 다음 매수 실행(08:50)이 다시 계획.
# 08:40 실행이 DNS 대기(최대 2분)·재확인(15초)으로 늦게 기록해도 08:50에 문턱을 넘도록 5분으로 둔다.
UNKNOWN_BUY_RETRY_AGE_SEC = 300
KEYS = ["KR_BUYBACK_CANARY_ENABLED", "KR_BUYBACK_CANARY_ORDER_KRW", "KR_BUYBACK_CANARY_MAX_OPEN",
        "KR_BUYBACK_CANARY_LOSS_LIMIT_KRW"]
KST = timezone(timedelta(hours=9))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today_kst() -> date:
    return datetime.now(KST).date()


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _append(rows: list[dict]) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")


def _positions(rows: list[dict] | None = None) -> dict[str, dict]:
    cur: dict[str, dict] = {}
    for r in rows if rows is not None else _read(LEDGER):
        if r.get("kind") == "position":
            cur[r["ticker"]] = r
    return cur


def _realized_pnl(rows: list[dict] | None = None) -> float:
    """청산 행을 전부 합산한다(같은 종목을 다시 사도 이전 손실이 빠지지 않게 — 리뷰 M1)."""
    rows = rows if rows is not None else _read(LEDGER)
    return sum(float(r.get("pnl_krw") or 0) for r in rows
               if (r.get("kind") == "position" and r.get("status") == "CLOSED" and r.get("pnl_krw") is not None)
               or r.get("kind") == "close")


def signals_for(day: date, shadow_rows: list[dict]) -> list[dict]:
    """쉐도우 원장의 키별 마지막 행 중 오늘 진입 채택분."""
    last: dict[str, dict] = {}
    for r in shadow_rows:
        if r.get("key"):
            last[r["key"]] = r
    return [r for r in last.values() if r.get("qualifies") and r.get("entry_date") == day.isoformat()
            and r.get("rule") in ("Y1", "L1_lowliq") and r.get("stock_code") and r.get("close_D")]


def sessions_since(entry: str, today: date) -> int:
    """entry(진입 세션)부터 today까지 지난 세션 수 — today가 진입+N번째 세션이면 N.
    today가 휴장일이면 today 이전 세션까지만 센다(10-09 한글날에 다음 세션을 미리 세어 만기 매도를 낸 버그)."""
    from buyback_shadow import kr_next_session
    d, n = date.fromisoformat(entry), 0
    while (nxt := kr_next_session(d)) <= today:
        d = nxt
        n += 1
    return n


# ------------------------------------------------------------------ gates
def _env_gate() -> tuple[bool, dict]:
    from dotenv import dotenv_values
    envfile = dotenv_values(str(ROOT / ".env.live"))
    try:
        overrides = (json.loads(START_CFG.read_text(encoding="utf-8")).get("env_overrides") or {})
    except (OSError, ValueError):
        overrides = {}
    a = {k: str(envfile.get(k, "")).strip() for k in KEYS}
    b = {k: str(overrides.get(k, "")).strip() for k in KEYS}
    mismatch = {k: (a[k], b[k]) for k in KEYS if a[k] != b[k]}
    enabled = a["KR_BUYBACK_CANARY_ENABLED"].lower() == "true" and not mismatch
    cfg = {"order_krw": float(a["KR_BUYBACK_CANARY_ORDER_KRW"] or 100_000),
           "max_open": int(a["KR_BUYBACK_CANARY_MAX_OPEN"] or 2),
           "loss_limit": float(a["KR_BUYBACK_CANARY_LOSS_LIMIT_KRW"] or 50_000),
           "mismatch": mismatch, "enabled_flag": a["KR_BUYBACK_CANARY_ENABLED"]}
    return enabled, cfg


def _isolation_gate() -> bool:
    import risk_manager
    return SOURCE in risk_manager.ISOLATED_STRATEGY_SOURCES


def _bot_has_isolation() -> tuple[bool, str]:
    """실행 중인 봇이 canary 격리 코드(risk_manager/trading_bot 09-30 수정)를 싣고 떴는가 — 아니면 봇이 canary
    종목을 일반 포지션으로 보고 청산할 수 있으므로 매수를 거부한다(fail-closed)."""
    pid = ROOT / "state" / "live_trading_bot.pid"
    try:
        started = datetime.fromisoformat(json.loads(pid.read_text(encoding="utf-8"))["started_at"])
    except (OSError, ValueError, KeyError) as exc:
        return False, f"봇 PID 파일 읽기 실패: {exc}"
    code_mtime = max((ROOT / f).stat().st_mtime for f in ("risk_manager.py", "trading_bot.py"))
    if started.timestamp() < code_mtime:
        return False, f"봇 시작 {started:%m-%d %H:%M} < 격리 코드 수정 — 봇 재시작 필요"
    return True, f"봇 시작 {started:%m-%d %H:%M}"


def _kis():
    from dotenv import load_dotenv
    load_dotenv(str(ROOT / ".env.live"), override=True)
    import kis_api
    if getattr(kis_api, "IS_PAPER", True):
        raise SystemExit("[canary] KR이 모의투자 모드 — 중단")
    return kis_api, kis_api.get_access_token(market="KR")


NON_MARKET_METHODS = frozenset({"tender", "gift", "offmarket"})   # buyback_shadow.kr_aq_method — unknown은 거르지 않는다


def plan_buys(sigs: list[dict], cfg: dict, open_pos: dict, held: set, cash: float,
              realized: float) -> tuple[list[dict], list[str]]:
    """순수 함수 — 주문 계획과 건너뛴 사유."""
    notes: list[str] = []
    if realized <= -cfg["loss_limit"]:
        return [], [f"누적 실현손실 {realized:,.0f}원 ≤ −{cfg['loss_limit']:,.0f} — 신규 매수 중단"]
    room = cfg["max_open"] - len(open_pos)
    plans: list[dict] = []
    for s in sorted(sigs, key=lambda r: -float(r.get("dvol20_D") or 0)):
        tk = str(s["stock_code"]).strip()
        meth = s.get("aq_method") or "unknown"
        if meth in NON_MARKET_METHODS:
            # 11-27 운영자 승인: 장내 매수가 아닌 취득은 레인 메커니즘(회사의 장내 매수 수요) 밖 — 슬롯을 쓰기 전에 거른다.
            notes.append(f"{tk}: 비장내 취득({meth}: {str(s.get('aq_mth') or '')[:30]})"); continue
        if room <= 0:
            notes.append(f"{tk}: 슬롯 가득"); continue
        if tk in held or tk in open_pos:
            notes.append(f"{tk}: 이미 보유"); continue
        px = float(s["close_D"])
        qty = int(math.floor(cfg["order_krw"] / px))
        if qty < 1:
            notes.append(f"{tk}: 1주({px:,.0f}원)가 건당 한도 초과"); continue
        need = qty * px * MARKET_BUFFER
        if need > cash:
            # 11-23 건당 40만 확대: 현금이 모자라면 살 수 있는 수량으로 줄인다(줄인 금액이 MIN_DOWNSIZE_KRW 미만이면 건너뜀).
            q2 = int(math.floor(cash / (px * MARKET_BUFFER)))
            if q2 < 1 or q2 * px < MIN_DOWNSIZE_KRW:
                notes.append(f"{tk}: 주문가능현금 부족({cash:,.0f} < {need:,.0f})"); continue
            qty, need = q2, q2 * px * MARKET_BUFFER
        cash -= need
        room -= 1
        plans.append({"ticker": tk, "name": s.get("corp_name"), "qty": qty, "close_D": px, "rule": s.get("rule"),
                      "rcept_no": s.get("rcept_no"), "ratio": s.get("ratio"), "cost_krw": round(qty * px)})
    return plans, notes


def skip_rows(notes: list[str], sig_tickers: set[str], session: str) -> list[dict]:
    """plan_buys 건너뜀 문구 → 원장 skip 행. "종목: 사유"는 종목 행, 그 밖(손실 한도 등)은 세션 행(ticker 없음)."""
    out = []
    for n in notes:
        tk, sep, why = n.partition(":")
        tk = tk.strip()
        row = {"kind": "skip", "session": session, "reason": (why if sep else n).strip(), "at": _now_iso()}
        if sep and tk in sig_tickers:
            row["ticker"] = tk
        out.append(row)
    return out


# ------------------------------------------------------------------ buy
def _buy_gates(dry: bool) -> tuple[int | None, dict]:
    """매수·예약 매수 공통 게이트. (종료 코드 또는 None, cfg)."""
    enabled, cfg = _env_gate()
    if not dry and not enabled:
        print(f"[canary] 꺼짐 — flag={cfg['enabled_flag']!r} 두소스불일치={cfg['mismatch']}"); return 0, cfg
    if not _isolation_gate():
        print("[canary] 봇 격리 계약(kr_buyback_canary) 없음 — 주문 거부(fail-closed)"); return 2, cfg
    bot_ok, bot_msg = _bot_has_isolation()
    if not dry and not bot_ok:
        print(f"[canary] {bot_msg} — 주문 거부(fail-closed)"); return 2, cfg
    return None, cfg


# 12-01: 일시 사유 건너뜀은 '처리 완료'가 아니다 — 같은 날 장전 창 안의 다음 실행이 다시 판단한다.
# 11-25 01:10 재부팅 보충 실행이 남긴 late_run이 08:40 정상 실행의 제일기획 매수를 막았다(logs/canary/buy.log).
# 재평가해도 이중 매수는 없다: 건너뜀은 주문을 내지 않았다는 기록이고, 주문·예약·접수 불명은 아래에서 그대로 센다.
# 장전 창 밖 실행은 kr_order_window가 주문을 막고 late_run만 다시 쓴다(추격 매수 없음).
TRANSIENT_SKIP_PREFIXES = ("late_run", "주문가능현금 부족", "슬롯 가득")


def is_transient_skip(reason) -> bool:
    return str(reason or "").strip().startswith(TRANSIENT_SKIP_PREFIXES)


def handled_tickers(rows: list[dict], session: str) -> set[str]:
    """그 세션에 이미 처리한 종목 — 매수 주문 행·종목 건너뜀 행·살아 있거나 접수된 예약 매수. 재실행·아침 실행이 같은 종목을 또 내지 않게."""
    out = set()
    # 미접수로 종결된 예약(resv_buy_resolved result=not_submitted)은 처리한 것이 아니다 — 다시 예약·매수할 수 있어야 한다
    void = {r.get("ref_at") for r in rows if r.get("kind") == "resv_buy_resolved" and r.get("result") == "not_submitted"}
    # 미접수로 확정된 접수 불명 매수(order_resolved not_found)도 처리한 것이 아니다 — 다음 매수 실행이 다시 계획한다
    gone = {r.get("ref_at") for r in rows if r.get("kind") == "order_resolved" and r.get("side") == "buy"
            and r.get("result") == "not_found"}
    for r in rows:
        k = r.get("kind")
        if ((k == "order" and r.get("side") == "buy" and r.get("session") == session
             and not (r.get("state") == "unknown" and not r.get("order_no") and r.get("at") in gone))
                or (k == "skip" and r.get("session") == session and r.get("ticker")
                    and not is_transient_skip(r.get("reason")))
                or (k == "resv_buy" and r.get("target_session") == session and r.get("state") in ("ok", "unknown")
                    and r.get("at") not in void)):
            out.add(str(r.get("ticker")))
    return out


def _settle_resv_buys(rows: list[dict], kis, token, *, morning: bool) -> tuple[list[dict], list[str]]:
    """예약 매수 처리결과 반영(11-24). 전송됨 → 주문 행(체결은 reconcile fill 루프) / 거부·취소 → 장전이면 일반 매수로 대체,
    아니면 포지션 닫음 / 미처리·없음 → 전송일 16:00 전엔 그대로 두고(일반 매수 안 냄), 그 뒤엔 닫는다. 조회 실패는 건너뜀."""
    out, notes = [], []
    pos = _positions(rows)
    for r in live_resv_buys(rows, _today_kst().isoformat()):
        tk, tgt, seq = r["ticker"], str(r.get("target_session") or ""), r.get("rsvn_seq") or "-"
        try:
            brow = find_resv_row(kis, token, r)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"⚠️ {tk} 예약 매수 seq={seq} 처리결과 조회 실패({type(exc).__name__}) — 예약이 살아 있을 수 있어 일반 매수 안 냄")
            continue
        status, detail = classify_resv_row(brow)
        act = resv_buy_action(status, tgt, morning=morning)
        # 접수 응답을 못 받았고 예약번호도 없는 예약이 조회(종목·수량·전송일)에 없다 = 미접수. 그전에는 진입일 아침 내내
        # wait로 남아 그날 매수가 막혔다(11-24 HPSP는 수동 종결). 미접수로 닫고 주문 행을 남기지 않는다 —
        # 이어지는 매수 계획(plan_buys)이 현금·슬롯·손실한도를 다시 보고 일반 매수로 낸다.
        unsent = status == "missing" and r.get("state") == "unknown" and not str(r.get("rsvn_seq") or "").strip()
        if unsent and act == "wait":
            act = "close"
        if act == "close" and status in ("rejected", "cancelled") and kr_order_window("open_auction")[0]:
            act = "wait"                               # 장전 창 안의 대체 매수는 buy 작업만 낸다(정산이 같이 내면 이중 매수)
        if act == "close" and status in ("pending", "missing"):
            # 닫기 전에 그 세션의 실제 매수 주문을 한 번 더 찾는다 — 예약 조회가 어긋났는데 브로커는 체결한 경우
            # 포지션을 닫으면 봇 격리가 풀린다(예약번호 없는 unknown 예약은 종목·수량·날짜로만 매칭된다).
            try:
                truth = kis.find_kr_order_truth_by_session(
                    token, ticker=tk, side="buy", session=tgt.replace("-", ""), qty=int(r.get("qty") or 0),
                    exclude_order_nos=tuple(str(x.get("order_no")).strip() for x in rows
                                            if x.get("kind") == "order" and str(x.get("order_no") or "").strip()))
            except Exception as exc:  # noqa: BLE001
                notes.append(f"⚠️ {tk} 예약 매수 seq={seq} {status} — 당일 주문 조회 실패({type(exc).__name__}), 판정 보류")
                continue
            if truth and truth.get("order_no"):
                status, detail, act = "transmitted", str(truth["order_no"]), "order"
        if unsent and status == "missing":
            status = "not_submitted"
        notes.append(f"{tk} 예약 매수 seq={seq} {tgt} 처리결과 {status} {detail} → {act}")
        if act == "wait":
            continue
        if act == "order":
            out.append({"kind": "order", "session": tgt, "ticker": tk, "side": "buy", "qty": int(r.get("qty") or 0),
                        "order_no": detail, "success": True, "state": "ok", "msg": "resv_transmitted", "via": "resv",
                        "rsvn_seq": r.get("rsvn_seq"), "resv_at": r.get("at"), "at": _now_iso()})
            continue
        if status == "pending" and brow:               # 전송일이 지나도록 미처리 — 뒤늦게 나가지 않게 취소부터
            try:
                res = kis.cancel_reserved_order_kr(token, str(brow.get("rsvn_ord_seq") or r.get("rsvn_seq") or ""),
                                                   str(brow.get("rsvn_ord_orgno") or ""), str(brow.get("rsvn_ord_ord_dt") or ""))
                if not (res or {}).get("success"):
                    notes.append(f"⚠️ {tk} 미처리 예약 매수 seq={seq} 취소 실패: {(res or {}).get('msg')}"); continue
            except Exception as exc:  # noqa: BLE001
                notes.append(f"⚠️ {tk} 미처리 예약 매수 seq={seq} 취소 실패({type(exc).__name__})"); continue
        out.append({"kind": "resv_buy_resolved", "ref_at": r.get("at"), "ticker": tk, "rsvn_seq": r.get("rsvn_seq"),
                    "target_session": tgt, "result": status, "detail": str(detail)[:120], "at": _now_iso()})
        p = pos.get(tk) or {}
        live_pos = p.get("status") == "OPEN" and not p.get("filled_qty")
        if status == "not_submitted":                  # 주문 행 없음 — 처리분에서 빠져 매수 계획이 다시 본다
            if live_pos:
                out.append({**p, "status": "CLOSED", "close_reason": "resv_not_submitted", "pnl_krw": 0, "at": _now_iso()})
            continue
        if act == "fallback" and kr_order_window("open_auction")[0]:
            res = place_buy_with_recheck(kis, token, tk, int(r["qty"]), session=tgt)
            state = order_state(res)
            notes.append(f"{'⚠️ ' if state != 'ok' else ''}{tk} 예약 매수 미전송 — 일반 시장가 매수로 대체: {state} {res.get('msg', '')}")
            out.append({"kind": "order", "session": tgt, "ticker": tk, "side": "buy", "qty": int(r["qty"]),
                        "order_no": res.get("order_no", ""), "success": res.get("success"), "state": state,
                        "msg": res.get("msg", ""), "at": _now_iso()})
            if live_pos:
                out.append({**p, "order_state": state, "at": _now_iso()} if state != "rejected" else
                           {**p, "status": "CLOSED", "close_reason": "rejected", "pnl_krw": 0, "at": _now_iso()})
            continue
        out.append({"kind": "order", "session": tgt, "ticker": tk, "side": "buy", "qty": int(r.get("qty") or 0), "order_no": "",
                    "success": False, "state": "rejected", "msg": f"resv_{status}: {detail}"[:200], "via": "resv", "at": _now_iso()})
        if live_pos:
            out.append({**p, "status": "CLOSED", "close_reason": f"resv_{status}", "pnl_krw": 0, "at": _now_iso()})
    return out, notes


def close_unsubmitted_rows(rows: list[dict]) -> list[dict]:
    """미접수 확정(order_resolved not_found)된 unknown 매수의 포지션을 닫는다(11-24). 그전에는 order_resolved만 남고 포지션은
    체결 수량 없이 OPEN으로 남아 슬롯 하나를 영구히 차지했다(reconcile은 주문번호 있는 주문만 닫는다)."""
    pos = _positions(rows)
    ok = {(r.get("session"), r.get("ticker")) for r in rows
          if r.get("kind") == "order" and r.get("side") == "buy" and r.get("success") and r.get("order_no")}
    out = []
    for r in rows:
        if r.get("kind") != "order_resolved" or r.get("side") != "buy" or r.get("result") != "not_found":
            continue
        p = pos.get(r.get("ticker"))
        if (p and p.get("status") == "OPEN" and not p.get("filled_qty") and p.get("entry_session") == r.get("session")
                and (r.get("session"), r.get("ticker")) not in ok):
            pos[r["ticker"]] = {**p, "status": "CLOSED", "close_reason": "not_submitted", "pnl_krw": 0, "at": _now_iso()}
            out.append(pos[r["ticker"]])
    return out


def _order_and_position_rows(p: dict, session: str, res: dict) -> list[dict]:
    state = order_state(res)
    return ([{"kind": "order", "session": session, "ticker": p["ticker"], "side": "buy", "qty": p["qty"],
              "order_no": res.get("order_no", ""), "success": res.get("success"), "state": state,
              "msg": res.get("msg", ""), "at": _now_iso()}]
            + ([{"kind": "position", "ticker": p["ticker"], "name": p["name"], "status": "OPEN",
                 "entry_session": session, "qty": p["qty"], "cost_krw": p["cost_krw"], "rule": p["rule"],
                 "rcept_no": p["rcept_no"], "source": SOURCE, "order_state": state, "at": _now_iso()}]
               if state != "rejected" else []))        # unknown도 OPEN으로 남겨 봇 청산을 막는다(리뷰 H3)


def cmd_buy(dry: bool) -> int:
    rc, cfg = _buy_gates(dry)
    if rc is not None:
        return rc
    today = _today_kst()
    rows = _read(LEDGER)
    kis = token = None
    if not dry and live_resv_buys(rows, today.isoformat()):   # 11-24: 저녁에 건 예약 매수 처리결과부터
        kis, token = _kis()
        rec, notes = _settle_resv_buys(rows, kis, token, morning=True)
        for n in notes:
            print(f"[canary] {n}")
        if rec:
            _append(rec); rows = _read(LEDGER)
        warn = [n for n in notes if n.startswith("⚠️")]
        if warn:
            notify("⚠️ 캐너리 예약 매수 확인 필요\n" + "\n".join(warn[:6]), "canary")
    if not dry and any(o.get("side") == "buy" and o.get("session") == today.isoformat()
                       for o in unresolved_unknown_orders(rows)):
        # 매수 재제출의 단일 소유자(11-24 저녁): 앞선 실행(08:40)의 접수 불명 매수가 충분히 지난 뒤에도 브로커에 없으면
        # 미접수로 확정하고 포지션을 닫는다 → 아래 계획이 그 종목을 다시 본다. 브로커에 있으면 주문번호만 복구한다.
        if kis is None:
            kis, token = _kis()
        rec, notes = resolve_unknown_order_rows(kis, token, rows, buy_min_age_sec=UNKNOWN_BUY_RETRY_AGE_SEC)
        for n in notes:
            print(f"[canary] {n}")
        if rec:
            _append(rec); rows = _read(LEDGER)
        rec = close_unsubmitted_rows(rows)
        if rec:
            _append(rec); rows = _read(LEDGER)
    all_sigs = signals_for(today, _read(SHADOW))
    if not all_sigs:
        print(f"[canary] 오늘({today}) 진입 채택 신호 없음"); return 0
    done = handled_tickers(rows, today.isoformat())
    sigs = [s for s in all_sigs if str(s["stock_code"]).strip() not in done]
    if not sigs:
        print(f"[canary] 오늘 신호 {len(all_sigs)}건 모두 이미 처리(주문·예약·건너뜀) — 멱등 종료"); return 0
    open_pos = {t: p for t, p in _positions(rows).items() if p.get("status") == "OPEN"}
    if dry:
        held, cash = set(), 10 ** 9
    else:
        if kis is None:
            kis, token = _kis()
        bal = kis.get_balance(token, market="KR", force_refresh=True)
        held = {str(s.get("ticker") or "").strip() for s in bal.get("stocks", [])}
        cash = safe_cash_krw(bal)                      # 미결제 매수 반영(리뷰 H2)
    plans, notes = plan_buys(sigs, cfg, open_pos, held, cash, _realized_pnl(rows))
    for n in notes:
        print("  건너뜀", n)
    if not dry:                                        # 건너뜀도 원장에 남긴다(11-17) — 수율 점검이 '안 돈 것'과 '계약대로 건너뛴 것'을 가른다
        new_skips = skip_rows(notes, {str(s["stock_code"]).strip() for s in sigs}, today.isoformat())
        # 12-01: 현금 부족 건너뜀은 그날 종목당 한 번 알린다 — 16:30 수율 점검은 이를 '계약대로 건너뜀'으로 보고 넘어가서
        # 운영자가 놓친 신호를 몰랐다. 같은 날 다음 실행(08:50)이 같은 사유로 또 건너뛰어도 다시 알리지 않는다.
        cash_before = {str(r.get("ticker")) for r in rows if r.get("kind") == "skip" and r.get("session") == today.isoformat()
                       and str(r.get("reason") or "").startswith("주문가능현금 부족")}
        cash_new = [r for r in new_skips if r.get("ticker") and str(r.get("reason") or "").startswith("주문가능현금 부족")
                    and str(r["ticker"]) not in cash_before]
        _append(new_skips)
        if cash_new:
            notify(f"⚠️ 캐너리 현금 부족으로 신호 {len(cash_new)}건 건너뜀 {today}\n"
                   + "\n".join(f"{r['ticker']} — {r['reason'][:70]}" for r in cash_new[:6])
                   + "\n(최소 주문 10만원 미만이라 줄여서도 못 삼. 같은 날 장전 창 안 다음 실행이 다시 판단)", "canary")
    win_ok, win_msg = kr_order_window("open_auction")
    if plans and not dry and not win_ok:
        _append([{"kind": "skip", "session": today.isoformat(), "ticker": p["ticker"], "reason": "late_run",
                  "detail": win_msg, "at": _now_iso()} for p in plans])
        print(f"[canary] {win_msg} — 매수 주문 안 냄(시가 진입 계약, 늦은 실행)"); return 0
    bad: list[str] = []
    for p in plans:
        print(f"[canary] {'(dry) ' if dry else ''}시장가 매수 {p['ticker']} {p['name']} x{p['qty']} "
              f"(전일종가 {p['close_D']:,.0f}, 약 {p['cost_krw']:,}원, {p['rule']}, 비율 {float(p['ratio'] or 0) * 100:.2f}%)")
        if dry:
            continue
        res = place_buy_with_recheck(kis, token, p["ticker"], p["qty"], session=today.isoformat())   # 접수 불명 → 조회로 복구만(재제출은 다음 실행)
        _append(_order_and_position_rows(p, today.isoformat(), res))
        if "recovered_after_unknown" in str(res.get("msg")):
            print(f"  ↻ {p['ticker']} 첫 응답 불명 → {order_state(res)}: {res.get('msg')}")
        if order_state(res) == "unknown":
            print(f"  ⚠️ {p['ticker']} 주문 접수 여부 불명 — 브로커 확인 필요: {res.get('msg')}")
        if order_state(res) != "ok":
            bad.append(f"{p['ticker']} {p['name']} x{p['qty']} {order_state(res)} {str(res.get('msg') or '')[:60]}")
    if bad:                                            # 11-24 저녁: 매수 실패를 그 자리에서 알린다(그전엔 16:30 수율 알림까지 몰랐다)
        notify(f"⚠️ 캐너리 매수 {len(bad)}건 실패 {today}\n" + "\n".join(bad[:6])
               + "\n접수 불명은 다음 매수 실행(08:50)이 브로커 조회 뒤 다시 냅니다.", "canary")
        return 3
    return 0


def cmd_reserve_buy(dry: bool) -> int:
    """다음 영업일 진입 신호를 저녁에 예약 매수(11-24). 건너뜀은 원장에 안 남긴다 — 아침 buy가 다시 판단한다(현금·슬롯이 바뀔 수 있다)."""
    rc, cfg = _buy_gates(dry)
    if rc is not None:
        return rc
    now = datetime.now(_KST)
    ok, why = kr_resv_window(now)
    if not ok and not dry:
        print(f"[canary] {why} — 예약 매수 안 냄(아침 buy가 처리)"); return 0
    target = resv_target_session(now).isoformat()
    rows = _read(LEDGER)
    all_sigs = signals_for(date.fromisoformat(target), _read(SHADOW))
    done = handled_tickers(rows, target)
    sigs = [s for s in all_sigs if str(s["stock_code"]).strip() not in done]
    if not sigs:
        print(f"[canary] {target} 진입 신호 {len(all_sigs)}건 중 새로 예약할 것 없음"); return 0
    open_pos = {t: p for t, p in _positions(rows).items() if p.get("status") == "OPEN"}
    kis = token = None
    if dry:
        held, cash = set(), 10 ** 9
    else:
        kis, token = _kis()
        bal = kis.get_balance(token, market="KR", force_refresh=True)
        held = {str(s.get("ticker") or "").strip() for s in bal.get("stocks", [])}
        cash = safe_cash_krw(bal)
    plans, notes = plan_buys(sigs, cfg, open_pos, held, cash, _realized_pnl(rows))
    for n in notes:
        print("  예약 안 함(아침 재판단)", n)
    bad: list[str] = []
    for p in plans:
        print(f"[canary] {'(dry) ' if dry else ''}{target} 시가 시장가 매수 예약 {p['ticker']} {p['name']} x{p['qty']} "
              f"(종가 {p['close_D']:,.0f}, 약 {p['cost_krw']:,}원, {p['rule']})")
        if dry:
            continue
        res = reserve_safely(kis, p["ticker"], p["qty"], 0, "buy", token)
        state = order_state(res)
        print(f"  예약 {state} seq={res.get('rsvn_seq') or '-'} {res.get('msg', '')}")
        if state != "ok":
            bad.append(f"{p['ticker']} {p['name']} x{p['qty']} {state} {str(res.get('msg') or '')[:60]}")
        _append([{"kind": "resv_buy", "ticker": p["ticker"], "side": "buy", "qty": p["qty"],
                  "rsvn_seq": str(res.get("rsvn_seq") or ""), "success": res.get("success"), "state": state,
                  "msg": str(res.get("msg") or "")[:200], "placed_session": now.date().isoformat(),
                  "target_session": target, "at": _now_iso()}]
                + ([{"kind": "position", "ticker": p["ticker"], "name": p["name"], "status": "OPEN",
                     "entry_session": target, "qty": p["qty"], "cost_krw": p["cost_krw"], "rule": p["rule"],
                     "rcept_no": p["rcept_no"], "source": SOURCE, "order_state": f"resv_{state}", "at": _now_iso()}]
                   if state != "rejected" else []))    # 접수된(또는 불명) 예약은 체결 전에 OPEN 포지션으로 봇 격리 보호
    if bad:
        notify(f"⚠️ 캐너리 예약 매수 {len(bad)}건 실패({target} 진입)\n" + "\n".join(bad[:6])
               + "\n아침 매수 실행(08:40)이 예약 내역을 조회해 없으면 일반 매수로 냅니다.", "canary")
        return 3
    return 0


# ------------------------------------------------------------------ sell
def due_exits(positions: dict[str, dict], today: date) -> list[tuple[str, dict, int]]:
    out = []
    for tk, p in positions.items():
        if p.get("status") != "OPEN" or not p.get("filled_qty"):
            continue
        n = sessions_since(p["entry_session"], today)
        if n >= HOLD:
            out.append((tk, p, n))
    return out


def cmd_sell(dry: bool) -> int:
    # 만기 청산은 ENABLED 플래그와 무관하게 한다 — 플래그는 신규 매수만 막는다. 봇은 격리 때문에 팔지 않으므로
    # 여기서 안 팔면 청산 주체가 없어진다(리뷰 M3).
    if not dry:
        cmd_reconcile()                                # 체결 확인이 빠졌어도 만기 매도가 건너뛰어지지 않게(리뷰 M4)
    today = _today_kst()
    rows = _read(LEDGER)
    due = due_exits(_positions(rows), today)
    if not due:
        print("[canary] 오늘 만기 없음"); return 0
    win_ok, win_msg = kr_order_window("exit")
    kis = token = None                                 # KIS는 실제로 조회·주문할 때만 연다(창 밖이면 호출 없음)
    rc = 0
    for tk, p, n in due:
        if live_sell_order_exists(rows, today.isoformat(), tk):   # 거부·미접수 확정 주문은 브로커에 없으니 재시도(10-30 수리)
            print(f"[canary] {tk} 오늘 매도 주문 이미 있음"); continue
        stale = [r for r in resv_rows_to_absorb(rows, today.isoformat())
                 if r.get("ticker") == tk and r.get("target_session") < today.isoformat()]
        if stale and not dry:                          # 지난 예약이 이미 팔았을 수 있다(10-30 수리)
            print(f"[canary] ⚠️ {tk} 이전 예약 seq={stale[-1].get('rsvn_seq') or '-'}({stale[-1].get('target_session')}) "
                  "처리결과 미확인 — 일반 매도 안 냄"); rc = 3; continue
        resv = active_resv(rows, tk, today.isoformat())
        if resv and not dry:                            # A1: 예약매도 처리결과부터 — 이중 매도 방지
            if kis is None:
                kis, token = _kis()
            try:
                status, detail = check_resv(kis, token, resv)
            except Exception as exc:  # noqa: BLE001
                print(f"[canary] ⚠️ {tk} 예약매도 seq={resv.get('rsvn_seq') or '-'} 처리결과 조회 실패({type(exc).__name__}) — "
                      "예약이 살아 있을 수 있어 일반 매도 안 냄"); rc = 3; continue
            act = resv_exit_decision(status)
            print(f"[canary] {tk} 예약매도 seq={resv.get('rsvn_seq') or '-'} 처리결과 {status} {detail} → {act}")
            if act == "skip":
                _append([{"kind": "order", "session": today.isoformat(), "ticker": tk, "side": "sell", "qty": int(p["filled_qty"]),
                          "order_no": detail, "success": True, "state": "ok", "msg": "resv_transmitted", "via": "resv",
                          "rsvn_seq": resv.get("rsvn_seq"), "at": _now_iso()}])
                continue
            if act == "wait":
                print(f"[canary] {tk} 예약주문 전송 대기 — 09:10 재확인"); continue
            print(f"[canary] {tk} 예약매도 미전송 — 일반 시장가 매도로 대체")
        print(f"[canary] {'(dry) ' if dry else ''}시장가 매도 {tk} x{p['filled_qty']} (진입 {p['entry_session']}, {n}번째 세션)")
        if dry:
            continue
        if not win_ok:
            print(f"[canary] {win_msg} — 만기 매도 보류, 다음 정상 실행에서 매도: {tk}"); continue
        if kis is None:
            kis, token = _kis()
        res = place_safely(kis, tk, int(p["filled_qty"]), 0, "sell", token, market="KR")
        _append([{"kind": "order", "session": today.isoformat(), "ticker": tk, "side": "sell", "qty": int(p["filled_qty"]),
                  "order_no": res.get("order_no", ""), "success": res.get("success"), "state": order_state(res),
                  "msg": res.get("msg", ""), "at": _now_iso()}])
        if order_state(res) != "ok":
            notify(f"⚠️ 캐너리 만기 매도 실패 {tk} x{p['filled_qty']} — {order_state(res)} {str(res.get('msg') or '')[:80]}\n"
                   "다음 매도 실행(09:10)·16:10 정산이 다시 확인합니다.", "canary")
            rc = 3
    return rc


def due_next_session(positions: dict[str, dict], target: date) -> list[tuple[str, dict]]:
    """target 세션이 만기(진입+HOLD 이상)인 보유 — 예약매도 대상."""
    return [(tk, p) for tk, p in positions.items()
            if p.get("status") == "OPEN" and p.get("filled_qty") and sessions_since(p["entry_session"], target) >= HOLD]


def cmd_reserve_sell(dry: bool = False) -> int:
    """다음 영업일이 만기인 보유분을 지금 예약 매도(A1). reconcile이 16:10에 같은 일을 하고, 이 명령은 수동 1회용."""
    rows = _read(LEDGER)
    now = datetime.now(_KST)
    due = due_next_session(_positions(rows), resv_target_session(now))
    if not due:
        print("[canary] 다음 영업일 만기 보유 없음"); return 0
    if dry:
        for tk, p in due:
            print(f"[canary] {reserve_exit_rows(None, None, rows, tk, int(p['filled_qty']), now=now, dry=True)[1]}")
        return 0
    ok, why = kr_resv_window(now)
    if not ok:
        print(f"[canary] {why} — 예약 안 냄"); return 2
    kis, token = _kis()
    rc = 0
    for tk, p in due:
        new, why = reserve_exit_rows(kis, token, rows, tk, int(p["filled_qty"]), now=now)
        print(f"[canary] {why}")
        if new:
            _append(new); rows = _read(LEDGER)
            if new[0]["state"] != "ok":
                rc = 2
    return rc


def _reserve_and_overdue(rows: list[dict], kis=None, token=None) -> int:
    """reconcile 후반부 — ① 다음 영업일 만기분 예약매도 ② 만기 지연 탐지(15:30 이후에도 만기 보유가 OPEN이면 rc 3)."""
    rc = 0
    now = datetime.now(_KST)
    pos = _positions(rows)
    today_s = _today_kst().isoformat()
    open_qty = {t: int(q.get("filled_qty") or 0) for t, q in pos.items() if q.get("status") == "OPEN"}
    if orphan_resv_candidates(rows, today_s, open_qty):  # 청산·수량 변경 뒤 남은 예약 취소(10-30 수리)
        if kis is None:
            kis, token = _kis()
        rec, notes = cancel_orphan_resv(kis, token, rows, today_s, open_qty)
        for n in notes:
            print(f"[canary] {n}")
            if n.startswith("⚠️"):
                rc = 3
        if rec:
            _append(rec); rows = _read(LEDGER)
    if kr_resv_window(now)[0]:
        for tk, p in due_next_session(pos, resv_target_session(now)):
            if kis is None:
                kis, token = _kis()
            new, why = reserve_exit_rows(kis, token, rows, tk, int(p["filled_qty"]), now=now)
            print(f"[canary] 예약매도: {why}")
            if why.startswith("⚠️"):
                rc = 3
            if new:
                _append(new); rows = _read(LEDGER)
                if new[0]["state"] != "ok":
                    rc = 3
    today = _today_kst()
    alerts: list[str] = []
    if now.time() >= datetime.strptime("15:30", "%H:%M").time():
        for tk, p, n in due_exits(pos, today):
            print(f"[canary] ⚠️ 만기 지연 — {tk} x{p['filled_qty']} 진입 {p['entry_session']} {n}번째 세션인데 장 마감까지 OPEN. "
                  "브로커 보유·예약주문 확인 필요")
            alerts.append(f"만기 지연 {tk} x{p['filled_qty']} (진입 {p['entry_session']}, {n}번째 세션)")
            rc = 3
    if now.time() >= datetime.strptime("16:00", "%H:%M").time() and any(open_qty.values()):
        # 원장 보유 ≤ 브로커 보유여야 한다(11-24 저녁, 알림 전용 — 원장은 고치지 않는다). 체결 대사가 끝난 16:00 뒤에만 본다.
        try:
            if kis is None:
                kis, token = _kis()
            short = holdings_shortfall(_positions(_read(LEDGER)),
                                       kis.get_balance(token, market="KR", force_refresh=True).get("stocks", []))
        except Exception as exc:  # noqa: BLE001
            print(f"[canary] 보유 대조 실패({type(exc).__name__}) — 다음 정산에서 재시도")
            short = []
        for s in short:
            print(f"[canary] ⚠️ 보유 불일치 — {s}")
            alerts.append(f"보유 불일치 {s}")
            rc = 3
    if alerts:
        notify("⚠️ 캐너리 정산 확인 필요\n" + "\n".join(alerts[:8]), "canary")
    return rc


# ------------------------------------------------------------------ reconcile
def _official_open(ticker: str, day: str) -> float:
    try:
        from buyback_shadow import naver_daily
        bars = naver_daily(ticker, count=10)
        b = bars.get(day) or bars.get(day.replace("-", ""))
        return float(b[0]) if b else float("nan")
    except Exception:  # noqa: BLE001
        return float("nan")


AUCTION_OBS = ROOT / "data" / "shadow" / "kr_canary_auction_obs.jsonl"
AUCTION_OBS_DEF = ("bar0900 = KIS 당일 1분봉(FHKST03010200) 09:00 봉 거래량·시가. 시가 단일가(동시호가) 체결분과 "
                   "09:00:00~59 연속매매분이 합쳐진 값이라 동시호가 체결량의 상한 → my_share는 동시호가 대비 비중의 하한")


def auction_obs_rows(today: str, ledger_rows: list[dict], shadow_rows: list[dict], done_keys: set,
                     fetch_bar) -> list[dict]:
    """12-05 커맨드센터 위임(관측 전용, 주문 로직 불변): 증액 전 저유동(L1) 시장 충격 반증 조건용.
    오늘 체결된 캐너리 매수·매도(Y1·L1 비교군)와 오늘 진입일인 쉐도우 적격 신호에 대해 09:00 1분봉을 1회 조회해 남긴다.
    fetch_bar(ticker) → {"vol", "open"} 또는 None(재시도 1회 뒤 실패면 null 기록, fail-open)."""
    orders = {r.get("order_no"): r for r in ledger_rows if r.get("kind") == "order" and r.get("order_no")}
    rule = {r["ticker"]: r.get("rule") for r in ledger_rows if r.get("kind") == "position" and r.get("rule")}
    targets = []
    for f in ledger_rows:
        o = orders.get(f.get("order_no"))
        if f.get("kind") != "fill" or not o or o.get("session") != today or not int(f.get("filled_qty") or 0):
            continue
        targets.append(("live", f["ticker"], f.get("side"), int(f["filled_qty"]), float(f.get("fill_price") or 0),
                        rule.get(f["ticker"])))
    for s in shadow_rows:
        if s.get("qualifies") and not s.get("backfill") and str(s.get("entry_date")) == today and s.get("stock_code"):
            targets.append(("shadow", str(s["stock_code"]), "buy", 0, 0.0, s.get("rule")))
    out = []
    for src, tk, side, qty, px, rl in targets:
        key = f"{today}|{src}|{tk}|{side}"
        if key in done_keys:
            continue
        done_keys.add(key)
        bar = None
        for _ in range(2):                              # 1회 + 재시도 1회
            try:
                bar = fetch_bar(tk)
                break
            except Exception:  # noqa: BLE001 — 관측 실패는 매매 흐름을 막지 않는다
                bar = None
        vol = float(bar["vol"]) if bar and bar.get("vol") is not None else None
        op = float(bar["open"]) if bar and bar.get("open") is not None else None
        out.append({"kind": "auction_obs", "key": key, "session": today, "source": src, "ticker": tk, "side": side,
                    "rule": rl, "my_qty": qty, "fill_price": px, "bar0900_vol": vol,
                    "bar0900_value_krw": round(vol * op) if vol is not None and op else None,
                    "my_share_of_bar0900": (qty / vol) if vol and qty else None,
                    "definition": AUCTION_OBS_DEF, "at": _now_iso()})
    return out


_DEFAULT_LEDGER = LEDGER


def _record_auction_obs(kis, token) -> None:
    if LEDGER != _DEFAULT_LEDGER:                       # 테스트가 원장 경로를 바꿔 reconcile을 부를 때 실제 KIS 조회 방지
        return
    try:
        today = _today_kst().isoformat()
        conn = {"kis": kis, "token": token}

        def _bar(tk):
            if conn["kis"] is None:                     # 대상이 있을 때만 접속
                conn["kis"], conn["token"] = _kis()
            df = conn["kis"]._intraday_ohlcv_kr_kis(tk, conn["token"], session_date=today, end_at=f"{today}T09:01:00")
            if df is None or df.empty:
                return None
            hit = df[df["ts"].astype(str).str.contains("09:00:00")]
            if hit.empty:
                return None
            row = hit.iloc[0]
            return {"vol": float(row["volume"]), "open": float(row["open"])}

        done = {r.get("key") for r in _read(AUCTION_OBS)}
        rows = auction_obs_rows(today, _read(LEDGER), _read(SHADOW), done, _bar)
        if rows:
            AUCTION_OBS.parent.mkdir(parents=True, exist_ok=True)
            with AUCTION_OBS.open("a", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            print(f"[canary] 시가 동시호가 관측 {len(rows)}건 기록(null {sum(1 for r in rows if r['bar0900_vol'] is None)})")
    except Exception as exc:  # noqa: BLE001 — 관측 전용, fail-open
        print(f"[canary] 시가 동시호가 관측 실패(무시): {type(exc).__name__}")


def cmd_reconcile() -> int:
    rc = _cmd_reconcile()
    _record_auction_obs(None, None)
    return rc


def _cmd_reconcile() -> int:
    rows = _read(LEDGER)
    kis = token = None
    if unresolved_unknown_orders(rows):                  # A1: 접수 응답을 못 받은 주문을 브로커 당일 체결조회로 되짚는다
        kis, token = _kis()
        rec, notes = resolve_unknown_order_rows(kis, token, rows)
        for n in notes:
            print(f"[canary] {n}")
        if rec:
            _append(rec)
            rows = _read(LEDGER)
    if live_resv_buys(rows, _today_kst().isoformat()):   # 11-24: 예약 매수 처리결과(아침 buy가 안 돈 날 포함)
        if kis is None:
            kis, token = _kis()
        rec, notes = _settle_resv_buys(rows, kis, token, morning=False)   # 정산은 매수를 내지 않는다 — 대체 매수는 buy 작업(08:40·08:50)만
        for n in notes:
            print(f"[canary] {n}")
        if rec:
            _append(rec)
            rows = _read(LEDGER)
    rec = close_unsubmitted_rows(rows)                   # 11-24: 미접수 확정 매수의 빈 포지션을 닫아 슬롯을 돌려준다
    if rec:
        for p in rec:
            print(f"[canary] {p['ticker']} 매수 미접수 확정 — 포지션 닫음(슬롯 반환)")
        _append(rec)
        rows = _read(LEDGER)
    if resv_rows_to_absorb(rows, _today_kst().isoformat()):   # A1: 매도 작업이 안 돈 날의 예약매도 전송분을 흡수
        if kis is None:
            kis, token = _kis()
        rec, notes = absorb_transmitted_resv_rows(kis, token, rows, _today_kst().isoformat())
        for n in notes:
            print(f"[canary] {n}")
        if rec:
            _append(rec)
            rows = _read(LEDGER)
    done = {r["order_no"] for r in rows if r.get("kind") == "fill"}
    todo = [r for r in rows if r.get("kind") == "order" and r.get("success") and r.get("order_no")
            and r["order_no"] not in done]
    if not todo:
        print("[canary] 확인할 주문 없음")
        return _reserve_and_overdue(rows, kis, token)
    if kis is None:
        kis, token = _kis()
    pos = _positions(rows)
    out = []
    for o in todo:
        f = kis.get_order_fill_kr(token, o["order_no"], o["ticker"], o["session"].replace("-", ""))
        filled = int((f or {}).get("filled_qty") or 0)
        if f is None or fill_pending(o, filled, _today_kst().isoformat()):
            continue                                   # 당일 주문은 전량 체결이거나 장이 끝난 뒤(16:00)에만 확정 — 부분체결 뒤 추가 체결 누락 방지
        px = float(f.get("fill_price") or 0)
        off_open = _official_open(o["ticker"], o["session"])
        bp = (px / off_open - 1) * 1e4 if filled and off_open == off_open and off_open > 0 else None
        out.append({"kind": "fill", "order_no": o["order_no"], "ticker": o["ticker"], "side": o["side"],
                    "filled_qty": filled, "fill_price": px, "official_open": off_open, "slip_bp_vs_open": bp,
                    "at": _now_iso()})
        p = pos.get(o["ticker"], {})
        if o["side"] == "buy":
            if filled > 0:
                out.append({**p, "kind": "position", "status": "OPEN", "filled_qty": filled, "entry_price": px,
                            "at": _now_iso()})
            else:
                out.append({**p, "kind": "position", "status": "CLOSED", "close_reason": "unfilled", "pnl_krw": 0,
                            "at": _now_iso()})
        elif filled > 0:
            entry = float(p.get("entry_price") or px)
            gross = (px - entry) * filled
            fee = (px + entry) * filled * 0.00015 + px * filled * 0.0020   # 위탁수수료 근사 + 거래세 — 정확값은 브로커 기간손익으로 대조
            remaining = int(p.get("filled_qty") or filled) - filled
            if remaining > 0:                          # 부분 체결 — 남은 주식은 OPEN으로 유지(리뷰 M2)
                out.append({"kind": "close", "ticker": o["ticker"], "partial": True, "qty": filled,
                            "pnl_krw": round(gross - fee), "at": _now_iso()})
                out.append({**p, "kind": "position", "status": "OPEN", "filled_qty": remaining, "at": _now_iso()})
            else:
                out.append({**p, "kind": "position", "status": "CLOSED", "close_reason": "h5_exit", "exit_price": px,
                            "gross_ret": px / entry - 1, "pnl_krw": round(gross - fee), "at": _now_iso()})
        print(f"  {o['side']} {o['ticker']} 체결 {filled}주 @ {px:,.0f} (공식 시가 {off_open:,.0f}, 차이 "
              f"{bp if bp is None else round(bp, 1)}bp)")
    _append(out)
    return _reserve_and_overdue(_read(LEDGER), kis, token)


def cmd_status() -> int:
    enabled, cfg = _env_gate()
    rows = _read(LEDGER)
    pos = _positions(rows)
    from live_lane_common import slip_line
    print(f"[canary] enabled={enabled} flag={cfg['enabled_flag']!r} 두소스불일치={cfg['mismatch']} 격리={_isolation_gate()}"
          f" 건당 {cfg['order_krw']:,.0f} · 동시 {cfg['max_open']} · 손실한도 {cfg['loss_limit']:,.0f}"
          f" · 봇격리반영={_bot_has_isolation()}")
    print(f"  보유 {sum(1 for p in pos.values() if p.get('status') == 'OPEN')} · 종료 "
          f"{sum(1 for p in pos.values() if p.get('status') == 'CLOSED')} · 누적 실현 {_realized_pnl(rows):,.0f}원")
    for line in slip_line(rows):                       # 11-17: 짝수 건 중앙값 오표시·매수매도 혼합 수리(T1과 같은 결함)
        print(line)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["buy", "reserve_buy", "sell", "reconcile", "reserve_sell", "status"])
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    if a.cmd != "status" and not a.dry:                # 10-30: 아침 DNS 일시 장애로 작업이 죽던 것 — 이름 해석될 때까지 최대 2분 대기
        from net_ready import wait_dns
        wait_dns(["openapi.koreainvestment.com"], tag="canary")
    return {"buy": lambda: cmd_buy(a.dry), "reserve_buy": lambda: cmd_reserve_buy(a.dry), "sell": lambda: cmd_sell(a.dry),
            "reconcile": cmd_reconcile, "reserve_sell": lambda: cmd_reserve_sell(a.dry), "status": cmd_status}[a.cmd]()


if __name__ == "__main__":
    raise SystemExit(main())
