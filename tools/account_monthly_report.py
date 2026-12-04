# -*- coding: utf-8 -*-
"""월간 계좌 손익 리포트 (2026-10-30, 시스템 점검 docs/reports/system_results_review_20261030.md §5-4).

브로커 기간손익(KIS TTTC8715R·TTTS3039R, 조회 전용)으로 그 달의 시장·종목별 실현 손익과 비용을 집계하고,
브로커 스냅샷(state/live_broker_truth_snapshot.json)의 보유 평가·현금으로 월말 계좌 총자산을 함께 적는다.
레인 원장(패닉·캐너리·T1·파킹)의 같은 달 마감 손익을 브로커 실현과 나란히 둬 대사 차이를 보인다.
12-04: 월말 자산 이력으로 자산 대사(기초+순입금+실현+평가변동+환율=기말)·입출금 조정 수익률, 경고는 텔레그램+종료코드 2.
입출금은 state/account_flows.jsonl에 {"date": "YYYY-MM-DD", "amount_krw": 입금+/출금-, "note": ...} 한 줄씩 적는다.
`--no-alert`면 텔레그램을 보내지 않는다(재생성용).

usage: python tools/account_monthly_report.py [YYYY-MM]   (기본: 지난달)
출력: data/analysis/account_monthly/<YYYY-MM>.json, .md   (런타임 산출물 — 커밋하지 않는다)
주문 없음. KIS 조회 8회(국내 2·해외 거래소 3 × 원화·달러, 대사용은 앞으로 10일 넓힘). 장중 시세 루프 아님.
"""
from __future__ import annotations

import calendar
import json
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
OUT = ROOT / "data" / "analysis" / "account_monthly"
SH = ROOT / "data" / "shadow"
LANES = {"panic": ("kr_panic_etf_micro_live.jsonl", "close", "exit_session", "pnl_krw"),
         "canary": ("kr_buyback_canary_live.jsonl", "position", None, "pnl_krw"),
         # 12-04: L7(지수 편입) 레인이 월보에서 빠져 있었다 — kind='close' 행(청산 체결마다 1행)
         "l7": ("kr_index_inclusion_live.jsonl", "close", "exit_session", "pnl_krw"),
         # 12-05: 공모주 상장일 시초가 매도(kr_ipo_autosell) — 청약은 사람이 하고, 입고분 매도 손익이 이 레인이다
         "ipo": ("kr_ipo_autosell_live.jsonl", "close", "exit_session", "pnl_krw")}
LANE_MARKET = {"panic": "KR", "canary": "KR", "l7": "KR", "ipo": "KR", "t1": "US"}
RECON_TOL_KRW, RECON_TOL_PCT = 3_000, 0.03   # 원장 vs 브로커 차이 허용(수수료·세금 추정 오차 폭)
# T1은 kind='close' 행이 없다(CLOSED position 행 + pnl_correction) — 12-04 전에는 위 표로 읽어 월보 T1이 늘 0이었다.
T1_LEDGER = "us_earnings_t1_live.jsonl"
# 12-04 계좌 정본 대사: 일별 브로커 자산 이력 + 운영자 입출금 원장(양수 입금·음수 출금, KR↔US 환전은 총액 불변이라 기록 안 함)
HIST = ROOT / "state" / "live_broker_equity_history.jsonl"
FLOWS = ROOT / "state" / "account_flows.jsonl"
BRIDGE_TOL_KRW, BRIDGE_TOL_PCT = 50_000, 0.015   # 잔차 허용 — 배당·이자·체결 환율 차 수준. 넘으면 입출금 미기록·이력 오류 의심
STALE_DAYS = 5                                   # 월말 자산 행이 이보다 오래되면 월말 값으로 보지 않는다


def asof(hist: list[dict], day: str) -> dict:
    """day(YYYY-MM-DD) 이하 마지막 행 — 시장별. 이력은 하루 한 시장이 빠지는 날이 있어(12-04 실측 30여 일) 시장마다 이월한다."""
    out: dict = {}
    for r in hist:
        if str(r.get("date", "")) <= day and r.get("market") in ("KR", "US"):
            if r["market"] not in out or str(r["date"]) >= str(out[r["market"]]["date"]):
                out[r["market"]] = r
    return out


