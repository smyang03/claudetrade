# -*- coding: utf-8 -*-
"""격리 실주문 레인 공통 안전장치 (2026-10-05 리뷰 docs/reports/live_tools_review_20261005.md 반영).

- safe_cash_krw: KR orderable_cash는 예수금(dnca_tot_amt)이라 미결제 매수가 빠지지 않는다(H2) → D+1·D+2 중 최소.
- place_safely: place_order 예외(HTTP 500 뒤 복구 실패 등)는 '접수됐는지 모름'이다(H3) → 예외 대신 success=None으로
  돌려주고, 호출 측은 OPEN 포지션 행을 남겨 봇이 그 종목을 일반 포지션으로 청산하지 못하게 한다.
- kr_order_window: PC가 꺼져 있다 켜지면 예약 작업이 StartWhenAvailable로 장외에 몰아 돈다(10-12 20:11 캐너리
  매도 거부 "장운영시간이 아닙니다"). 휴장일·주문 창 밖이면 주문을 내지 않고 다음 정상 실행에 맡긴다.

2026-10-21 A1 — 매도의 PC 의존 제거 (10-20 패닉 ETF 매도 실패: PC 꺼짐 → 17:12 실행 → 보류, 10-21 08:42 DNS 실패 → unknown):
- kr_resv_window / resv_target_session: KIS 국내 예약주문(CTSC0008U) 접수 창 15:40~익일 07:30(23:40~00:10 제외)과
  그 예약이 전송될 영업일.
- reserve_exit_rows: 보유 확인 직후(16:12 reconcile) 다음 영업일 시가 시장가 매도를 예약한다. 원장 행 kind=resv_order.
  이후 08:42 매도 작업은 예약주문 처리결과(odno 전송 / rjct_rson2 거부 / cncl_ord_dt 취소 / 미처리)를 먼저 보고,
  전송됐으면 일반 매도를 내지 않는다(이중 매도 방지). 조회 자체가 실패하면 매도를 내지 않는다(예약이 살아 있을 수 있다).
- resolve_unknown_order_rows: 접수 응답을 못 받은 주문(state unknown, 주문번호 없음)을 당일 주문체결조회로 되짚어
  주문번호를 복구하거나 '브로커에 없음'으로 종결한다 — 10-21 reconcile이 "확인할 주문 없음"으로 지나친 구멍.
"""
from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

KST = timezone(timedelta(hours=9))
KR_ORDER_WINDOWS = {
    "open_auction": (time(8, 30), time(9, 0)),     # 장전 동시호가 — 시가 체결 계약(진입)
    "close_auction": (time(15, 20), time(15, 30)),  # 장 마감 동시호가 — 종가 체결 계약(진입)
    "exit": (time(8, 30), time(15, 30)),            # 만기 청산 — 시가를 놓쳤어도 장중에 팔아 보유가 하루 더 늘지 않게
}
# 예약주문 접수 창(공식 예제 docstring): 15:40 ~ 다음 영업일 07:30, 서버 초기화 23:40~00:10 제외.
KR_RESV_WINDOW = ((time(15, 40), time(23, 40)), (time(0, 10), time(7, 30)))
RESV_TRANSMIT_GRACE = time(9, 5)   # 이 시각 전엔 '미처리'를 전송 대기로 본다(처리일 장 시작 전 일괄 전송)


def _now_kst(now: datetime | None = None) -> datetime:
    return (now or datetime.now(KST)).astimezone(KST)


# 개장 지연일(분) — 11-19 실측: 수능일 08:41 L7 시가 매수 24건이 "장운영시간이 아닙니다"로 전부 거부(정규장 10:00 개장,
# 장 운영 시각 전체가 1시간 뒤로 밀린다). 수능일은 교육부가 매년 정하므로 확정되면 여기에 추가한다.
# 새해 첫 거래일(10:00 개장)은 규칙으로 처리한다(kr_open_delay_min).
KR_DELAYED_OPEN_MIN = {
    "2026-11-19": (60, 60),   # 2027학년도 수능 — 개장·마감 모두 1시간 늦춤 (개장 지연, 마감 지연)
}


def kr_delayed_open_gap(today: date) -> str | None:
    """9~11월인데 올해 11월 개장 지연일(수능)이 표에 없으면 경고 문구 — 미입력이면 그날 08:41 시가 주문이 전량 거부된다.
    월보(매월 1일) 실행 때 텔레그램으로 보낸다 → 9·10·11월 1일 세 번 기회. 날짜는 교육부 발표 확정 후에만 넣는다."""
    if not 9 <= today.month <= 11:
        return None
    if any(k.startswith(f"{today.year}-11-") for k in KR_DELAYED_OPEN_MIN):
        return None
    return (f"⚠️ {today.year}년 수능일(KRX 개장·마감 1시간 지연) 미입력 — tools/live_lane_common.py KR_DELAYED_OPEN_MIN에 "
            f"추가 필요. 빠지면 그날 L7·캐너리 시가 주문이 '장운영시간이 아닙니다'로 전량 거부된다(2026-11-19 24건).")


