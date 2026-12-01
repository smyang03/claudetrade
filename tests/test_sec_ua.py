# -*- coding: utf-8 -*-
"""SEC User-Agent를 환경변수에서 읽는다(12-01) — 연락처를 코드·저장소에 두지 않는다."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import sec_ua  # noqa: E402


def test_env_var_wins(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "acme-research ops@example.com")
    assert sec_ua.sec_user_agent() == "acme-research ops@example.com"


def test_reads_env_live_file_when_process_env_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    (tmp_path / ".env.live").write_text("SEC_USER_AGENT=acme ops@example.com\n", encoding="utf-8")
    monkeypatch.setattr(sec_ua, "_ROOT", tmp_path)
    assert sec_ua.sec_user_agent() == "acme ops@example.com"


def test_fallback_has_no_contact(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.setattr(sec_ua, "_ROOT", tmp_path)
    monkeypatch.setattr(sec_ua, "_warned", False)
    ua = sec_ua.sec_user_agent()
    assert "@" not in ua and "SEC_USER_AGENT" in ua
    assert "미설정" in capsys.readouterr().out


def test_no_hardcoded_contact_in_tools():
    """저장소 도구 코드에 이메일 형태의 SEC 연락처가 다시 들어오지 않게."""
    import re
    pat = re.compile(r"claudetrade research [^\"']*@")
    hits = [p.name for p in (ROOT / "tools").rglob("*.py") if pat.search(p.read_text(encoding="utf-8", errors="ignore"))]
    assert hits == []
