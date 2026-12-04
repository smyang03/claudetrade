# -*- coding: utf-8 -*-
"""12-05 텔레그램 폴링 일시 장애 잡음 정리 — 연속 3회부터 WARNING, 이후 10회마다."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import telegram_commander as tc  # noqa: E402


def test_poll_fail_level_quiet_until_consecutive_threshold():
    lv = tc.TelegramCommander._poll_fail_level
    assert [lv(n) for n in (1, 2)] == ["info", "info"]
    assert lv(3) == "warning" and lv(4) == "info" and lv(12) == "info" and lv(13) == "warning"
    src = Path(tc.__file__).read_text(encoding="utf-8")
    assert "폴링 오류" in src and "timeout=35" in src          # live_preflight 계약 문자열 유지
