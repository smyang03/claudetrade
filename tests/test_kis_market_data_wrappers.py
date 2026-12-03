from __future__ import annotations

from unittest.mock import Mock, patch

import kis_api


def test_kr_orderbook_wrapper_returns_degraded_on_timeout() -> None:
    with patch.object(kis_api, "_kis_get", side_effect=TimeoutError("timeout")):
        row = kis_api.get_kr_orderbook_snapshot("token", "005930")

    assert row["source"] == "kis_orderbook"
    assert row["data_quality"] == "ERROR"
    assert "orderbook" in row["missing_fields"]


def _vi(payload):
    response = Mock()
    response.status_code = 200
    response.raise_for_status.return_value = None
    response.json.return_value = payload
    calls = []

    def fake_get(*a, **k):
        calls.append(k.get("params") or (a[2] if len(a) > 2 else None))
        return response
    with patch.object(kis_api, "_kis_get", side_effect=fake_get):
        row = kis_api.get_kr_vi_state("token", "069640", session_date="20261203")
    return row, response


# 12-03 실측 응답 형식(FHPST01390000, 당일 VI 발동 목록)
_ROW = {"hts_kor_isnm": "x", "mksc_shrn_iscd": "069640", "vi_cls_code": "N", "bsop_date": "20261203",
        "cntg_vi_hour": "195948", "vi_cncl_hour": "200214", "vi_kind_code": "2", "vi_prc": "1275", "vi_count": "2"}


def test_kr_vi_active_when_latest_trigger_not_released() -> None:
    older = {**_ROW, "cntg_vi_hour": "100000", "vi_cncl_hour": "100200"}
    live = {**_ROW, "vi_cls_code": "Y", "cntg_vi_hour": "140000", "vi_cncl_hour": "", "vi_prc": "1300"}
    row, _ = _vi({"rt_cd": "0", "output": [older, live]})
    assert row["source"] == "kis_vi" and row["data_quality"] == "OK"
    assert row["vi_active"] is True and row["vi_trigger_price"] == 1300.0


def test_kr_vi_released_or_no_event_is_inactive() -> None:
    row, _ = _vi({"rt_cd": "0", "output": [_ROW]})
    assert row["vi_active"] is False and row["vi_count_today"] == 2
    row, _ = _vi({"rt_cd": "0", "output": []})
    assert row["vi_active"] is False and row["data_quality"] == "OK"
    row, _ = _vi({"rt_cd": "0", "output": [{**_ROW, "mksc_shrn_iscd": "005930", "vi_cls_code": "Y", "vi_cncl_hour": ""}]})
    assert row["vi_active"] is False                                   # 다른 종목 행은 무시


def test_kr_vi_business_error_is_degraded_not_safe() -> None:
    # 12-03 이전 결함: 없는 TR → rt_cd 1인데 OK·vi_active False(= 안전)로 돌려줬다
    row, _ = _vi({"rt_cd": "1", "msg_cd": "OPSQ0002", "msg1": "없는 서비스 코드 입니다", "output": None})
    assert row["data_quality"] != "OK" and "vi" in row["missing_fields"]


def test_kr_vi_uses_official_tr_and_required_params() -> None:
    seen = {}

    def fake(**k):
        seen.update(k)
        return {"rt_cd": "0", "output": []}
    with patch.object(kis_api, "_kis_market_data_get", side_effect=fake):
        kis_api.get_kr_vi_state("token", "069640", session_date="20261203")
    assert seen["tr_id"] == "FHPST01390000"
    p = seen["params"]
    assert p["FID_COND_SCR_DIV_CODE"] == "20139" and p["FID_INPUT_ISCD"] == "069640" and p["FID_INPUT_DATE_1"] == "20261203"
    assert {"FID_MRKT_CLS_CODE", "FID_RANK_SORT_CLS_CODE", "FID_DIV_CLS_CODE"} <= set(p)


def test_hashkey_not_requested_by_default(monkeypatch) -> None:
    monkeypatch.delenv("KIS_ORDER_HASHKEY", raising=False)
    called = []
    monkeypatch.setattr(kis_api, "get_hashkey", lambda *a, **k: called.append(1) or "H")
    h = kis_api._attach_hashkey({"hashkey": "stale"}, {"a": 1}, "tok")
    assert called == [] and "hashkey" not in h
    monkeypatch.setenv("KIS_ORDER_HASHKEY", "true")
    h = kis_api._attach_hashkey({}, {"a": 1}, "tok")
    assert called == [1] and h["hashkey"] == "H"
