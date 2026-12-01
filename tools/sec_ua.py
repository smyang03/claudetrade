# -*- coding: utf-8 -*-
"""SEC(EDGAR) 요청용 User-Agent — 연락처를 코드에 두지 않고 환경변수 SEC_USER_AGENT에서 읽는다(2026-12-01).

SEC 공정 접근 정책은 User-Agent에 회사·연락처(이메일)를 요구한다. 그전에는 운영자 이메일이 12개 파일에
하드코딩돼 저장소에 커밋돼 있었다. 값은 운영자가 .env.live에 넣는다:
    SEC_USER_AGENT=<이름 또는 회사> <연락 이메일>
읽는 순서: 프로세스 환경변수 → 저장소 루트 .env.live(예약 작업은 봇 환경을 상속하지 않으므로 직접 읽는다).
없으면 경고를 한 번 출력하고 연락처 없는 일반 문자열을 쓴다 — SEC가 403으로 거부할 수 있다(그러면 수집 작업 로그에 남는다).
"""
from __future__ import annotations

import os
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_FALLBACK = "claudetrade research (contact not configured: set SEC_USER_AGENT)"
_warned = False


def sec_user_agent() -> str:
    global _warned
    v = (os.environ.get("SEC_USER_AGENT") or "").strip()
    if not v:
        try:
            from dotenv import dotenv_values
            v = str(dotenv_values(str(_ROOT / ".env.live")).get("SEC_USER_AGENT") or "").strip()
        except Exception:  # noqa: BLE001
            v = ""
    if not v:
        if not _warned:
            print("[SEC] SEC_USER_AGENT 미설정 — 연락처 없는 User-Agent로 요청(SEC가 403으로 거부할 수 있음)")
            _warned = True
        return _FALLBACK
    return v