def _flow_sum(flows: list[dict], lo: str, hi: str) -> float:
    """(lo, hi] 구간 입출금 합."""
    return sum(float(f.get("amount_krw") or 0) for f in flows if lo < str(f.get("date", "")) <= hi)


def daily_nav(hist: list[dict], flows: list[dict]) -> list[dict]:
    """입출금 조정 일별 NAV 지수(시간가중) — 두 시장이 모두 한 번 이상 잡힌 날부터. 결측 시장은 직전 값 이월.
    idx_t = idx_{t-1} × (총자산_t − 당일 입출금) / 총자산_{t-1}."""
    last: dict = {}
    out: list[dict] = []
    for d in sorted({str(r.get("date")) for r in hist if r.get("date")}):
        for r in hist:
            if str(r.get("date")) == d and r.get("market") in ("KR", "US"):
                last[r["market"]] = r
        if len(last) < 2:
            continue
        tot = sum(float(x["asset_krw"]) for x in last.values())
        flow = _flow_sum(flows, (date.fromisoformat(d) - timedelta(days=1)).isoformat(), d)
        idx = 1.0 if not out or out[-1]["asset_krw"] <= 0 else out[-1]["nav_idx"] * (tot - flow) / out[-1]["asset_krw"]
        out.append({"date": d, "asset_krw": round(tot), "flow_krw": round(flow), "nav_idx": idx,
                    "carried": sorted(m for m, x in last.items() if str(x["date"]) != d)})
    return out


def _row_day(r: dict) -> str:
    """브로커 기간손익 행의 거래일(YYYY-MM-DD) — KR trad_dt, US trad_day."""
    s = str(r.get("trad_dt") or r.get("trad_day") or "")
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) >= 8 else ""


def effective_day(row: dict) -> str:
    """자산 이력 행이 실제로 반영한 마지막 거래일. 행의 date는 라벨일 뿐이다 — 12-05 실측: US 행은 대부분 그 날짜의
    미국 장 **개장 전**(예: 07-31 10:38 KST = 07-30 21:38 ET)에 찍혀, 라벨일 매도(07-31 AXTI 등 +$86)가 다음 달 자산에
    들어간다 → 7월 잔차 −12.7만·8월 +10만. 찍은 시각이 장 마감(KR 15:30 KST·US 16:00 ET) 뒤면 그날, 아니면 전날."""
    cap = str(row.get("captured_at") or "")
    if not cap:
        return str(row.get("date"))
    try:
        t = datetime.fromisoformat(cap)
        if row.get("market") == "US":
            from zoneinfo import ZoneInfo
            t = t.astimezone(ZoneInfo("America/New_York"))
            close = (16, 0)
        else:
            t = t.astimezone(timezone(timedelta(hours=9)))
            close = (15, 30)
    except (ValueError, ImportError):
        return str(row.get("date"))
    d = t.date() if (t.hour, t.minute) >= close else t.date() - timedelta(days=1)
    return d.isoformat()


def realized_between(kr_rows: list[dict], us_rows: list[dict], lo: dict, hi: dict) -> dict:
    """시장별 (lo, hi] 거래일 실현 합 — 대사 창을 자산 이력 행이 반영한 거래일(effective_day)에 맞춘다.
    12-05 실측: 11월 월말 행이 11-27인데 VRRM 매도(11-30, −$90 ≈ −12.1만)가 실현에 들어가 잔차 +121,715가 났다."""
    out = {}
    for mk, rows, f in (("KR", kr_rows, "rlzt_pfls"), ("US", us_rows, "ovrs_rlzt_pfls_amt")):
        out[mk] = sum(float(r.get(f) or 0) * float(r.get("_fx", 1) if mk == "US" else 1)
                      for r in rows if lo[mk] < _row_day(r) <= hi[mk])
    return out


