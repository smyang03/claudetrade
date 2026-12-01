# -*- coding: utf-8 -*-
"""레인 원장 manifest 내결함성(11-27) — 전에는 한 줄만 깨져도 그 레인 보호 집합이 통째로 비었다.
+ kis_api.find_kr_order_truth_by_session 모호성(후보 둘 이상이면 예외)."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import kis_api
import risk_manager as R


def _led(tmp_path: Path, name: str, lines: list[bytes]) -> Path:
    p = tmp_path / name
    p.write_bytes(b"\n".join(lines) + b"\n")
    return p


J = lambda o: json.dumps(o, ensure_ascii=False).encode("utf-8")  # noqa: E731
POS = lambda t, s: J({"kind": "position", "ticker": t, "name": "한글종목", "status": s})  # noqa: E731


def test_broken_middle_line_keeps_other_rows(tmp_path):
    m = R.us_earnings_t1_manifest(_led(tmp_path, "a.jsonl", [POS("AAA", "OPEN"), b'{"kind": "position", "ticker": "BB',
                                                              POS("CCC", "OPEN"), J({"kind": "order", "order_no": "1"})]))
    assert m["open_tickers"] == {"AAA", "CCC"} and m["order_nos"] == {"1"}


def test_bad_utf8_bytes_do_not_empty_the_file(tmp_path):
    """read_text는 깨진 바이트 하나로 파일 전체가 실패했다(원장에 한글 종목명)."""
    half_hangul = bytes([0xED, 0x95])                                  # UTF-8 한글 3바이트 중 2바이트만(의도적 깨짐)
    line = J({"kind": "position", "ticker": "EEE", "status": "OPEN"})[:-1] + b', "n": "' + half_hangul + b'"}'
    m = R.us_earnings_t1_manifest(_led(tmp_path, "b.jsonl", [POS("AAA", "OPEN"), line]))
    assert m["open_tickers"] == {"AAA", "EEE"}


def test_non_dict_rows_are_skipped(tmp_path):
    m = R.us_earnings_t1_manifest(_led(tmp_path, "c.jsonl", [b"null", b"[1, 2]", b"7", POS("OKK", "OPEN")]))
    assert m["open_tickers"] == {"OKK"}


def test_glued_line_keeps_complete_tail_row(tmp_path):
    """전원 단절로 줄바꿈 없이 끊긴 꼬리에 다음 행(새 OPEN)이 붙은 경우."""
    m = R.us_earnings_t1_manifest(_led(tmp_path, "d.jsonl", [POS("OLD", "CLOSED"),
                                                              b'{"kind": "order", "ticker": "Z", "ord' + POS("NEW", "OPEN")]))
    assert m["open_tickers"] == {"NEW"}


def test_broken_latest_position_is_uncertain_protected_until_next_row(tmp_path):
    """깨진 최신 OPEN을 건너뛰면 이전 CLOSED가 살아남아 보호가 풀린다 → 마지막 언급이면 불확실 보유로 보호."""
    p = _led(tmp_path, "e.jsonl", [POS("OLD", "OPEN"), POS("OLD", "CLOSED"), b'{"kind": "position", "ticker": "OLD", "stat'])
    assert R.us_earnings_t1_manifest(p)["open_tickers"] == {"OLD"}
    h = R.lane_manifest_health()[str(p)]
    assert h["state"] == "partial" and h["uncertain"] == ["OLD"] and h["bad_lines"] == 1
    p2 = _led(tmp_path, "f.jsonl", [b'{"kind": "position", "ticker": "TMP", "stat', POS("TMP", "CLOSED")])
    assert R.us_earnings_t1_manifest(p2)["open_tickers"] == frozenset()          # 다음 행이 오면 풀린다(영구 보호 아님)
    p3 = _led(tmp_path, "g.jsonl", [b'{"kind": "order", "ticker": "ORD", "order_n'])
    assert R.us_earnings_t1_manifest(p3)["open_tickers"] == frozenset()          # 주문 행만 깨진 건 보호 안 함


def test_unreadable_file_uses_last_fully_good_value_only(tmp_path):
    p = _led(tmp_path, "h.jsonl", [POS("A1", "OPEN"), POS("B1", "OPEN")])
    assert R.us_earnings_t1_manifest(p)["open_tickers"] == {"A1", "B1"}
    p.write_bytes(POS("A1", "OPEN") + b"\n" + b'{"broken\n')
    assert R.us_earnings_t1_manifest(p)["open_tickers"] == {"A1"}              # 부분 손상 — last-good에 저장 안 함
    real = Path.read_bytes
    with patch.object(Path, "read_bytes", lambda self: (_ for _ in ()).throw(PermissionError("locked")) if self == p else real(self)):
        assert R.us_earnings_t1_manifest(p)["open_tickers"] == {"A1", "B1"}
    assert R.lane_manifest_health()[str(p)]["state"] == "unreadable"


def test_missing_and_contract_unchanged(tmp_path):
    assert R.us_earnings_t1_manifest(tmp_path / "none.jsonl") == {"open_tickers": frozenset(), "order_nos": frozenset()}
    m = R.us_earnings_t1_manifest(_led(tmp_path, "i.jsonl", [POS("ABC", "OPEN"), POS("XYZ", "OPEN"), POS("XYZ", "CLOSED")]))
    assert m["open_tickers"] == {"ABC"}


def _rows(*nos):
    return [{"ticker": "234340", "side": "buy", "order_qty": 23, "order_no": n, "order_time": f"0840{i:02d}"} for i, n in enumerate(nos)]


def test_truth_by_session_unique_none_and_ambiguous():
    with patch.object(kis_api, "inquire_daily_ccld_kr", return_value=_rows("0000951600")):
        assert kis_api.find_kr_order_truth_by_session("t", ticker="234340", side="buy", session="20261127", qty=23)["order_no"] == "0000951600"
    with patch.object(kis_api, "inquire_daily_ccld_kr", return_value=_rows("0000951600")):
        assert kis_api.find_kr_order_truth_by_session("t", ticker="234340", side="buy", session="20261127", qty=23,
                                                      exclude_order_nos=("951600",)) is None      # 앞자리 0 무시
    with patch.object(kis_api, "inquire_daily_ccld_kr", return_value=_rows("1", "2")):
        with pytest.raises(kis_api.AmbiguousOrderTruth):
            kis_api.find_kr_order_truth_by_session("t", ticker="234340", side="buy", session="20261127", qty=23)
    with patch.object(kis_api, "inquire_daily_ccld_kr", return_value=_rows("1", "2")):
        assert kis_api.find_kr_order_truth_by_session("t", ticker="234340", side="buy", session="20261127", qty=23,
                                                      exclude_order_nos=("1",))["order_no"] == "2"
