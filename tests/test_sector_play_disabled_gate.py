# -*- coding: utf-8 -*-
"""12-05 운영자 결정 — sector_play 실주문은 SECTOR_PLAY_ENABLED로만 열리고(기본·라이브 꺼짐),
꺼진 동안 쉐도우 판단만 세션·시장당 1회 기록한다(주문 없음)."""
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from phase1_trainer import sector_play as sp

ROOT = Path(__file__).resolve().parents[1]


def test_both_tier2_order_blocks_are_gated_default_off():
    src = (ROOT / "trading_bot.py").read_text(encoding="utf-8")
    assert len(re.findall(r'and self\._runtime_bool\("SECTOR_PLAY_ENABLED", False\)', src)) == 2
    for call in ("run_sector_plays(", "run_kr_sector_plays("):
        idx = src.index(f"= {call}")
        assert 'and self._runtime_bool("SECTOR_PLAY_ENABLED", False)' in src[max(0, idx - 1200):idx]


def test_shadow_only_when_live_off():
    src = (ROOT / "trading_bot.py").read_text(encoding="utf-8")
    idx = src.index("sector_play_run_shadow(\n")
    win = src[max(0, idx - 900):idx]
    assert 'not self._runtime_bool("SECTOR_PLAY_ENABLED", False)' in win
    assert 'self._runtime_bool("SECTOR_PLAY_SHADOW_ENABLED", False)' in win


def test_start_config_live_off_shadow_on_thinking_off():
    env = json.loads((ROOT / "config" / "v2_start_config.json").read_text(encoding="utf-8"))["env_overrides"]
    assert env["SECTOR_PLAY_ENABLED"] == "false"
    assert env["SECTOR_PLAY_SHADOW_ENABLED"] == "true"
    assert env["CLAUDE_THINKING_SECTOR_PLAY"] == "off"


def test_kr_map_uses_verified_etf_codes():
    assert set(sp.KR_SECTOR_MAP) == {"091160.KS", "143860.KS", "139270.KS", "449450.KS", "305720.KS"}
    assert set(sp.KR_SECTOR_NAMES) == set(sp.KR_SECTOR_MAP)
    dg = (ROOT / "phase1_trainer" / "digest_builder.py").read_text(encoding="utf-8")
    for bad in ("227550.KS", "139220.KS", "309230.KS"):
        assert bad not in dg


def _runner(calls):
    def run(market_mode, digest_summary, max_plays, judgments_out, **kw):
        calls.append(kw)
        sp._record_judgment(judgments_out, "KR", "207940", "143860.KS", 2.0, {"close": 1, "change_pct": 0.5},
                            {"action": "BUY", "confidence": 0.6, "reason": "r"})
        sp._record_judgment(judgments_out, "KR", "128940", "143860.KS", 2.0, None, None)
        return []
    return run


def test_shadow_once_per_session_and_records_skip_and_failures(tmp_path):
    led = tmp_path / "s.jsonl"
    now = datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc)   # KST 09:30
    calls = []
    n = sp.run_shadow("KR", {"143860.KS": 2.0}, "MODERATE_BULL", ledger=led, now=now, runner=_runner(calls),
                      meta={"digest_date": "2026-12-07"})
    assert n == 3 and len(calls) == 1 and calls[0] == {"kr_sectors": {"143860.KS": 2.0}}
    rows = [json.loads(l) for l in led.read_text(encoding="utf-8").splitlines()]
    assert rows[0]["kind"] == "trigger" and rows[0]["session"] == "2026-12-07" and rows[0]["digest_date"] == "2026-12-07"
    assert rows[1]["would_buy"] is True and rows[2]["judge_ok"] is False
    # 같은 세션 재호출 → Claude 호출·행 추가 없음
    assert sp.run_shadow("KR", {"143860.KS": 2.0}, "MODERATE_BULL", ledger=led, now=now, runner=_runner(calls)) == 0
    assert len(calls) == 1
    # US는 별개 시장 — 따로 1회
    assert sp.run_shadow("US", {"XLF": 2.0}, "MODERATE_BULL", ledger=led, now=now, runner=_runner(calls)) == 3


def test_shadow_skips_without_digest_and_fails_open(tmp_path):
    led = tmp_path / "s.jsonl"
    assert sp.run_shadow("KR", {}, "MODERATE_BULL", ledger=led, runner=_runner([])) == 0 and not led.exists()

    def boom(**kw):
        raise RuntimeError("x")
    assert sp.run_shadow("KR", {"143860.KS": 2.0}, "MODERATE_BULL", ledger=led, runner=boom) == 1
    assert json.loads(led.read_text(encoding="utf-8"))["error"] == "x"


def test_session_date_us_uses_new_york():
    now = datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc)   # KST 12-08 11:00, NY 12-07 21:00
    assert sp.session_date_for("US", now) == "2026-12-07"
    assert sp.session_date_for("KR", now) == "2026-12-08"
