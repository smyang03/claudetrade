# -*- coding: utf-8 -*-
"""12-05 Alpha Vantage NEWS_SENTIMENT 유료 전용 응답 — 재시도·ERROR 없이 프로세스 단위로 끈다."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from phase1_trainer import us_news_collector as u  # noqa: E402


class _R:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._d


def test_premium_response_disables_without_retry(monkeypatch):
    calls = []
    monkeypatch.setattr(u, "AV_KEY", "x")
    monkeypatch.setattr(u, "_AV_PREMIUM_ONLY", False)
    monkeypatch.setattr(u.requests, "get", lambda *a, **kw: calls.append(1) or _R(
        {"Information": "Thank you for using Alpha Vantage! This is a premium endpoint."}))
    assert u.fetch_av_news("SPY", "2026-12-04") == []
    assert u.fetch_av_news("QQQ", "2026-12-04") == []
    assert calls == [1] and u._AV_PREMIUM_ONLY is True