def kr_session_delay_min(d: date) -> tuple[int, int]:
    """그날 KRX (개장 지연분, 마감 지연분). 수능일은 둘 다 60, 새해 첫 거래일은 개장만 60(마감 15:30 그대로)."""
    if d.isoformat() in KR_DELAYED_OPEN_MIN:
        return KR_DELAYED_OPEN_MIN[d.isoformat()]
    from buyback_shadow import kr_is_session
    if kr_is_session(d) and not any(kr_is_session(date(d.year, 1, 1) + timedelta(days=i))
                                    for i in range((d - date(d.year, 1, 1)).days)):
        return 60, 0
    return 0, 0


def kr_open_delay_min(d: date) -> int:
    return kr_session_delay_min(d)[0]


def _shift(t: time, minutes: int) -> time:
    return (datetime.combine(date(2000, 1, 1), t) + timedelta(minutes=minutes)).time()


def kr_window_bounds(kind: str, d: date) -> tuple[time, time]:
    """open_auction은 개장 지연만큼, close_auction은 마감 지연만큼, exit은 앞은 개장·뒤는 마감 지연만큼 민다."""
    lo, hi = KR_ORDER_WINDOWS[kind]
    o, c = kr_session_delay_min(d)
    if kind == "open_auction":
        return _shift(lo, o), _shift(hi, o)
    if kind == "close_auction":
        return _shift(lo, c), _shift(hi, c)
    return _shift(lo, o), _shift(hi, c)


def kr_order_window(kind: str, now: datetime | None = None) -> tuple[bool, str]:
    """KR 주문을 지금 내도 되는가 — (허용, 사유). 휴장 달력은 buyback_shadow.KR_HOLIDAYS. 개장 지연일은 창을 함께 민다."""
    from buyback_shadow import kr_is_session
    now = _now_kst(now)
    if not kr_is_session(now.date()):
        return False, f"{now.date()} KRX 휴장일"
    lo, hi = kr_window_bounds(kind, now.date())
    if not lo <= now.time() < hi:
        late = kr_open_delay_min(now.date())
        return False, f"주문 창 밖({now:%H:%M} — {kind} {lo:%H:%M}~{hi:%H:%M}{f', 개장 {late}분 지연일' if late else ''})"
    return True, ""


def kr_wait_for_delayed_open(kind: str, now: datetime | None = None, *, lead_min: int = 11,
                             sleep=None) -> str | None:
    """개장 지연일에 평소 시각(예: 08:41)으로 돈 작업을 밀린 창(09:41)까지 재운다. 기다렸으면 안내 문구, 아니면 None.
    평소 날·창 안·창 지난 뒤는 그대로 돌려보낸다(창 밖 판정은 kr_order_window가 한다)."""
    import time as _time
    now = _now_kst(now)
    if not kr_open_delay_min(now.date()):
        return None
    lo, _ = kr_window_bounds(kind, now.date())
    target = datetime.combine(now.date(), _shift(lo, lead_min), tzinfo=KST)
    wait = (target - now).total_seconds()
    if wait <= 0 or wait > 3 * 3600:
        return None
    (sleep or _time.sleep)(wait)
    return f"개장 {kr_open_delay_min(now.date())}분 지연일 — {target:%H:%M}까지 대기 후 진행"


def kr_resv_window(now: datetime | None = None) -> tuple[bool, str]:
    """예약주문 접수 가능 시각인가. 휴장일 저녁에도 접수는 된다(최초 도래 영업일에 전송)."""
    now = _now_kst(now)
    if any(lo <= now.time() < hi for lo, hi in KR_RESV_WINDOW):
        return True, ""
    return False, f"예약주문 창 밖({now:%H:%M} — 15:40~23:40 · 00:10~07:30)"


def resv_target_session(now: datetime | None = None) -> date:
    """지금 접수한 예약주문이 전송될 영업일(최초 도래 영업일)."""
    from buyback_shadow import kr_is_session, kr_next_session
    now = _now_kst(now)
    if now.time() >= time(15, 40):
        return kr_next_session(now.date())
    return now.date() if kr_is_session(now.date()) else kr_next_session(now.date())


def safe_cash_krw(bal: dict) -> float:
    vals = [float(bal.get(k) or 0) for k in ("orderable_cash", "d1_settlement_krw", "d2_settlement_krw")]
    vals = [v for v in vals if v > 0]
    return min(vals) if vals else 0.0


