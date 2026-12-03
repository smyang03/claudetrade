# -*- coding: utf-8 -*-
"""브로커 기간손익 조회(조회 전용) — 2026-04-01 ~ 2026-09-24. 캐시 토큰만 사용.

⚠️ 거래소별 행 합산 금지(12-04 정정): KIS 해외 기간손익(TTTS3039R)은 NASD 조회가 NYSE·AMEX까지 전체를 돌려준다.
저장 데이터 실측 — NASD 302행 = 공란 302행 = 3거래소 합집합, NYSE 74·AMEX 2행은 전부 NASD의 부분집합.
US_NASD+US_NYSE+US_AMEX를 더하면 −569,339(이중 계상), 정답은 −424,717. US 합계는 US_UNION_DEDUP(중복 제거 합집합)을 쓴다.
"""
import json
import sys
from pathlib import Path

ROOT = Path(r"E:/code/claudetrade")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
OUT = ROOT / "data" / "analysis" / "live_history_20260924" / "broker_period.json"


def us_union_dedup(out: dict) -> list[dict]:
    """US_* 키의 행을 합집합으로 — 같은 매도 행은 한 번만(account_monthly_report.dedupe_us_rows와 같은 키)."""
    from account_monthly_report import dedupe_us_rows
    return dedupe_us_rows([r for k, v in out.items() if k.startswith("US_") and k != "US_UNION_DEDUP"
                           for r in (v.get("rows") or [])])


def main() -> int:
    from dotenv import load_dotenv
    load_dotenv(str(ROOT / ".env.live"), override=True)
    tok = str(json.loads((ROOT / "state" / "live_kis_token.json").read_text(encoding="utf-8")).get("access_token") or "")
    assert len(tok) > 40, "캐시 토큰 없음"
    import kis_api

    print("IS_PAPER", getattr(kis_api, "IS_PAPER", None))
    out = {}
    try:
        kr = kis_api.inquire_period_trade_profit_kr(tok, "20260401", "20260924", max_pages=30)
        out["KR"] = kr
        print("KR rows", len(kr["rows"]), "summary", kr["summary"])
    except Exception as e:
        print("KR 실패", repr(e)[:300])
    for ex in ("NASD", "NYSE", "AMEX", ""):
        try:
            us = kis_api.inquire_period_profit_us(tok, "20260401", "20260924", exchange_code=ex, max_pages=30)
            out[f"US_{ex or 'ALL'}"] = us
            print("US", ex or "ALL", "rows", len(us["rows"]), "summary", us["summary"])
        except Exception as e:
            print("US", ex, "실패", repr(e)[:300])
    rows = us_union_dedup(out)
    out["US_UNION_DEDUP"] = {"rows": rows, "note": "US 합계는 이 키만 쓴다 — 거래소별 키 합산 금지(NASD=전체)"}
    print("US 중복 제거 합집합 rows", len(rows), "realized", round(sum(float(r.get("ovrs_rlzt_pfls_amt") or 0) for r in rows)))
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