def us_rows_usd_at_trade_fx(us_usd_rows: list[dict], hist: list[dict]) -> list[dict]:
    """US 달러 실현(WCRC 01) 행에 거래일 환율(_fx, 자산 이력 US 행의 usd_krw)을 붙인다.
    자산 이력은 달러 잔고 × 그날 환율이므로 대사도 같은 환산(달러 손익 × 거래일 환율)으로 맞춘다.
    (12-05 실측 차이는 원화 실현 대비 수백~천 원 수준 — 7·8월 잔차의 원인은 환율이 아니라 effective_day였다.)"""
    us_hist = [h for h in hist if h.get("market") == "US"]
    out = []
    for r in us_usd_rows:
        row = asof(us_hist, _row_day(r)).get("US")
        out.append({**r, "_fx": float(row.get("usd_krw") or 0) if row else 0.0})
    return out


def asset_bridge(hist: list[dict], flows: list[dict], ym: str, realized_krw: float,
                 realized_by_market: dict | None = None, realized_rows: tuple | None = None) -> dict:
    """월 자산 대사(순수): 기초 + 순입금 + 실현 + 평가변동 + 환율 환산 + 잔차 = 기말.
    환율 환산 = 기초 US 달러 잔고(현금+평가) × 월간 환율 변화. 잔차가 허용폭을 넘으면 입출금 미기록·이력 오류·월보 실현 오류 의심.
    월초·월말 값은 조회 시점이 아니라 자산 이력의 월말 행으로 고정한다(12-04 Codex 지적 — 월보가 조회 시점 자산을 붙였다)."""
    y, m = (int(x) for x in ym.split("-"))
    py, pm = (y, m - 1) if m > 1 else (y - 1, 12)
    d0 = f"{py:04d}-{pm:02d}-{calendar.monthrange(py, pm)[1]:02d}"
    d1 = f"{ym}-{calendar.monthrange(y, m)[1]:02d}"
    a, b = asof(hist, d0), asof(hist, d1)
    if len(a) < 2 or len(b) < 2:
        return {"ok": None, "error": f"자산 이력 부족(월초 {sorted(a)}·월말 {sorted(b)})"}
    stale = [f"{k}@{v['date']}" for side, dd in ((a, d0), (b, d1)) for k, v in side.items()
             if (date.fromisoformat(dd) - date.fromisoformat(str(v["date"]))).days > STALE_DAYS]
    if realized_rows is not None:   # 브로커 행이 있으면 실현을 이력 행 날짜 창으로 다시 잰다(월 전체가 아니라)
        realized_by_market = realized_between(realized_rows[0], realized_rows[1],
                                              {k: effective_day(v) for k, v in a.items()},
                                              {k: effective_day(v) for k, v in b.items()})
        realized_krw = sum(realized_by_market.values())
    A = sum(float(x["asset_krw"]) for x in a.values())
    B = sum(float(x["asset_krw"]) for x in b.values())
    dU = sum(float(x.get("unrealized_krw") or 0) for x in b.values()) - sum(float(x.get("unrealized_krw") or 0) for x in a.values())
    usd0 = float(a["US"].get("native_cash") or 0) + float(a["US"].get("native_eval") or 0)
    fx = usd0 * (float(b["US"].get("usd_krw") or 0) - float(a["US"].get("usd_krw") or 0))
    flow = _flow_sum(flows, d0, d1)
    resid = B - A - flow - realized_krw - dU - fx
    tol = max(BRIDGE_TOL_KRW, BRIDGE_TOL_PCT * A)
    # 시장별 잔차(입출금 제외) — KR↔US 환전은 두 시장에 반대 부호로 같이 나타나고 합계에서는 상쇄된다.
    by_mk = None
    if realized_by_market is not None:
        by_mk = {}
        for mk in ("KR", "US"):
            fx_mk = fx if mk == "US" else 0.0
            by_mk[mk] = round(float(b[mk]["asset_krw"]) - float(a[mk]["asset_krw"]) - float(realized_by_market.get(mk) or 0)
                              - (float(b[mk].get("unrealized_krw") or 0) - float(a[mk].get("unrealized_krw") or 0)) - fx_mk)
    nav = daily_nav(hist, flows)
    n0 = [x for x in nav if x["date"] <= d0]
    n1 = [x for x in nav if x["date"] <= d1]
    twr = (n1[-1]["nav_idx"] / n0[-1]["nav_idx"] - 1) if n0 and n1 and n1[-1]["date"] > n0[-1]["date"] else None
    return {"start": {"date": d0, "rows": {k: v["date"] for k, v in a.items()}, "asset_krw": round(A)},
            "end": {"date": d1, "rows": {k: v["date"] for k, v in b.items()}, "asset_krw": round(B)},
            "flow_krw": round(flow), "realized_krw": round(realized_krw), "unrealized_change_krw": round(dU),
            "fx_translation_krw": round(fx), "residual_krw": round(resid), "tol_krw": round(tol),
            "residual_by_market_ex_flow": by_mk,
            "return_ex_flow": round((B - A - flow) / A, 5) if A > 0 else None,
            "twr": round(twr, 5) if twr is not None else None, "stale": stale,
            "ok": abs(resid) <= tol and not stale}