def notify(text: str, tag: str = "lane") -> bool:
    """레인 공통 텔레그램 알림. 예약 작업은 봇 환경을 상속하지 않아 자격을 .env.live에서 직접 읽는다
    (11-24 16:30 수율 알림 첫 실행이 이 누락으로 전송 실패). 실패는 예외 없이 False — 호출 측이 종료 코드에 반영한다."""
    try:
        import sys
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from dotenv import load_dotenv
        load_dotenv(str(root / ".env.live"), override=False)   # override=False — 테스트가 비워 둔 토큰을 되살리지 않는다
        import telegram_reporter as tg
        ok = bool(tg.send(text, parse_mode=None, critical=True))
    except Exception as exc:  # noqa: BLE001
        print(f"[{tag}] 텔레그램 실패: {type(exc).__name__}")
        return False
    if not ok:
        print(f"[{tag}] 텔레그램 전송 실패")
    return ok


def place_safely(kis: Any, ticker: str, qty: int, price: float, side: str, token: Any, **kw) -> dict:
    try:
        res = kis.place_order(ticker, qty, price, side, token, **kw)
        return res if isinstance(res, dict) else {"success": None, "msg": f"unexpected:{type(res).__name__}"}
    except Exception as exc:  # noqa: BLE001 — 접수 여부 불명
        return {"success": None, "order_no": "", "msg": f"unknown:{type(exc).__name__}:{str(exc)[:160]}"}


def place_buy_with_recheck(kis: Any, token: Any, ticker: str, qty: int, *, session: str, waits: tuple = (5, 10),
                           sleep=None, known_order_nos=()) -> dict:
    """KR 시장가 매수 + 접수 불명 처리. **여기서는 다시 내지 않는다**(11-24 저녁 개정).

    접수 불명은 브로커 당일 주문조회로 두 번 확인해 있으면 복구하고, 없으면 unknown 그대로 돌려준다.
    그전에는 조회에 두 번 없으면 여기서 1회 재제출했는데, kis_api._place_order_kr이 이미 HTTP 500에 조회 뒤 1회 재제출을
    하므로 한 번의 매수 시도에 주문 전송이 최대 4회까지 겹쳤다(조회 반영이 늦으면 이중 매수). 예외 종류로 '미전송 확실'을
    가르는 것도 안 된다 — 내부 재제출의 두 번째 전송이 연결 실패로 끝나면 첫 전송(HTTP 500, 접수 불명)이 가려진다.
    재제출의 소유자는 다음 매수 실행(08:50) 하나다: resolve_unknown_order_rows(buy_min_age_sec)로 '충분히 지난 뒤에도
    브로커에 없음'을 확인한 다음 일반 계획으로 다시 낸다."""
    import time as _time
    res = place_safely(kis, ticker, qty, 0, "buy", token, market="KR")
    if order_state(res) != "unknown":
        return res
    first = str(res.get("msg") or "")
    for w in waits:
        (sleep or _time.sleep)(w)
        try:
            truth = kis.find_kr_order_truth_by_session(token, ticker=ticker, side="buy", session=session.replace("-", ""),
                                                       qty=int(qty), exclude_order_nos=tuple(known_order_nos or ()))
        except Exception as exc:  # noqa: BLE001
            return {**res, "msg": f"{first}; recheck_failed:{type(exc).__name__}"}
        if truth and truth.get("order_no"):
            return {"success": True, "order_no": str(truth["order_no"]), "msg": f"recovered_after_unknown; {first}"[:240]}
    return {**res, "msg": f"{first}; not_found_after_recheck(재제출 안 함)"[:240]}


def reserve_safely(kis: Any, ticker: str, qty: int, price: float, side: str, token: Any, **kw) -> dict:
    """예약주문 접수 — place_safely와 같은 계약(예외 → success None). kw는 그대로 넘긴다(조건부지정가 ord_dvsn_cd)."""
    try:
        res = kis.place_reserved_order_kr(ticker, qty, price, side, token, **kw)
        return res if isinstance(res, dict) else {"success": None, "msg": f"unexpected:{type(res).__name__}"}
    except Exception as exc:  # noqa: BLE001
        return {"success": None, "rsvn_seq": "", "msg": f"unknown:{type(exc).__name__}:{str(exc)[:160]}"}


def order_state(res: dict) -> str:
    """ok / rejected / unknown — unknown은 포지션을 OPEN으로 남겨 보호하고 운영자 확인 대상으로 둔다."""
    if res.get("success") is True:
        return "ok"
    if res.get("success") is None:
        return "unknown"
    return "rejected"


# ────────────────────────────────────────────── 예약주문 원장 (kind=resv_order)
def _resolved_resv_refs(rows: list[dict]) -> set:
    return {r.get("ref_at") for r in rows if r.get("kind") == "resv_resolved" and r.get("ref_at")}


def live_resv_rows(rows: list[dict]) -> list[dict]:
    """살아 있는 예약 행 전부(접수 ok·unknown 중 resv_resolved로 닫히지 않은 것)."""
    done = _resolved_resv_refs(rows)
    return [r for r in rows if r.get("kind") == "resv_order" and r.get("state") in ("ok", "unknown") and r.get("at") not in done]


