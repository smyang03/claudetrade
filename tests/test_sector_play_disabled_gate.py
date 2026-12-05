# -*- coding: utf-8 -*-
"""12-05 운영자 결정 — sector_play(US·KR Tier2)는 SECTOR_PLAY_ENABLED로만 켜지고 기본·라이브 모두 꺼짐."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_both_tier2_blocks_are_gated_default_off():
    src = (ROOT / "trading_bot.py").read_text(encoding="utf-8")
    gates = re.findall(r'self\._runtime_bool\("SECTOR_PLAY_ENABLED", False\)', src)
    assert len(gates) == 2
    for call in ("run_sector_plays(", "run_kr_sector_plays("):
        idx = src.index(f"= {call}")
        window = src[max(0, idx - 1200):idx]
        assert 'self._runtime_bool("SECTOR_PLAY_ENABLED", False)' in window


def test_start_config_keeps_sector_play_off():
    cfg = json.loads((ROOT / "config" / "v2_start_config.json").read_text(encoding="utf-8"))
    assert cfg["env_overrides"]["SECTOR_PLAY_ENABLED"] == "false"