def ops_warnings(today: date) -> list[str]:
    """월보 실행 때 같이 보는 운영 달력 점검 — 9~11월에 올해 수능일(개장 지연)이 표에 없으면 경고."""
    from live_lane_common import kr_delayed_open_gap
    w = kr_delayed_open_gap(today)
    return [w] if w else []


def alert(text: str) -> bool:
    """대사·운영 경고는 텔레그램으로 사람에게 닿아야 한다(12-04: 월보 ⚠️가 md·stdout에만 남았다)."""
    try:
        from dotenv import load_dotenv
        load_dotenv(str(ROOT / ".env.live"), override=False)
        import telegram_reporter as tg
        return bool(tg.send(text, parse_mode=None, critical=True))
    except Exception as exc:  # noqa: BLE001
        print(f"[acct] 텔레그램 실패: {type(exc).__name__}")
        return False


def t1_month(ym: str, rows: list[dict], fx_on=None) -> dict:
    from us_earnings_t1_live import realized_closes
    xs = realized_closes(rows, fx_on, month=ym)
    ok = [x for x in xs if x.get("pnl_krw") is not None]
    orig = [x for x in ok if x.get("pnl_krw_original") is not None]
    return {"n": len(xs), "pnl_krw": round(sum(float(x["pnl_krw"]) for x in ok)),
            "pnl_krw_original_sum": round(sum(float(x["pnl_krw_original"]) for x in orig)) if orig else None,
            "missing_krw": len(xs) - len(ok), "items": xs}


def month_range(ym: str | None) -> tuple[str, str, str]:
    if ym:
        y, m = (int(x) for x in ym.split("-"))
    else:
        first = date.today().replace(day=1) - timedelta(days=1)
        y, m = first.year, first.month
    last = calendar.monthrange(y, m)[1]
    return f"{y:04d}-{m:02d}", f"{y:04d}{m:02d}01", f"{y:04d}{m:02d}{last:02d}"


