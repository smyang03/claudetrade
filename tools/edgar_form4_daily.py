# -*- coding: utf-8 -*-
"""US Form 4 forward 수집기 — SEC 일일 인덱스(form.YYYYMMDD.idx) → 우리 유니버스 CIK의 Form 4 → XML 파싱(코드 P·취득) (2026-09-08).

분기 데이터셋(`edgar_form4_ledger.py`)이 2026Q1에서 끝나므로 2026-04-01부터의 공백을 이 수집기로 메운다(재개 가능, 일 단위).
- CIK→ticker: https://www.sec.gov/files/company_tickers.json (캐시 data/analysis/edgar_form345/company_tickers.json)
- 원장: data/shadow/us_insider_ledger.jsonl (분기 데이터셋과 같은 키 (accession, trans_date, owner, shares)로 멱등). 보고자 전원 저장.
- User-Agent 필수, ≤8 req/s. 상태: data/analysis/edgar_form345/daily_state.json (처리한 날짜)
사용: python tools/edgar_form4_daily.py [--from 2026-04-01] [--to 2026-09-05] [--max-days N] [--budget-sec S(기본 720, 0=무제한)]
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
US_DIR = ROOT / "data" / "price" / "us"
CACHE = ROOT / "data" / "analysis" / "edgar_form345"
OUT = ROOT / "data" / "shadow" / "us_insider_ledger.jsonl"
STATE = CACHE / "daily_state.json"
sys.path.insert(0, str(ROOT / "tools"))
from sec_ua import sec_user_agent  # noqa: E402
UA = sec_user_agent()              # 12-01: 연락처는 환경변수 SEC_USER_AGENT(.env.live)
SLEEP = 0.08   # 12-02 0.13→0.08: 최악(응답 0.05초) ≈7.7 req/s로 SEC 한도 10 아래, 평균 ≈5.5 req/s. 더 줄이지 말 것(쉐도우 입력이라 급하지 않다)
# 12-02: event_ledgers 단계 한도(900초)에 걸려 강제 종료되면 전체 rc 1이 따라잡기 동안 매일 떠 진짜 실패를 묻는다.
# 한도의 80%에서 그날까지 저장하고 정상 종료한다(rc 0). 평일 403 멈춤·알림(rc 1)은 그대로. 0이면 무제한.
BUDGET_SEC = 720.0
# 12-02: 문서 실패가 있어도 그날을 완료 처리하면 조용한 영구 누락이 된다. 차단(403/429) 연속 3건, 또는 실패가 3건 이상이면서
# 그날 문서의 5% 이상이면 그날을 완료 표시하지 않고 멈춤·알림·rc 1. 단발 1~2건은 넘어가되 accession을 로그에 남긴다.
DOC_FAIL_CONSEC = 3
DOC_FAIL_RATIO = 0.05


def _blocked(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    return code in (403, 429) or any(s in str(exc) for s in ("403", "429"))


def _get(url: str, timeout: float = 60.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    return urllib.request.urlopen(req, timeout=timeout).read()


def cik_map() -> dict[str, str]:
    CACHE.mkdir(parents=True, exist_ok=True)
    p = CACHE / "company_tickers.json"
    if not p.exists() or (time.time() - p.stat().st_mtime) > 7 * 86400:
        p.write_bytes(_get("https://www.sec.gov/files/company_tickers.json"))
    d = json.loads(p.read_text(encoding="utf-8"))
    universe = {q.stem[3:].upper() for q in US_DIR.glob("us_*.csv")}
    out = {}
    for v in d.values():
        tk = str(v.get("ticker") or "").upper()
        if tk in universe:
            out[str(int(v["cik_str"]))] = tk
    return out


def _qtr(d: date) -> str:
    return f"{d.year}/QTR{(d.month - 1) // 3 + 1}"


def sec_closed(d: date) -> bool:
    """휴무일(NYSE 휴장 — 저장소 달력 us_insider_cluster_shadow.NYSE_HOLIDAYS, 특별 휴무 포함 — 또는 미 연방공휴일 —
    pandas USFederalHolidayCalendar). 이런 날은 일일 인덱스가 없다.
    SEC는 없는 인덱스에 404가 아니라 403을 준다: 2026-05-25(메모리얼데이)에서 09-11경부터 매일 멈춘 원인(12-02)."""
    from us_insider_cluster_shadow import NYSE_HOLIDAYS
    if d.isoformat() in NYSE_HOLIDAYS:
        return True
    from pandas.tseries.holiday import USFederalHolidayCalendar
    return any(h.date() == d for h in USFederalHolidayCalendar().holidays(d.isoformat(), d.isoformat()))


def form4_filings(day: date, ciks: dict[str, str]) -> list[tuple[str, str]]:
    """(cik, path) — 해당 일 인덱스의 Form 4(정정 4/A 제외) 중 우리 유니버스."""
    url = f"https://www.sec.gov/Archives/edgar/daily-index/{_qtr(day)}/form.{day.strftime('%Y%m%d')}.idx"
    try:
        txt = _get(url).decode("latin-1")
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "404" in msg:
            return []   # 휴장·미게시
        if "403" in msg and sec_closed(day):
            return []   # SEC 휴무일 — 평일 403(UA 차단 등)은 그대로 올려 멈추고 알린다
        raise
    out = []
    for line in txt.splitlines():
        if not line.startswith("4 ") and not line.startswith("4\t"):
            continue
        parts = re.split(r"\s{2,}", line.strip())
        if len(parts) < 5:
            continue
        cik = parts[2].strip(); path = parts[4].strip()
        if cik in ciks:
            out.append((cik, path))
    return out


def parse_form4(txt_url: str) -> list[dict]:
    """제출 .txt(전체 서브미션)에서 ownershipDocument XML을 뽑아 코드 P(공개시장 매수) 비파생 거래를 반환."""
    raw = _get(txt_url).decode("utf-8", "ignore")
    m = re.search(r"<ownershipDocument>.*?</ownershipDocument>", raw, re.S)
    if not m:
        return []
    try:
        root = ET.fromstring(m.group(0))
    except ET.ParseError:
        return []
    def tx(el, path):
        e = el.find(path)
        return (e.text or "").strip() if e is not None and e.text else ""
    issuer = tx(root, "issuer/issuerTradingSymbol").upper()
    owners = [tx(o, "reportingOwnerId/rptOwnerName") for o in root.findall("reportingOwner")]
    rel = []
    for o in root.findall("reportingOwner"):
        r = o.find("reportingOwnerRelationship")
        if r is not None:
            rel.append(",".join(k for k in ("isDirector", "isOfficer", "isTenPercentOwner", "isOther") if (tx(r, k) in ("1", "true"))))
    out = []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = tx(t, "transactionCoding/transactionCode")
        ad = tx(t, "transactionAmounts/transactionAcquiredDisposedCode/value")
        if code != "P" or ad != "A":
            continue
        try:
            shares = float(tx(t, "transactionAmounts/transactionShares/value") or 0)
            price = float(tx(t, "transactionAmounts/transactionPricePerShare/value") or 0)
        except ValueError:
            continue
        out.append({"ticker": issuer, "trans_date": tx(t, "transactionDate/value"), "owners": owners, "relationship": ";".join(rel),
                    "shares": shares, "price": price, "value": round(shares * price, 2)})
    return out


def main() -> int:
    args = sys.argv[1:]
    d0 = date.fromisoformat(args[args.index("--from") + 1]) if "--from" in args else date(2026, 4, 1)
    d1 = date.fromisoformat(args[args.index("--to") + 1]) if "--to" in args else date.today() - timedelta(days=1)
    max_days = int(args[args.index("--max-days") + 1]) if "--max-days" in args else None
    budget = float(args[args.index("--budget-sec") + 1]) if "--budget-sec" in args else BUDGET_SEC
    t0 = time.monotonic()
    over = lambda: budget > 0 and time.monotonic() - t0 >= budget  # noqa: E731
    out_of_time = False
    ciks = cik_map()
    try:
        st = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {"days_done": []}
    done_days = set(st["days_done"])
    seen = set()
    if OUT.exists():
        for line in OUT.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line); seen.add((r["accession"], r["trans_date"], r["owner"], r["shares"]))
            except (ValueError, KeyError):
                continue
    n_days = 0; n_new = 0; index_fail = None; doc_fail = None
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("a", encoding="utf-8") as fh:
        d = d0
        while d <= d1:
            key = d.isoformat()
            if key in done_days or d.weekday() >= 5:
                d += timedelta(days=1); continue
            if max_days is not None and n_days >= max_days:
                break
            if over():
                out_of_time = True; break
            try:
                filings = form4_filings(d, ciks)
            except Exception as exc:  # noqa: BLE001
                print(f"[FORM4D] {key} 인덱스 실패 {exc}"); index_fail = f"{key} {exc}"; break
            time.sleep(SLEEP)
            n_f = 0; failed: list[str] = []; consec = 0
            for cik, path in filings:
                if over():
                    out_of_time = True; break   # 이 날은 완료로 표시하지 않는다 — 다음 실행이 같은 날부터(행은 키로 멱등)
                acc = path.rsplit("/", 1)[-1].replace(".txt", "")
                try:
                    rows = parse_form4(f"https://www.sec.gov/Archives/{path}")
                except Exception as exc:  # noqa: BLE001
                    failed.append(acc)
                    consec = consec + 1 if _blocked(exc) else 0
                    print(f"[FORM4D] {key} {acc} 문서 실패 {exc}")
                    if consec >= DOC_FAIL_CONSEC:
                        doc_fail = f"{key} 문서 연속 {consec}건 차단(403/429) — 마지막 {acc}"; break
                    time.sleep(1.0); continue
                consec = 0
                time.sleep(SLEEP)
                for r in rows:
                    owner = (r["owners"] or [""])[0]
                    k2 = (acc, r["trans_date"], owner, r["shares"])
                    if k2 in seen or not r["trans_date"]:
                        continue
                    row = {"ticker": r["ticker"] or ciks.get(cik, ""), "accession": acc, "trans_date": r["trans_date"], "filing_date": key,
                           "owner": owner, "owners_all": r["owners"], "relationship": r["relationship"], "shares": r["shares"],
                           "price": r["price"], "value": r["value"], "quarter": "daily", "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                    fh.write(json.dumps(row) + "\n"); seen.add(k2); n_new += 1; n_f += 1
            if out_of_time:
                fh.flush(); print(f"[FORM4D] {key} 시간 예산 도달 — 이 날 {n_f}행 저장, 완료 표시 안 함"); break
            if not doc_fail and len(failed) >= DOC_FAIL_CONSEC and len(failed) >= DOC_FAIL_RATIO * len(filings):
                doc_fail = f"{key} 문서 실패 {len(failed)}/{len(filings)}건(≥{DOC_FAIL_RATIO:.0%})"
            if doc_fail:
                fh.flush(); print(f"[FORM4D] {doc_fail} — 이 날 완료 표시 안 함(다음 실행 재시도)"); break
            done_days.add(key); n_days += 1
            st["days_done"] = sorted(done_days); STATE.write_text(json.dumps(st), encoding="utf-8"); fh.flush()
            print(f"[FORM4D] {key} Form4 {len(filings)}건 → 매수 행 {n_f}"
                  + (f" · 문서 실패 {len(failed)}건 넘어감: {', '.join(failed)}" if failed else ""))
            d += timedelta(days=1)
    print(f"[FORM4D] 완료 — 일 {n_days} · 신규 {n_new}행 · 원장 {len(seen)}")
    if out_of_time:
        left = sum(1 for i in range((d1 - d0).days + 1)
                   if (x := d0 + timedelta(days=i)).weekday() < 5 and x.isoformat() not in done_days)
        print(f"[FORM4D] 따라잡기 진행 중 — 시간 예산 {budget:.0f}초 도달, 남은 평일 {left}일(다음 실행에서 이어감)")
    if index_fail or doc_fail:
        # 12-02: 전에는 rc 0으로 조용히 멈춰 6개월을 몰랐다 — 알림 + rc 1(event_ledgers 실패로 아침 요약에 뜬다)
        from live_lane_common import notify
        why = "휴무일 아님" if index_fail else "문서 조회 실패로 그날 원장이 빌 수 있어"
        notify(f"⚠️ US Form 4 일별 수집 정지: {index_fail or doc_fail}\n{why} — SEC 차단(User-Agent·속도) 등 확인 필요. 다음 실행에서 같은 날짜부터 재시도.",
               tag="form4")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