def active_resv(rows: list[dict], ticker: str, target_session: str) -> dict | None:
    """해당 종목·전송일의 살아 있는 예약 행(접수 ok 또는 unknown — unknown도 브로커에 있을 수 있어 살아 있는 것으로 본다).
    10-30: resv_resolved(취소·거부·사라짐 확정)로 닫힌 예약은 제외한다 — 10-23 취소한 61142가 매일 'missing'으로 재조회되던 것."""
    hit = None
    for r in live_resv_rows(rows):
        if r.get("ticker") == ticker and r.get("target_session") == target_session:
            hit = r
    return hit


def resv_resolved_row(resv: dict, result: str, detail: str = "") -> dict:
    return {"kind": "resv_resolved", "ref_at": resv.get("at"), "ticker": resv.get("ticker"), "rsvn_seq": resv.get("rsvn_seq"),
            "target_session": resv.get("target_session"), "result": result, "detail": str(detail)[:120],
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def live_sell_order_exists(rows: list[dict], session: str, ticker: str | None = None) -> bool:
    """그 세션에 브로커에 살아 있을 수 있는 매도 주문이 있는가. 거부 주문과 **미접수 확정(order_resolved not_found)된 unknown**은 제외
    — 10-30 수리(코덱스 지적 2): 원본 unknown 행을 그대로 보면 DNS 실패 뒤 09:10 재매도가 영영 막혔다."""
    gone = {r.get("ref_at") for r in rows if r.get("kind") == "order_resolved"}
    for r in rows:
        if r.get("kind") != "order" or r.get("side") != "sell" or r.get("session") != session:
            continue
        if ticker is not None and r.get("ticker") != ticker:
            continue
        st = order_state(r) if "success" in r else r.get("state")
        if st == "rejected":
            continue
        if st == "unknown" and not r.get("order_no") and r.get("at") in gone:
            continue
        return True
    return False


def reserve_exit_rows(kis: Any, token: Any, rows: list[dict], ticker: str, qty: int, *, now: datetime | None = None,
                      dry: bool = False) -> tuple[list[dict], str]:
    """다음 영업일 시가 시장가 매도 예약. (추가할 원장 행, 사유). 창 밖·이미 예약·수량 0이면 빈 리스트."""
    now = _now_kst(now)
    if int(qty or 0) < 1:
        return [], "수량 0"
    ok, why = kr_resv_window(now)
    if not ok:
        return [], why
    target = resv_target_session(now).isoformat()
    if active_resv(rows, ticker, target):
        return [], f"{target} 예약 이미 있음"
    stale = [r for r in resv_rows_to_absorb(rows, now.date().isoformat()) if r.get("ticker") == ticker]
    if stale:                                          # 10-30 수리(코덱스 지적 1): 10-22 63981 확인 실패 상태에서 61142를 또 넣었다
        return [], (f"⚠️ 이전 예약 seq={stale[-1].get('rsvn_seq') or '-'}({stale[-1].get('target_session')}) 처리결과 미확인 — "
                    "새 예약 보류(이미 팔렸을 수 있다)")
    if dry:
        return [], f"(dry) {ticker} x{qty} {target} 시가 시장가 매도 예약"
    res = reserve_safely(kis, ticker, int(qty), 0, "sell", token)
    state = order_state(res)
    row = {"kind": "resv_order", "ticker": ticker, "side": "sell", "qty": int(qty), "rsvn_seq": str(res.get("rsvn_seq") or ""),
           "success": res.get("success"), "state": state, "msg": str(res.get("msg") or "")[:200],
           "placed_session": now.date().isoformat(), "target_session": target,
           "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    return [row], f"{ticker} x{qty} {target} 시가 매도 예약 {state} seq={row['rsvn_seq'] or '-'} {row['msg']}"


def kr_tick(price: float) -> int:
    """KRX 호가단위(2023-01 개편 이후 코스피·코스닥 공통)."""
    p = float(price or 0)
    for hi, t in ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50), (200_000, 100), (500_000, 500)):
        if p < hi:
            return t
    return 1_000


def kr_limit_floor(base_close: float, pct: float) -> int:
    """기준가 × (1+pct)를 그 가격대 호가단위로 내림 — 지정가 매수 상한. pct 0.3이면 kr_upper_limit_floor와 같다."""
    raw = float(base_close or 0) * (1.0 + float(pct))
    if raw <= 0:
        return 0
    t = kr_tick(raw)
    return int(math.floor(raw / t) * t)


def kr_upper_limit_floor(base_close: float) -> int:
    """기준가(전일 종가) × 1.3을 그 가격대 호가단위로 내림 — 실제 상한가 이하가 보장되는 가장 높은 호가.
    권리락·액면변경 등으로 기준가가 다르면 실제 상한가를 넘을 수 있고 그 주문은 거부된다(호출 측은 거부를 정상 경로로 본다)."""
    raw = float(base_close or 0) * 1.3
    if raw <= 0:
        return 0
    t = kr_tick(raw)
    return int(math.floor(raw / t) * t)