def _read(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


US_ROW_KEY = ("trad_day", "ovrs_pdno", "slcl_qty", "pchs_avg_pric", "avg_sll_unpr", "ovrs_rlzt_pfls_amt")


def dedupe_us_rows(rows: list[dict]) -> list[dict]:
    """거래소별 조회(NASD·NYSE·AMEX)가 같은 매도 행을 중복으로 돌려줄 때가 있다(12-04 실측: STLA 11-25 행이 NASD·NYSE 둘 다 —
    11월 US 실현이 −68,456원 이중 계상). 같은 날·종목·수량·단가·손익 행은 하나로 센다."""
    seen, out = set(), []
    for r in rows:
        k = tuple(str(r.get(f) or "") for f in US_ROW_KEY)
        if k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


def summarize_broker(kr_rows: list[dict], us_rows: list[dict]) -> dict:
    """순수 함수 — KR rlzt_pfls·fee·tl_tax, US ovrs_rlzt_pfls_amt·stck_sll_tlex(원화) 합산. 종목별 상위 손익."""
    kr = {"realized": 0.0, "cost": 0.0, "sells": 0}
    us = {"realized": 0.0, "cost": 0.0, "sells": 0}
    by = defaultdict(float)
    code = defaultdict(float)
    for r in kr_rows:
        kr["realized"] += float(r.get("rlzt_pfls") or 0)
        kr["cost"] += float(r.get("fee") or 0) + float(r.get("tl_tax") or 0)
        kr["sells"] += 1 if float(r.get("sll_qty") or 0) > 0 else 0
        by[f"KR {r.get('pdno')} {r.get('prdt_name', '')}"] += float(r.get("rlzt_pfls") or 0)
        code[f"KR:{r.get('pdno')}"] += float(r.get("rlzt_pfls") or 0)
    for r in us_rows:
        us["realized"] += float(r.get("ovrs_rlzt_pfls_amt") or 0)
        us["cost"] += float(r.get("stck_sll_tlex") or 0)
        us["sells"] += 1
        by[f"US {r.get('ovrs_pdno')} {r.get('ovrs_item_name', '')}"] += float(r.get("ovrs_rlzt_pfls_amt") or 0)
        code[f"US:{r.get('ovrs_pdno')}"] += float(r.get("ovrs_rlzt_pfls_amt") or 0)
    tot = kr["realized"] + us["realized"]
    return {"KR": {k: round(v) for k, v in kr.items()}, "US": {k: round(v) for k, v in us.items()},
            "realized_total": round(tot), "cost_total": round(kr["cost"] + us["cost"]),
            "pre_cost_total": round(tot + kr["cost"] + us["cost"]),
            "by_ticker": {k: round(v) for k, v in sorted(by.items(), key=lambda kv: kv[1])},
            "by_code": {k: round(v) for k, v in code.items()}}


def reconcile_lanes(lanes: dict, by_code: dict) -> dict:
    """레인 원장 손익 vs 브로커 실현(같은 달·레인 종목 합). 순수 함수.
    12-04 도입 배경: T1 원화 회계·월보 T1 0 고정·US 이중 계상이 몇 달 조용히 틀려 있었다 — 매달 자동 대사로 깃발을 세운다.
    같은 종목을 다른 레인·수동 매매가 같은 달에 팔면 차이가 날 수 있다(그때는 사람이 원인 확인)."""
    out = {}
    for lane, v in lanes.items():
        tks = sorted(set(v.get("tickers") or []))
        if not tks:
            continue
        mk = LANE_MARKET.get(lane, "KR")
        broker = sum(float(by_code.get(f"{mk}:{t}", 0)) for t in tks)
        missing = [t for t in tks if f"{mk}:{t}" not in by_code]
        diff = float(v["pnl_krw"]) - broker
        tol = max(RECON_TOL_KRW, RECON_TOL_PCT * abs(broker))
        out[lane] = {"ledger": round(float(v["pnl_krw"])), "broker": round(broker), "diff": round(diff),
                     "missing_in_broker": missing, "ok": abs(diff) <= tol and not missing}
    return out


def lane_closes(ym: str) -> dict:
    out = {}
    for lane, (fname, kind, dkey, pkey) in LANES.items():
        rows = _read(SH / fname)
        picked: dict = {}
        for i, r in enumerate(rows):
            if r.get("kind") != kind or r.get(pkey) is None:
                continue
            if kind == "position" and r.get("status") != "CLOSED":
                continue
            d = str(r.get(dkey) or r.get("at") or "")[:7]
            if d != ym:
                continue
            # position 형 원장은 같은 보유가 재시도 등으로 CLOSED를 여러 번 쓸 수 있다(예: 403870 미접수 0 → 실청산) — 마지막 행만
            key = (r.get("ticker"), r.get("entry_session")) if kind == "position" else i
            picked[key] = r
        vals = list(picked.values())
        out[lane] = {"n": len(vals), "pnl_krw": round(sum(float(r[pkey]) for r in vals)),
                     "tickers": sorted({str(r.get("ticker")) for r in vals if float(r[pkey]) != 0 or kind == "close"})}
    t1 = t1_month(ym, _read(SH / T1_LEDGER))
    t1["tickers"] = sorted({str(x.get("ticker")) for x in t1["items"] if x.get("pnl_krw") is not None})
    out["t1"] = t1
    return out


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ym, d0, d1 = month_range(argv[1] if len(argv) > 1 else None)
    from dotenv import load_dotenv
    load_dotenv(str(ROOT / ".env.live"), override=True)
    import kis_api
    from net_ready import wait_dns
    wait_dns(["openapi.koreainvestment.com"], tag="acct")
    tok_kr = kis_api.get_access_token(market="KR")
    kr = kis_api.inquire_period_trade_profit_kr(tok_kr, d0, d1, max_pages=30)
    us_rows = []
    tok_us = kis_api.get_access_token(market="US")
    for ex in ("NASD", "NYSE", "AMEX"):           # 공란("")은 NASD와 같은 값 — 중복이라 제외(09-24 실측)
        us_rows += kis_api.inquire_period_profit_us(tok_us, d0, d1, exchange_code=ex, max_pages=30)["rows"]
    # 대사용 조회 — 이력 행이 반영한 거래일(effective_day)이 월 경계를 넘나들어(07-31·08-31 매도) 앞으로 10일 넓힌다.
    # US는 달러 실현(WCRC 01) × 거래일 환율로 환산한다(자산 이력과 같은 환산).
    b0 = (datetime.strptime(d0, "%Y%m%d") - timedelta(days=10)).strftime("%Y%m%d")
    kr_wide = kis_api.inquire_period_trade_profit_kr(tok_kr, b0, d1, max_pages=30)["rows"]
    us_usd = []
    for ex in ("NASD", "NYSE", "AMEX"):
        us_usd += kis_api.inquire_period_profit_us(tok_us, b0, d1, exchange_code=ex, won_currency=False, max_pages=30)["rows"]
    rep = {"month": ym, "range": [d0, d1], "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "broker": summarize_broker(kr["rows"], dedupe_us_rows(us_rows)), "lanes": lane_closes(ym)}
    rep["reconcile"] = reconcile_lanes(rep["lanes"], rep["broker"]["by_code"])
    rep["bridge"] = asset_bridge(_read(HIST), _read(FLOWS), ym, rep["broker"]["realized_total"],
                                 {mk: rep["broker"][mk]["realized"] for mk in ("KR", "US")},
                                 realized_rows=(kr_wide, us_rows_usd_at_trade_fx(dedupe_us_rows(us_usd), _read(HIST))))
    rep["ops_warnings"] = ops_warnings(date.today())
    try:
        from daily_ops_report import account_total_krw
        snap = json.loads((ROOT / "state" / "live_broker_truth_snapshot.json").read_text(encoding="utf-8"))
        a_kr = snap["markets"]["KR"].get("account_summary", {})
        a_us = snap["markets"]["US"].get("account_summary", {})
        rep["account_total_krw_now"] = round(account_total_krw(a_kr, a_us))
        rep["snapshot_at"] = snap.get("generated_at")
    except (OSError, ValueError, KeyError) as exc:
        rep["account_total_krw_now"] = None
        rep["snapshot_error"] = str(exc)[:120]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{ym}.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    b = rep["broker"]
    lines = [f"# 계좌 월간 손익 {ym}", "",
             f"- 실현(비용 차감 후): **{b['realized_total']:,}원** · 비용 {b['cost_total']:,}원 · 비용 전 {b['pre_cost_total']:,}원",
             f"- KR 실현 {b['KR']['realized']:,} (매도 {b['KR']['sells']}건) · US 실현 {b['US']['realized']:,} (매도 {b['US']['sells']}건)",
             f"- 계좌 총자산(조회 시점): {rep['account_total_krw_now']:,}원" if rep.get("account_total_krw_now") else "- 계좌 총자산: 스냅샷 없음",
             "", "| 레인 | 마감 건수 | 원장 손익 |", "|---|---:|---:|"]
    lines += [f"| {k} | {v['n']} | {v['pnl_krw']:,} |" for k, v in rep["lanes"].items()]
    t1 = rep["lanes"]["t1"]
    lines += [f"- T1 {x['ticker']} {x['entry_session']}→{x['exit_session']} {x['qty']}주 원화 "
              + (f"{x['pnl_krw']:,}" if x.get("pnl_krw") is not None else "산출 실패")
              + f" ({x['source']}" + (f", 원본 {x['pnl_krw_original']:,}" if x.get("pnl_krw_original") is not None
                                      and x["source"] == "pnl_correction" else "") + ")" for x in t1["items"]]
    rc = rep["reconcile"]
    if rc:
        lines += ["", "| 대사(원장 vs 브로커) | 원장 | 브로커 | 차이 | 판정 |", "|---|---:|---:|---:|---|"]
        lines += [f"| {k} | {v['ledger']:,} | {v['broker']:,} | {v['diff']:,} | "
                  + ("OK" if v["ok"] else "⚠️ 확인 필요" + (f" (브로커에 없음: {', '.join(v['missing_in_broker'])})"
                                                          if v["missing_in_broker"] else "")) + " |" for k, v in rc.items()]
    br = rep["bridge"]
    lines += ["", "## 계좌 자산 대사(월말 이력 고정)"]
    if br.get("ok") is None:
        lines += [f"- ⚠️ 산출 불가: {br.get('error')}"]
    else:
        lines += [f"- 기초 {br['start']['asset_krw']:,}({br['start']['date']}) → 기말 {br['end']['asset_krw']:,}({br['end']['date']})",
                  f"- 순입금 {br['flow_krw']:,} · 실현(이력 창, US는 달러×거래일 환율) {br['realized_krw']:,} · 평가변동 {br['unrealized_change_krw']:,} · "
                  f"환율 환산 {br['fx_translation_krw']:,} · **잔차 {br['residual_krw']:,}** (허용 ±{br['tol_krw']:,}) → "
                  + ("OK" if br["ok"] else "⚠️ 확인 필요" + (f" (오래된 행: {', '.join(br['stale'])})" if br["stale"] else "")),
                  (f"- 시장별 잔차(입출금 미반영, 환전은 양쪽 반대 부호): KR {br['residual_by_market_ex_flow']['KR']:,} · "
                   f"US {br['residual_by_market_ex_flow']['US']:,}" if br.get("residual_by_market_ex_flow") else "- 시장별 잔차: 없음"),
                  f"- 입출금 제외 수익률 {br['return_ex_flow']:+.2%}" + (f" · 시간가중 {br['twr']:+.2%}" if br.get("twr") is not None else "")]
    if rep["ops_warnings"]:
        lines += ["", "## 운영 점검"] + [f"- {w}" for w in rep["ops_warnings"]]
    lines += ["", "종목별(실현):"] + [f"- {k}: {v:,}" for k, v in b["by_ticker"].items()]
    (OUT / f"{ym}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[:4]))
    issues = alert_lines(rep)
    if issues:
        print("\n".join(issues))
        if "--no-alert" not in argv:
            alert(f"[월보 {ym}] 확인 필요\n" + "\n".join(issues) + f"\n상세: data/analysis/account_monthly/{ym}.md")
    print("saved", OUT / f"{ym}.md")
    return 2 if issues else 0


def alert_lines(rep: dict) -> list[str]:
    """사람에게 보낼 경고 줄(순수) — 레인 대사 실패·자산 대사 잔차 초과/산출 불가·운영 달력 경고."""
    out = [f"⚠️ 레인 대사 {k}: 원장 {v['ledger']:,} vs 브로커 {v['broker']:,} (차 {v['diff']:,})"
           + (f", 브로커에 없음 {v['missing_in_broker']}" if v["missing_in_broker"] else "")
           for k, v in (rep.get("reconcile") or {}).items() if not v["ok"]]
    br = rep.get("bridge") or {}
    if br.get("ok") is None:
        out.append(f"⚠️ 자산 대사 산출 불가: {br.get('error')}")
    elif not br["ok"]:
        out.append(f"⚠️ 자산 대사 잔차 {br['residual_krw']:,}원(허용 ±{br['tol_krw']:,})"
                   + (f" 오래된 행 {br['stale']}" if br["stale"] else "") + " — 입출금 미기록(state/account_flows.jsonl)·이력 오류 의심")
    return out + list(rep.get("ops_warnings") or [])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