def reserve_close_cond_rows(kis: Any, token: Any, rows: list[dict], ticker: str, qty: int, base_close: float, *,
                            now: datetime | None = None, dry: bool = False) -> tuple[list[dict], str]:
    """다음 영업일 **종가** 매도 예약(12-03, L7): 조건부지정가(02)로 상한가 근처 호가에 예약 → 처리일 장 시작 전 전송,
    장중엔 그 호가에 닿을 때만 체결되고 미체결분은 장 마감 동시호가에서 시장가로 전환된다. 15:20 PC 실행 없이 종가 체결.
    (추가할 원장 행, 사유). 창 밖·이미 예약·수량 0·기준가 없음이면 빈 리스트."""
    now = _now_kst(now)
    if int(qty or 0) < 1:
        return [], "수량 0"
    ok, why = kr_resv_window(now)
    if not ok:
        return [], why
    price = kr_upper_limit_floor(base_close)
    if price <= 0:
        return [], "기준가 없음"
    target = resv_target_session(now).isoformat()
    if active_resv(rows, ticker, target):
        return [], f"{target} 예약 이미 있음"
    if dry:
        return [], f"(dry) {ticker} x{qty} {target} 종가 매도 예약(조건부지정가 {price:,})"
    res = reserve_safely(kis, ticker, int(qty), price, "sell", token, ord_dvsn_cd="02")
    state = order_state(res)
    row = {"kind": "resv_order", "ticker": ticker, "side": "sell", "qty": int(qty), "rsvn_seq": str(res.get("rsvn_seq") or ""),
           "success": res.get("success"), "state": state, "msg": str(res.get("msg") or "")[:200],
           "placed_session": now.date().isoformat(), "target_session": target,
           "ord_dvsn_cd": "02", "price": price, "purpose": "close_cond",
           "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    return [row], f"{ticker} x{qty} {target} 종가 매도 예약(조건부지정가 {price:,}) {state} seq={row['rsvn_seq'] or '-'} {row['msg']}"


def classify_resv_row(row: dict | None) -> tuple[str, str]:
    """예약주문 조회 행 → (transmitted/rejected/cancelled/pending/missing, 상세).
    필드는 KIS 포털 스펙(CTSC0004R output): odno 주문번호 · rjct_rson2 거부사유 · cncl_ord_dt 취소일 · prcs_rslt 처리결과."""
    if not row:
        return "missing", "조회 결과에 예약 행 없음"
    odno = str(row.get("odno") or "").strip().lstrip("0")
    if odno:
        return "transmitted", str(row.get("odno")).strip()
    if str(row.get("cncl_ord_dt") or "").strip():
        return "cancelled", str(row.get("cncl_ord_dt")).strip()
    rj = str(row.get("rjct_rson2") or "").strip()
    pr = str(row.get("prcs_rslt") or "").strip()
    if rj or "거부" in pr or "오류" in pr:
        return "rejected", rj or pr
    return "pending", pr or "미처리"


def check_resv(kis: Any, token: Any, resv: dict) -> tuple[str, str]:
    """예약 행의 브로커 처리결과. 조회 실패는 예외 그대로(호출 측이 매도를 내지 않게)."""
    # 조회 날짜 범위는 **예약주문주문일자(rsvn_ord_ord_dt = 전송 영업일)** 기준이다 — 10-21 실측: 접수일(10-21)로 조회하면 0행,
    # 전송일(10-22)로 조회해야 행이 나온다. 접수일~전송일 범위로 묶어 양쪽을 덮는다.
    return classify_resv_row(find_resv_row(kis, token, resv))


def find_resv_row(kis: Any, token: Any, resv: dict) -> dict | None:
    """원장 예약 행에 대응하는 브로커 조회 행. 없으면 None, 조회 실패·후보 여럿(모호)이면 예외."""
    placed = str(resv.get("placed_session") or "").replace("-", "")
    target = str(resv.get("target_session") or "").replace("-", "") or placed
    # ⚠️ RSVN_ORD_SEQ는 조회 필터로 넘기지 않는다 — 10-23 실측: 넘기면 KIS가 `ERROR INVALID INPUT_FILED_SIZE [RSVN_ORD_SEQ]`로
    # 거부(0패딩 9·10·11자리 전부)해 첫 실전(229200 63981)에서 09:10·17:59 조회가 RuntimeError로 끝나 체결을 못 읽었다.
    # 종목·방향·날짜로 조회한 뒤 예약번호는 아래서 로컬 매칭한다.
    rows = kis.inquire_reserved_orders_kr(token, min(placed, target), max(placed, target), ticker=resv.get("ticker", ""),
                                          side=str(resv.get("side") or "sell"))   # 11-24: 예약 매수(kind=resv_buy)도 같은 조회
    seq = str(resv.get("rsvn_seq") or "").strip().lstrip("0")
    if seq:
        cand = [r for r in rows if str(r.get("rsvn_ord_seq") or "").strip().lstrip("0") == seq]
    else:                                              # 10-30 수리(코덱스 지적 3): 번호가 없으면 종목·수량·전송일로 좁히고, 여럿이면 보류
        cand = [r for r in rows if str(r.get("pdno") or "").strip() == str(resv.get("ticker") or "").strip()
                and int(float(r.get("ord_rsvn_qty") or 0)) == int(resv.get("qty") or 0)
                and (not r.get("rsvn_ord_ord_dt") or str(r.get("rsvn_ord_ord_dt")).strip() == target)]
        if len(cand) > 1:
            raise RuntimeError(f"예약번호 없는 예약 후보 {len(cand)}건 — 모호해 판정 보류")
    return cand[-1] if cand else None


def resv_exit_decision(status: str, now: datetime | None = None) -> str:
    """예약 처리결과 → 08:42/09:10 매도 작업의 행동: skip(전송됨) / wait(전송 대기) / fallback(일반 매도)."""
    if status == "transmitted":
        return "skip"
    if status in ("rejected", "cancelled"):
        return "fallback"
    return "wait" if _now_kst(now).time() < RESV_TRANSMIT_GRACE else "fallback"


def resv_rows_to_absorb(rows: list[dict], today: str) -> list[dict]:
    """전송일이 지났거나 오늘인데 그 세션의 매도 order 행이 없는 살아 있는 예약 — 08:42/09:10 작업이 안 돈 날(PC 꺼짐)의 흔적."""
    out = []
    for r in live_resv_rows(rows):
        tgt = str(r.get("target_session") or "")
        if not tgt or tgt > today or live_sell_order_exists(rows, tgt, r.get("ticker")):
            continue
        if active_resv(rows, r["ticker"], tgt) is r:
            out.append(r)
    return out


def absorb_transmitted_resv_rows(kis: Any, token: Any, rows: list[dict], today: str) -> tuple[list[dict], list[str]]:
    """흡수 대상 예약의 브로커 처리결과를 보고, 전송됐으면 08:42 skip 분기와 같은 매도 order 행을 만든다(체결은 fill 루프가 잡는다)."""
    out, notes = [], []
    for r in resv_rows_to_absorb(rows, today):
        try:
            status, detail = check_resv(kis, token, r)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"{r['ticker']} {r['target_session']} 예약매도 처리결과 조회 실패: {type(exc).__name__}")
            continue
        if status == "transmitted":
            out.append({"kind": "order", "session": r["target_session"], "ticker": r["ticker"], "side": "sell",
                        "qty": int(r.get("qty") or 0), "order_no": detail, "success": True, "state": "ok",
                        "msg": "resv_transmitted", "via": "resv", "rsvn_seq": r.get("rsvn_seq"),
                        "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            notes.append(f"{r['ticker']} {r['target_session']} 예약매도 전송 확인 → 주문 {detail} (매도 작업 미실행분 흡수)")
        else:
            notes.append(f"{r['ticker']} {r['target_session']} 예약매도 {status} {detail} — 전송 안 됨")
            if status in ("cancelled", "rejected") or (status == "missing" and str(r.get("target_session")) < today):
                out.append(resv_resolved_row(r, status, detail))
                notes.append(f"{r['ticker']} {r['target_session']} 예약 seq={r.get('rsvn_seq') or '-'} 종결({status}) — 재조회 안 함")
    return out, notes


def orphan_resv_candidates(rows: list[dict], today: str, open_qty: dict) -> list[dict]:
    """앞으로 전송될(전송일 > 오늘) 살아 있는 예약 중 보유 수량과 안 맞는 것 — 브로커 조회 없이 원장만으로."""
    return [r for r in live_resv_rows(rows) if str(r.get("target_session") or "") > today
            and int(open_qty.get(r.get("ticker")) or 0) != int(r.get("qty") or 0)]


def cancel_orphan_resv(kis: Any, token: Any, rows: list[dict], today: str, open_qty: dict) -> tuple[list[dict], list[str]]:
    """앞으로 전송될 예약 중 현재 보유와 안 맞는 것(보유 없음·수량 다름)을 브로커에서 취소한다 — 10-30 수리(코덱스 지적 1).
    전송 전(미처리)만 취소하고, 이미 취소·사라짐이면 종결 행만 남긴다. 조회·취소 실패는 건너뛴다(다음 실행 재시도)."""
    out, notes = [], []
    for r in orphan_resv_candidates(rows, today, open_qty):
        tk, tgt = r.get("ticker"), str(r.get("target_session") or "")
        try:
            row = find_resv_row(kis, token, r)
            status, detail = classify_resv_row(row)
            if status == "pending":
                res = kis.cancel_reserved_order_kr(token, str(row.get("rsvn_ord_seq") or r.get("rsvn_seq") or ""),
                                                   str(row.get("rsvn_ord_orgno") or ""), str(row.get("rsvn_ord_ord_dt") or ""))
                if not (res or {}).get("success"):
                    notes.append(f"⚠️ {tk} 잔여 예약 seq={r.get('rsvn_seq')} 취소 실패: {(res or {}).get('msg')}")
                    continue
                status, detail = "cancelled_orphan", f"보유 {open_qty.get(tk) or 0}주 != 예약 {r.get('qty')}주"
        except Exception as exc:  # noqa: BLE001
            notes.append(f"⚠️ {tk} 잔여 예약 seq={r.get('rsvn_seq') or '-'} 확인 실패: {type(exc).__name__}")
            continue
        if status == "transmitted":
            continue                                   # 전송분은 체결 경로(흡수·fill)가 처리
        out.append(resv_resolved_row(r, status, detail))
        notes.append(f"{tk} 잔여 예약 seq={r.get('rsvn_seq') or '-'} {tgt} → {status} {detail}")
    return out, notes


# ────────────────────────────────────────────── 예약 매수 (kind=resv_buy, 11-24)
# 매도 예약(resv_order)과 행 종류를 일부러 가른다 — 매도용 헬퍼(live_resv_rows·resv_rows_to_absorb·orphan_resv_candidates)는
# 전부 '매도'를 전제로 해서, 같은 kind를 쓰면 전송된 매수를 매도 주문으로 흡수하거나 아직 보유 전인 매수 예약을 고아로 취소한다.
def live_resv_buys(rows: list[dict], upto_session: str | None = None) -> list[dict]:
    """살아 있는 예약 매수 — 접수 ok·unknown 중 종결(resv_buy_resolved)도, 전송 확인(order 행 resv_at)도 안 된 것."""
    closed = {r.get("ref_at") for r in rows if r.get("kind") == "resv_buy_resolved"}
    closed |= {r.get("resv_at") for r in rows if r.get("kind") == "order" and r.get("resv_at")}
    return [r for r in rows if r.get("kind") == "resv_buy" and r.get("state") in ("ok", "unknown") and r.get("at") not in closed
            and (upto_session is None or str(r.get("target_session") or "") <= upto_session)]


def resv_buy_action(status: str, target_session: str, now: datetime | None = None, *, morning: bool) -> str:
    """예약 매수 처리결과 → 행동. transmitted → order(주문 행 기록) / rejected·cancelled → 장전이면 fallback(일반 매수), 아니면 close
    / pending·missing → 장전이면 wait(이중 매수 방지 — 일반 매수 안 냄), 전송일 16:00 뒤(또는 지난 날)면 close."""
    now = _now_kst(now)
    if status == "transmitted":
        return "order"
    if status in ("rejected", "cancelled"):
        # 대체 매수는 진입일 당일 아침에만 — 지난 세션 신호를 하루 늦게 사지 않는다(PC가 진입일 내내 꺼져 있던 경우)
        return "fallback" if (morning and target_session == now.date().isoformat()) else "close"
    if target_session < now.date().isoformat() or (target_session == now.date().isoformat() and now.time() >= time(16, 0)):
        return "close"
    return "wait"


# ────────────────────────────────────────────── unknown 주문 되짚기
def unresolved_unknown_orders(rows: list[dict]) -> list[dict]:
    resolved = {r.get("ref_at") for r in rows if r.get("kind") in ("order_resolved",)}
    resolved |= {r.get("recovered_from_at") for r in rows if r.get("kind") == "order" and r.get("recovered_from_at")}
    return [r for r in rows if r.get("kind") == "order" and r.get("state") == "unknown" and not r.get("order_no")
            and r.get("at") not in resolved]


def _row_age_sec(row: dict, now: datetime) -> float | None:
    try:
        at = datetime.fromisoformat(str(row.get("at")))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return (now - at).total_seconds()
    except (TypeError, ValueError):
        return None


def resolve_unknown_order_rows(kis: Any, token: Any, rows: list[dict], *, now: datetime | None = None,
                               buy_min_age_sec: int | None = None) -> tuple[list[dict], list[str]]:
    """unknown 주문을 브로커 당일 주문체결조회로 확인. 찾으면 주문번호를 복구한 order 행(recovered_from_at)을,
    당일 장이 끝났는데도 없으면 order_resolved(not_found) 행을 돌려준다. 조회 실패는 건너뛴다(다음 실행에서 재시도).
    buy_min_age_sec를 주면(11-24 저녁) 당일 매수도 원장 기록 뒤 그만큼 지났는데 조회에 없으면 미접수로 확정한다 —
    매수 재제출의 단일 소유자인 다음 매수 실행이 쓴다(접수된 주문은 장전에도 주문체결조회에 바로 보인다)."""
    now = _now_kst(now)
    out, notes = [], []
    known = tuple(str(r.get("order_no")).strip() for r in rows if r.get("kind") == "order" and str(r.get("order_no") or "").strip())
    for o in unresolved_unknown_orders(rows):
        sess = str(o.get("session") or "")
        age = _row_age_sec(o, now)
        aged = buy_min_age_sec is not None and age is not None and age >= buy_min_age_sec
        try:
            truth = kis.find_kr_order_truth_by_session(token, ticker=o["ticker"], side=o["side"],
                                                       session=sess.replace("-", ""), qty=int(o.get("qty") or 0),
                                                       exclude_order_nos=known)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"{o['ticker']} {o['side']} {sess} unknown 되짚기 실패: {type(exc).__name__}")
            continue
        if truth and truth.get("order_no"):
            out.append({**o, "order_no": str(truth["order_no"]), "success": True, "state": "ok",
                        "msg": "recovered_from_broker", "recovered_from_at": o.get("at"),
                        "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            notes.append(f"{o['ticker']} {o['side']} {sess} unknown → 브로커 주문 {truth['order_no']} 복구")
        elif o.get("side") == "sell" or sess < now.date().isoformat() or now.time() >= time(16, 0) or aged:
            # 매도는 조회가 성공했는데 없으면 바로 미접수 확정(접수된 주문은 즉시 체결조회에 보인다) → 같은 날 재매도 길을 연다.
            # 매수는 이중 매수 위험이 있어 당일 장 마감(16:00) 뒤에만 확정한다.
            out.append({"kind": "order_resolved", "ref_at": o.get("at"), "ticker": o["ticker"], "side": o["side"],
                        "session": sess, "result": "not_found", "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            notes.append(f"{o['ticker']} {o['side']} {sess} unknown → 브로커에 없음(미접수 확정)")
    return out, notes


def fill_pending(order: dict, filled: int, today: str, now: datetime | None = None) -> bool:
    """체결 대사를 아직 확정하면 안 되는가 — 당일 주문이 주문 수량만큼 다 체결되지 않았고 장이 안 끝났으면(16:00 전) True.
    fill 행은 주문당 한 번만 쓰고 그 뒤 다시 조회하지 않으므로(체결 통계·손익이 한 행 전제), 일부 체결 상태에서 쓰면
    나머지 체결을 영영 못 읽어 원장 수량이 실제 보유와 어긋난다(11-24 Codex 지적). 최종 상태가 될 때까지 미룬다."""
    if str(order.get("session") or "") != today or _now_kst(now).time() >= time(16, 0):
        return False
    return int(filled or 0) < int(order.get("qty") or 0) or int(filled or 0) == 0


def holdings_shortfall(positions: dict[str, dict], stocks: list[dict]) -> list[str]:
    """원장 OPEN 보유(체결 수량 있는 것)보다 브로커 보유가 적은 종목 — 알림 전용, 원장은 고치지 않는다.
    브로커가 더 많은 쪽은 정상일 수 있다(다른 레인·봇·운영자 수동 보유가 같은 종목일 수 있음)."""
    held: dict[str, int] = {}
    for s in stocks or []:
        tk = str(s.get("ticker") or "").strip()
        held[tk] = held.get(tk, 0) + int(float(s.get("qty") or 0))
    out = []
    for tk, p in positions.items():
        want = int(p.get("filled_qty") or 0)
        if p.get("status") == "OPEN" and want > 0 and held.get(str(tk).strip(), 0) < want:
            out.append(f"{tk} 원장 {want}주 > 브로커 {held.get(str(tk).strip(), 0)}주")
    return out


def slip_stats(rows: list[dict], side: str = "buy") -> dict | None:
    """체결가 − 공식 시가(bp) 요약 — 레인 공통(11-17, T1에서 옮김). 매수는 +가 불리, 매도는 +가 유리라 한쪽씩만 센다.
    중단 조건은 중앙값이지만 손익에는 평균이 들어간다 — 둘 다 낸다. 그전 표시는 매수·매도를 섞고
    짝수 건에서 위쪽 값을 중앙값으로 찍었다."""
    import statistics
    v = [float(r["slip_bp_vs_open"]) for r in rows
         if r.get("kind") == "fill" and r.get("side") == side and r.get("slip_bp_vs_open") is not None]
    if not v:
        return None
    return {"n": len(v), "median": statistics.median(v), "mean": statistics.fmean(v), "min": min(v), "max": max(v)}


def slip_line(rows: list[dict]) -> list[str]:
    out = []
    for side, label in (("buy", "매수(+가 불리)"), ("sell", "매도(+가 유리)")):
        s = slip_stats(rows, side)
        if s:
            out.append(f"  {label} 체결 {s['n']}건 · 시가 대비 중앙 {s['median']:+.1f}bp · 평균 {s['mean']:+.1f}bp · "
                       f"범위 {s['min']:+.1f}~{s['max']:+.1f}bp")
    return out
