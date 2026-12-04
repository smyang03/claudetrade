"""
telegram_commander.py — 텔레그램 명령어 수신 & 처리

봇에서 메시지를 보내면 명령어를 인식해서 응답.
trading_bot.py의 TradingBot 인스턴스에 접근해 실제 동작 수행.

사용법: TradingBot 생성 후 commander.start(bot) 호출
"""
from __future__ import annotations

import os
import json
import secrets
import threading
import time
import requests
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from logger import get_trading_logger
from runtime.market_resolver import infer_ticker_market, resolve_position_market
from telegram_reporter import (
    _display_ticker,
    _ko_action,
    _ko_analyst,
    _ko_mode,
    _ko_path,
    _ko_reason,
    _ko_result,
    _ko_source,
    _ko_strategy,
)
from bot.log_sanitizer import mask_secrets

log = get_trading_logger()
KST = ZoneInfo("Asia/Seoul")
COMMON_ORDER_MIN_KRW = 50_000
COMMON_ORDER_MAX_KRW = 5_000_000

TOKEN   = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", ""))
DANGER_CONFIRM_TTL_SEC = 30
DANGER_CONFIRM_PREFIX = "CONFIRM_"
_pending_danger_confirms: dict[str, dict] = {}
_pending_danger_lock = threading.Lock()


def _start_config_path() -> Path:
    raw = str(os.getenv("V2_START_CONFIG_PATH") or "config/v2_start_config.json")
    path = Path(raw)
    if not path.is_absolute():
        path = Path(__file__).parent / path
    return path


def _start_config_common_order_krw() -> int:
    path = _start_config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception:
        data = {}
    if isinstance(data, dict):
        overrides = data.get("env_overrides")
        if isinstance(overrides, dict):
            raw = overrides.get("MAX_ORDER_KRW")
            if raw not in (None, ""):
                try:
                    return int(float(str(raw).replace(",", "").strip()))
                except Exception:
                    pass
        raw = data.get("MAX_ORDER_KRW")
        if raw not in (None, ""):
            try:
                return int(float(str(raw).replace(",", "").strip()))
            except Exception:
                pass
    raw_env = os.getenv("MAX_ORDER_KRW", "")
    try:
        return int(float(str(raw_env).replace(",", "").strip())) if raw_env else 0
    except Exception:
        return 0


def _bot_runtime_mode(bot) -> str:
    is_paper = getattr(bot, "is_paper", None)
    if is_paper is True:
        return "paper"
    if is_paper is False:
        return "live"
    mode = str(getattr(bot, "_mode", "") or "").strip().lower()
    if mode in {"paper", "live"}:
        return mode
    return "unknown"


class StartConfigWriteError(RuntimeError):
    pass


def _load_start_config_for_write(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception as exc:
        raise StartConfigWriteError(f"start config read failed: {path}") from exc

    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise StartConfigWriteError(f"start config is invalid JSON: {path}") from exc

    if not isinstance(data, dict):
        raise StartConfigWriteError("start config root must be object")
    overrides = data.get("env_overrides")
    if overrides is not None and not isinstance(overrides, dict):
        raise StartConfigWriteError("start config env_overrides must be object")
    return data


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except Exception as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        raise StartConfigWriteError(f"start config write failed: {path}") from exc


def _write_start_config_common_order_krw(amount: int) -> None:
    path = _start_config_path()
    data = _load_start_config_for_write(path)
    overrides = data.get("env_overrides")
    if not isinstance(overrides, dict):
        overrides = {}
        data["env_overrides"] = overrides
    for key in ("MAX_ORDER_KRW", "KR_FIXED_ORDER_KRW", "US_FIXED_ORDER_KRW", "PATHB_FIXED_ORDER_KRW"):
        overrides[key] = str(int(amount))
        if key in data and key != "MAX_ORDER_KRW":
            data[key] = int(amount)
    data["updated_at"] = datetime.now(KST).isoformat(timespec="seconds")
    data["updated_by"] = "telegram_order_size_control"
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _format_common_order_limit(bot) -> str:
    current = int(getattr(getattr(bot, "risk", None), "max_order_krw", 0) or 0)
    next_amount = _start_config_common_order_krw()
    runtime_mode = _bot_runtime_mode(bot)
    if next_amount > 0 and next_amount != current:
        if runtime_mode == "paper":
            return f"공통 최대주문: <b>{current:,}원</b> (live 시작 설정 {next_amount:,}원)"
        if runtime_mode == "live":
            return f"공통 최대주문: <b>{current:,}원</b> (재시작 후 {next_amount:,}원)"
        return f"공통 최대주문: <b>{current:,}원</b> (시작 설정 {next_amount:,}원)"
    if current > 0:
        return f"공통 최대주문: <b>{current:,}원</b>"
    if next_amount > 0:
        return f"공통 최대주문: <b>{next_amount:,}원</b>"
    return "공통 최대주문: 설정 없음"

HELP_TEXT = """━━━━━━━━━━━━━━━━━━━━━━
📋 <b>명령어 목록</b>
━━━━━━━━━━━━━━━━━━━━━━
<b>조회</b>
  ? / /help /menu — 버튼 메뉴 및 도움말
  /s  /status    — 현재 상태 (모드·포지션·손익)
  /p  /pnl       — 오늘 손익 + 분석가 성과
  /trades        — 전체 매매내역 (기본 20건)
                   예) /trades 30  /trades 005930
  /pos           — 보유 포지션 목록
  /review        — 보유 포지션 즉시 Claude 재판단 (매도 권고면 즉시 매도)
  /mode          — 현재 합의 모드
  /brain         — 누적 학습 요약
  /credit        — AI 크레딧 사용량
  /risk          — 리스크 파라미터 현황
  /capacity      — A플랜/PathB 매수 가능 상태와 여력

<b>설정</b>
  /setorder [금액]     — 최대 주문금액 변경  예) /setorder 300000
  /setloss [숫자]      — 일일 손실 한도 변경 %  예) /setloss -5.0
  /setsl [숫자]        — 종목당 손절 기준 변경 %  예) /setsl -3.0
  /settp [숫자]        — 기본 목표가 기준 변경 %  예) /settp 6.0
  /trail on|off        — 트레일링 스탑 켜기/끄기
  /trail_pct [숫자]    — 트레일링 폭 변경 %  예) /trail_pct 2
  /trail_analyst on|off — 목표가 도달 시 분석가 합의 켜기/끄기
  /entry               — 진입 우선순위 임계값 상태 조회
  /entry on|off        — 임계값 활성/비활성 토글
  /entry cutoff [값]   — 임계값 변경  예) /entry cutoff 0.3

<b>액션</b>
  /claude        — Claude 긴급 재판단 트리거
  /close [종목]  — 특정 종목 즉시 청산
                   예) /close 005930
  /closeall      — 전체 포지션 청산 ⚠️

<b>정보</b>
  /judge         — 오늘 아침 판단 요약
━━━━━━━━━━━━━━━━━━━━━━"""
HELP_TEXT += """

<b>손실클러스터</b>
  /stop_cluster [KR|US]        현재 손실클러스터 차단 상태
  /stop_cluster_reset [KR|US]  시장 클러스터 카운터 해제
                               당일 손절 종목 재진입 차단은 유지
"""

HELP_TEXT += """

<b>수동 시장 명령</b>
  /claude [KR|US]       활성 시장 Claude 재판단
  /rescreen [KR|US]     활성 시장 후보 재선정
"""


MENU_CALLBACK_PREFIX = "ct:"

_CALLBACK_COMMANDS: dict[str, str] = {
    "status": "/status",
    "health": "/health",
    "pnl": "/pnl",
    "positions": "/positions",
    "picks": "/picks",
    "errors": "/errors",
    "credit": "/credit",
    "judge": "/judge",
    "trades": "/trades",
    "trades_30": "/trades 30",
    "brain": "/brain",
    "brain_pending": "/brain_pending",
    "mode": "/mode",
    "risk": "/risk",
    "claude_kr": "/claude KR",
    "claude_us": "/claude US",
    "rescreen_kr": "/rescreen KR",
    "rescreen_us": "/rescreen US",
    "review_kr": "/review KR",
    "review_us": "/review US",
    "halt": "/halt",
    "resume": "/resume",
    "pathb_status": "/pathb_status",
    "pathb_on": "/pathb_on",
    "pathb_off": "/pathb_off",
    "stop_cluster_kr": "/stop_cluster KR",
    "stop_cluster_us": "/stop_cluster US",
    "stop_cluster_reset_kr": "/stop_cluster_reset KR",
    "stop_cluster_reset_us": "/stop_cluster_reset US",
    "setorder_100k": "/setorder 100000",
    "setorder_200k": "/setorder 200000",
    "setorder_300k": "/setorder 300000",
    "setorder_500k": "/setorder 500000",
    "setloss_3": "/setloss -3.0",
    "setloss_5": "/setloss -5.0",
    "setloss_7": "/setloss -7.0",
    "setsl_2": "/setsl -2.0",
    "setsl_3": "/setsl -3.0",
    "setsl_5": "/setsl -5.0",
    "settp_4": "/settp 4.0",
    "settp_6": "/settp 6.0",
    "settp_8": "/settp 8.0",
    "trail_on": "/trail on",
    "trail_off": "/trail off",
    "trail_analyst_on": "/trail_analyst on",
    "trail_analyst_off": "/trail_analyst off",
    "trail_pct_1": "/trail_pct 1",
    "trail_pct_2": "/trail_pct 2",
    "trail_pct_3": "/trail_pct 3",
    "entry_status": "/entry",
    "entry_on": "/entry on",
    "entry_off": "/entry off",
    "entry_cutoff_02": "/entry cutoff 0.2",
    "entry_cutoff_03": "/entry cutoff 0.3",
    "entry_cutoff_05": "/entry cutoff 0.5",
}


def _send(text: str, reply_markup: dict | None = None):
    if not TOKEN or not CHAT_ID:
        return
    try:
        payload = {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            json=payload,
            timeout=10,
        )
    except Exception as e:
        log.error(f"[commander] 전송 실패: {mask_secrets(e)}")


def _answer_callback_query(callback_id: str, text: str = "") -> None:
    if not TOKEN or not callback_id:
        return
    try:
        payload = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        requests.post(
            f"https://api.telegram.org/bot{TOKEN}/answerCallbackQuery",
            json=payload,
            timeout=10,
        )
    except Exception as e:
        log.error(f"[commander] callback 응답 실패: {mask_secrets(e)}")


def _edit_message_text(chat_id: str, message_id: int, text: str, reply_markup: dict | None = None) -> bool:
    if not TOKEN or not chat_id or not message_id:
        return False
    try:
        payload = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        resp = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/editMessageText",
            json=payload,
            timeout=10,
        )
        if resp.ok:
            return True
        try:
            description = str(resp.json().get("description") or "")
        except Exception:
            description = resp.text
        if "message is not modified" in description.lower():
            return True
        log.warning(f"[commander] callback 메시지 수정 실패: {mask_secrets(description)}")
        return False
    except Exception as e:
        log.error(f"[commander] callback 메시지 수정 예외: {mask_secrets(e)}")
        return False


def _new_confirm_nonce() -> str:
    return f"{DANGER_CONFIRM_PREFIX}{secrets.token_hex(3).upper()}"


def _is_confirm_nonce(value: str) -> bool:
    return str(value or "").strip().upper().startswith(DANGER_CONFIRM_PREFIX)


def _position_snapshot(bot, ticker: str = "") -> list[dict]:
    positions = list(getattr(getattr(bot, "risk", None), "positions", []) or [])
    ticker_key = str(ticker or "").strip().upper()
    snapshot: list[dict] = []
    for pos in positions:
        pos_ticker = str(pos.get("ticker", "") or "").strip()
        if not pos_ticker:
            continue
        if ticker_key and pos_ticker.upper() != ticker_key:
            continue
        try:
            market = bot._ticker_market(pos_ticker)
        except Exception:
            market = str(pos.get("market") or "").upper()
        snapshot.append(
            {
                "market": market,
                "ticker": pos_ticker,
                "qty": int(pos.get("qty", 0) or 0),
                "name": str(pos.get("name", "") or ""),
            }
        )
    return snapshot


def _danger_command_spec(cmd: str, args: list[str], bot) -> dict | None:
    cmd_key = str(cmd or "").strip().lower()
    clean_args = [str(arg).strip() for arg in args if str(arg).strip()]
    if clean_args and _is_confirm_nonce(clean_args[-1]):
        clean_args = clean_args[:-1]

    if cmd_key == "/close":
        if not clean_args:
            return None
        ticker = clean_args[0].upper()
        snapshot = _position_snapshot(bot, ticker)
        return {
            "cmd": cmd_key,
            "args": [ticker],
            "key": f"{cmd_key}:{ticker}",
            "label": f"{_display_symbol(ticker)} 수동 청산",
            "target_detail": f"대상: {_display_symbol(ticker)}",
            "snapshot": {"positions": snapshot},
        }
    if cmd_key in {"/closeall", "/panic"}:
        snapshot = _position_snapshot(bot)
        label = "긴급 중지 후 전체 포지션 청산" if cmd_key == "/panic" else "전체 포지션 청산"
        return {
            "cmd": cmd_key,
            "args": [],
            "key": cmd_key,
            "label": label,
            "target_detail": f"대상: {len(snapshot)}개 포지션",
            "snapshot": {"positions": snapshot},
        }
    if cmd_key in {"/pathb_kill", "/pathb_closeall"}:
        label = "B플랜 긴급 중지" if cmd_key == "/pathb_kill" else "B플랜 전체 청산 요청"
        market = str(getattr(bot, "current_market", "") or "KR").upper()
        return {
            "cmd": cmd_key,
            "args": [],
            "key": cmd_key,
            "label": label,
            "target_detail": f"대상 시장: {market}",
            "snapshot": {"market": market},
        }
    return None


def _store_danger_confirm(spec: dict) -> str:
    nonce = _new_confirm_nonce()
    record = {
        **spec,
        "nonce": nonce,
        "expires_at": time.monotonic() + DANGER_CONFIRM_TTL_SEC,
        "used": False,
    }
    with _pending_danger_lock:
        _pending_danger_confirms[nonce] = record
    return nonce


def _consume_danger_confirm(nonce: str, expected_key: str = "") -> tuple[dict | None, str]:
    key = str(nonce or "").strip().upper()
    with _pending_danger_lock:
        record = _pending_danger_confirms.get(key)
        if not record:
            return None, "확인 코드가 일치하지 않습니다. 다시 명령을 입력하세요."
        if bool(record.get("used")):
            _pending_danger_confirms.pop(key, None)
            return None, "이미 사용된 확인 코드입니다."
        if time.monotonic() > float(record.get("expires_at", 0) or 0):
            _pending_danger_confirms.pop(key, None)
            return None, "확인 시간이 만료되었습니다. 다시 명령을 입력하세요."
        stored_key = str(record.get("key") or "")
        if expected_key and str(expected_key or "") != stored_key:
            return None, "확인 코드가 현재 명령과 일치하지 않습니다. 올바른 명령으로 다시 입력하세요."
        _pending_danger_confirms.pop(key, None)
        record["used"] = True
        return record, ""


def _format_danger_confirm_prompt(spec: dict, nonce: str) -> str:
    command = str(spec.get("cmd") or "")
    args = " ".join(str(arg) for arg in (spec.get("args") or []) if str(arg))
    confirm_cmd = " ".join(part for part in [command, args, nonce] if part).strip()
    return (
        f"⚠️ <b>{spec.get('label', '위험 명령')} 확인 필요</b>\n\n"
        f"{spec.get('target_detail', '')}\n"
        f"유효시간: {DANGER_CONFIRM_TTL_SEC}초\n\n"
        "실행하려면 확인 버튼을 누르거나 아래 명령을 그대로 입력하세요.\n"
        f"<code>{confirm_cmd}</code>"
    )


def _current_position(bot, ticker: str) -> dict | None:
    ticker_key = str(ticker or "").upper()
    if not ticker_key:
        return None
    return next(
        (
            pos
            for pos in list(getattr(getattr(bot, "risk", None), "positions", []) or [])
            if str(pos.get("ticker", "") or "").upper() == ticker_key
        ),
        None,
    )


def _qty_change_warning(bot, ticker: str, before_qty: int) -> str:
    if not before_qty:
        return ""
    current = _current_position(bot, ticker)
    if not current:
        return ""
    current_qty = int(current.get("qty", 0) or 0)
    if current_qty == before_qty:
        return ""
    return f"⚠️ 수량 변경 감지 {before_qty}주→{current_qty}주\n"


def _cmd_close_snapshot(bot, ticker: str, snapshot: dict) -> str:
    ticker_key = str(ticker or "").upper()
    positions = list((snapshot or {}).get("positions") or [])
    before = next(
        (
            item
            for item in positions
            if str(item.get("ticker", "") or "").upper() == ticker_key
        ),
        None,
    )
    before_qty = int((before or {}).get("qty", 0) or 0)
    return _qty_change_warning(bot, ticker_key, before_qty) + _cmd_close(bot, ticker_key)


def _cmd_closeall_snapshot(bot, snapshot: dict) -> str:
    positions = list((snapshot or {}).get("positions") or [])
    if not positions:
        return "📌 실행 대상 포지션 없음"
    results = []
    for item in positions:
        ticker = str(item.get("ticker", "") or "").strip()
        if not ticker:
            continue
        before_qty = int(item.get("qty", 0) or 0)
        current = _current_position(bot, ticker)
        if not current:
            results.append(f"📌 {_display_symbol(ticker)} 포지션 없음")
            continue
        results.append(_qty_change_warning(bot, ticker, before_qty) + _cmd_close(bot, ticker.upper()))
    return "\n\n".join(results) + f"\n\n✅ 확인된 청산 요청 처리 완료 ({len(positions)}건)"


def _execute_danger_confirm(record: dict, bot) -> str:
    cmd = str(record.get("cmd") or "").lower()
    args = list(record.get("args") or [])
    snapshot = dict(record.get("snapshot") or {})
    if cmd == "/close":
        if not args:
            return "❌ 종목코드를 확인할 수 없습니다."
        return _cmd_close_snapshot(bot, str(args[0]).upper(), snapshot)
    if cmd == "/closeall":
        return _cmd_closeall_snapshot(bot, snapshot)
    if cmd == "/panic":
        try:
            from interface.v2_telegram import handle_v2_command

            msg = handle_v2_command("/panic", bot)
        except Exception as exc:
            msg = f"V2 panic 처리 실패: {exc}"
        try:
            return msg + "\n\n" + _cmd_closeall_snapshot(bot, snapshot)
        except Exception as exc:
            return msg + f"\n\n전체 청산 요청 실패: {exc}"
    if cmd in {"/pathb_kill", "/pathb_closeall"}:
        try:
            from interface.v2_telegram import handle_v2_command

            if cmd == "/pathb_closeall":
                market = str(snapshot.get("market") or "").upper() or None
                return handle_v2_command(cmd, bot, market_override=market)
            return handle_v2_command(cmd, bot)
        except Exception as exc:
            return f"V2 명령 처리 실패: {exc}"
    return "지원하지 않는 확인 명령입니다."


def _danger_confirm_gate(cmd: str, args: list[str], bot) -> tuple[bool, str | None]:
    spec = _danger_command_spec(cmd, args, bot)
    if spec is None and args and _is_confirm_nonce(str(args[-1])) and str(cmd or "").lower() in {
        "/close",
        "/closeall",
        "/panic",
        "/pathb_kill",
        "/pathb_closeall",
    }:
        return True, "확인 코드가 일치하지 않습니다. 다시 명령을 입력하세요."
    if spec is None:
        return False, None
    nonce_arg = str(args[-1]).strip().upper() if args and _is_confirm_nonce(str(args[-1])) else ""
    if nonce_arg:
        current_key = str(spec.get("key") or "")
        record, error = _consume_danger_confirm(nonce_arg, current_key)
        if error:
            return True, error
        return True, _execute_danger_confirm(record, bot)
    snapshot = spec.get("snapshot") if isinstance(spec.get("snapshot"), dict) else {}
    if cmd in {"/close", "/closeall"} and not list((snapshot or {}).get("positions") or []):
        return True, "📌 실행 대상 포지션 없음"
    nonce = _store_danger_confirm(spec)
    log.warning(f"[commander] 위험 명령 확인 대기: {spec.get('key')} nonce={nonce}")
    return True, _format_danger_confirm_prompt(spec, nonce)


def _callback_value(action: str, value: str = "") -> str:
    value = str(value or "").strip()
    return f"{MENU_CALLBACK_PREFIX}{action}:{value}" if value else f"{MENU_CALLBACK_PREFIX}{action}"


def _inline_keyboard(rows: list[list[tuple[str, str]]]) -> dict:
    keyboard = []
    for row in rows:
        buttons = [
            {"text": str(label), "callback_data": str(callback_data)}
            for label, callback_data in row
            if label and callback_data
        ]
        if buttons:
            keyboard.append(buttons)
    return {"inline_keyboard": keyboard}


def _safe_handle(command: str, bot) -> str:
    try:
        return _handle(command, bot)
    except Exception as exc:
        return f"{command} 처리 실패: {mask_secrets(exc)}"


def _combine_command_outputs(bot, commands: list[str]) -> str:
    return "\n\n".join(_safe_handle(command, bot) for command in commands)


def _main_menu_keyboard() -> dict:
    return _inline_keyboard(
        [
            [("상태/조회", _callback_value("menu", "info")), ("보유/매도", _callback_value("menu", "positions"))],
            [("후보/Claude", _callback_value("menu", "ops")), ("PathB", _callback_value("menu", "pathb"))],
            [("위험 제어", _callback_value("menu", "risk")), ("설정", _callback_value("menu", "settings"))],
        ]
    )


def _positions_keyboard(bot) -> dict:
    positions = _position_snapshot(bot)
    rows: list[list[tuple[str, str]]] = []
    for item in positions:
        ticker = str(item.get("ticker") or "").upper()
        if not ticker:
            continue
        label = f"매도 {_display_symbol(ticker, item.get('market', ''), item.get('name', ''))}"
        rows.append([(label, _callback_value("danger", f"close:{ticker}"))])
    if positions:
        rows.append([("전체 청산", _callback_value("danger", "closeall"))])
    rows.append([("새로고침", _callback_value("menu", "positions")), ("메인", _callback_value("menu", "main"))])
    return _inline_keyboard(rows)


def _danger_confirm_keyboard(nonce: str) -> dict:
    return _inline_keyboard(
        [
            [("확인 실행", _callback_value("confirm", nonce)), ("취소", _callback_value("cancel", nonce))],
            [("메인", _callback_value("menu", "main"))],
        ]
    )


def _back_keyboard(menu_key: str) -> dict:
    return _inline_keyboard([[("뒤로", _callback_value("menu", menu_key)), ("메인", _callback_value("menu", "main"))]])


def _command_back_menu(command_key: str) -> str:
    if command_key in {"claude_kr", "claude_us", "rescreen_kr", "rescreen_us", "review_kr", "review_us"}:
        return "ops"
    if command_key.startswith("pathb_"):
        return "pathb"
    if command_key in {"halt", "resume"}:
        return "risk"
    if command_key.startswith("stop_cluster"):
        return "stop"
    if command_key.startswith("setorder"):
        return "order"
    if command_key.startswith("setloss"):
        return "loss"
    if command_key.startswith("setsl") or command_key.startswith("settp"):
        return "exits"
    if command_key.startswith("trail"):
        return "trail"
    if command_key.startswith("entry"):
        return "entry"
    return "info"


def _command_result_keyboard(command_key: str, bot) -> dict:
    if command_key == "positions":
        return _positions_keyboard(bot)
    return _back_keyboard(_command_back_menu(command_key))


def _menu_payload(menu_key: str, bot) -> tuple[str, dict]:
    key = str(menu_key or "main").strip().lower()
    if key == "main":
        return (
            "<b>운영 메뉴</b>\n원하는 기능을 선택하세요. 위험 명령은 실행 전 확인을 한 번 더 요구합니다.",
            _main_menu_keyboard(),
        )
    if key == "info":
        return (
            "<b>상태/조회</b>\n계좌, 손익, 후보, 오류, 판단 정보를 조회합니다.",
            _inline_keyboard(
                [
                    [("상태", _callback_value("cmd", "status")), ("헬스", _callback_value("cmd", "health"))],
                    [("손익", _callback_value("cmd", "pnl")), ("보유", _callback_value("cmd", "positions"))],
                    [("후보", _callback_value("cmd", "picks")), ("오류", _callback_value("cmd", "errors"))],
                    [("판단", _callback_value("cmd", "judge")), ("매매내역", _callback_value("cmd", "trades"))],
                    [("AI 크레딧", _callback_value("cmd", "credit")), ("학습", _callback_value("cmd", "brain"))],
                    [("대기 작업", _callback_value("cmd", "brain_pending"))],
                    [("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    if key == "ops":
        return (
            "<b>후보/Claude</b>\n시장별 재판단, 후보 재선정, 보유 포지션 리뷰를 실행합니다.",
            _inline_keyboard(
                [
                    [("Claude KR", _callback_value("cmd", "claude_kr")), ("Claude US", _callback_value("cmd", "claude_us"))],
                    [("Rescreen KR", _callback_value("cmd", "rescreen_kr")), ("Rescreen US", _callback_value("cmd", "rescreen_us"))],
                    [("Review KR", _callback_value("cmd", "review_kr")), ("Review US", _callback_value("cmd", "review_us"))],
                    [("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    if key == "positions":
        return _safe_handle("/positions", bot), _positions_keyboard(bot)
    if key == "pathb":
        return (
            "<b>PathB</b>\nB플랜 상태와 운영 스위치를 제어합니다.",
            _inline_keyboard(
                [
                    [("상태", _callback_value("cmd", "pathb_status"))],
                    [("ON", _callback_value("cmd", "pathb_on")), ("OFF", _callback_value("cmd", "pathb_off"))],
                    [("긴급 중지", _callback_value("danger", "pathb_kill")), ("전체 청산", _callback_value("danger", "pathb_closeall"))],
                    [("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    if key == "risk":
        return (
            "<b>위험 제어</b>\n거래 중지/재개와 전체 청산 계열 명령입니다.",
            _inline_keyboard(
                [
                    [("거래 중지", _callback_value("cmd", "halt")), ("거래 재개", _callback_value("cmd", "resume"))],
                    [("긴급 중지+청산", _callback_value("danger", "panic")), ("전체 청산", _callback_value("danger", "closeall"))],
                    [("손실클러스터", _callback_value("menu", "stop"))],
                    [("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    if key == "stop":
        return (
            "<b>손실클러스터</b>\n시장별 차단 상태 조회와 카운터 해제를 실행합니다.",
            _inline_keyboard(
                [
                    [("KR 조회", _callback_value("cmd", "stop_cluster_kr")), ("US 조회", _callback_value("cmd", "stop_cluster_us"))],
                    [("KR 리셋", _callback_value("cmd", "stop_cluster_reset_kr")), ("US 리셋", _callback_value("cmd", "stop_cluster_reset_us"))],
                    [("위험 제어", _callback_value("menu", "risk")), ("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    if key == "settings":
        return (
            "<b>설정</b>\n주문 금액, 손실 한도, 손절/익절, 트레일링, 진입 임계값을 버튼으로 조정합니다.",
            _inline_keyboard(
                [
                    [("리스크 보기", _callback_value("cmd", "risk"))],
                    [("최대주문", _callback_value("menu", "order")), ("손실한도", _callback_value("menu", "loss"))],
                    [("손절/익절", _callback_value("menu", "exits")), ("트레일링", _callback_value("menu", "trail"))],
                    [("진입임계값", _callback_value("menu", "entry"))],
                    [("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    if key == "order":
        return (
            _safe_handle("/setorder", bot),
            _inline_keyboard(
                [
                    [("10만원", _callback_value("cmd", "setorder_100k")), ("20만원", _callback_value("cmd", "setorder_200k"))],
                    [("30만원", _callback_value("cmd", "setorder_300k")), ("50만원", _callback_value("cmd", "setorder_500k"))],
                    [("설정", _callback_value("menu", "settings")), ("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    if key == "loss":
        return (
            _safe_handle("/setloss", bot),
            _inline_keyboard(
                [
                    [("-3%", _callback_value("cmd", "setloss_3")), ("-5%", _callback_value("cmd", "setloss_5")), ("-7%", _callback_value("cmd", "setloss_7"))],
                    [("설정", _callback_value("menu", "settings")), ("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    if key == "exits":
        return (
            _combine_command_outputs(bot, ["/setsl", "/settp"]),
            _inline_keyboard(
                [
                    [("손절 -2%", _callback_value("cmd", "setsl_2")), ("손절 -3%", _callback_value("cmd", "setsl_3")), ("손절 -5%", _callback_value("cmd", "setsl_5"))],
                    [("익절 4%", _callback_value("cmd", "settp_4")), ("익절 6%", _callback_value("cmd", "settp_6")), ("익절 8%", _callback_value("cmd", "settp_8"))],
                    [("설정", _callback_value("menu", "settings")), ("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    if key == "trail":
        return (
            _combine_command_outputs(bot, ["/trail", "/trail_pct", "/trail_analyst"]),
            _inline_keyboard(
                [
                    [("트레일 ON", _callback_value("cmd", "trail_on")), ("트레일 OFF", _callback_value("cmd", "trail_off"))],
                    [("폭 1%", _callback_value("cmd", "trail_pct_1")), ("폭 2%", _callback_value("cmd", "trail_pct_2")), ("폭 3%", _callback_value("cmd", "trail_pct_3"))],
                    [("분석가 ON", _callback_value("cmd", "trail_analyst_on")), ("분석가 OFF", _callback_value("cmd", "trail_analyst_off"))],
                    [("설정", _callback_value("menu", "settings")), ("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    if key == "entry":
        return (
            _safe_handle("/entry", bot),
            _inline_keyboard(
                [
                    [("상태", _callback_value("cmd", "entry_status")), ("ON", _callback_value("cmd", "entry_on")), ("OFF", _callback_value("cmd", "entry_off"))],
                    [("0.2", _callback_value("cmd", "entry_cutoff_02")), ("0.3", _callback_value("cmd", "entry_cutoff_03")), ("0.5", _callback_value("cmd", "entry_cutoff_05"))],
                    [("설정", _callback_value("menu", "settings")), ("메인", _callback_value("menu", "main"))],
                ]
            ),
        )
    return f"알 수 없는 메뉴입니다: {key}", _main_menu_keyboard()


def _danger_callback_payload(payload: str, bot) -> tuple[str, dict]:
    kind, _, arg = str(payload or "").partition(":")
    kind = kind.strip().lower()
    if kind == "close":
        spec = _danger_command_spec("/close", [arg], bot)
    elif kind == "closeall":
        spec = _danger_command_spec("/closeall", [], bot)
    elif kind == "panic":
        spec = _danger_command_spec("/panic", [], bot)
    elif kind == "pathb_kill":
        spec = _danger_command_spec("/pathb_kill", [], bot)
    elif kind == "pathb_closeall":
        spec = _danger_command_spec("/pathb_closeall", [], bot)
    else:
        spec = None

    if spec is None:
        return "실행 대상을 확인할 수 없습니다.", _main_menu_keyboard()
    snapshot = spec.get("snapshot") if isinstance(spec.get("snapshot"), dict) else {}
    if spec.get("cmd") in {"/close", "/closeall"} and not list((snapshot or {}).get("positions") or []):
        return "📌 실행 대상 포지션 없음", _positions_keyboard(bot)
    nonce = _store_danger_confirm(spec)
    log.warning(f"[commander] 버튼 위험 명령 확인 대기: {spec.get('key')} nonce={nonce}")
    return _format_danger_confirm_prompt(spec, nonce), _danger_confirm_keyboard(nonce)


def _cancel_danger_callback(nonce: str) -> tuple[str, dict]:
    key = str(nonce or "").strip().upper()
    with _pending_danger_lock:
        record = _pending_danger_confirms.pop(key, None)
    if record:
        return "위험 명령을 취소했습니다.", _main_menu_keyboard()
    return "이미 처리되었거나 만료된 확인입니다.", _main_menu_keyboard()


def _confirm_danger_callback(nonce: str, bot) -> tuple[str, dict]:
    record, error = _consume_danger_confirm(nonce)
    if error:
        return error, _main_menu_keyboard()
    return _execute_danger_confirm(record or {}, bot), _main_menu_keyboard()


def _handle_callback_data(data: str, bot) -> tuple[str, dict]:
    raw = str(data or "").strip()
    if not raw.startswith(MENU_CALLBACK_PREFIX):
        return "지원하지 않는 버튼입니다.", _main_menu_keyboard()
    payload = raw[len(MENU_CALLBACK_PREFIX):]
    action, _, rest = payload.partition(":")
    action = action.strip().lower()

    if action == "menu":
        return _menu_payload(rest or "main", bot)
    if action == "cmd":
        key = str(rest or "").strip()
        command = _CALLBACK_COMMANDS.get(key)
        if not command:
            return f"알 수 없는 명령 버튼입니다: {key}", _main_menu_keyboard()
        return _safe_handle(command, bot), _command_result_keyboard(key, bot)
    if action == "danger":
        return _danger_callback_payload(rest, bot)
    if action == "confirm":
        return _confirm_danger_callback(rest, bot)
    if action == "cancel":
        return _cancel_danger_callback(rest)
    return "지원하지 않는 버튼 동작입니다.", _main_menu_keyboard()


def _reply_markup_for_text_command(text: str, bot) -> dict | None:
    first = (str(text or "").strip().split() or [""])[0].lower()
    if first in {"?", "/help", "/h", "/menu", "/start"}:
        return _main_menu_keyboard()
    if first in {"/pos", "/positions"}:
        return _positions_keyboard(bot)
    return None


def _normalize_market_arg(value):
    if value is None:
        return None
    market = str(value).strip().upper()
    if not market:
        return None
    if market in {"KR", "US"}:
        return market
    raise ValueError(market)


def _resolve_command_market(bot, market_arg=None):
    explicit = _normalize_market_arg(market_arg)
    judgment = getattr(bot, "today_judgment", None) or {}
    current = str(getattr(bot, "current_market", "") or "").upper()
    judgment_market = str(judgment.get("market") or "").upper()
    market = explicit or current or judgment_market

    if not market:
        return None, "시장 정보를 확인할 수 없습니다. /claude KR 또는 /claude US 처럼 지정하세요."
    if market not in {"KR", "US"}:
        return None, f"지원하지 않는 시장입니다: {market}. KR 또는 US만 가능합니다."
    if explicit and current and current != explicit:
        return None, f"{explicit} 세션이 현재 활성 상태가 아닙니다. 현재 세션: {current}"
    if judgment_market and judgment_market != market:
        return None, f"{market} 판단이 현재 로드되어 있지 않습니다. 현재 판단: {judgment_market}"
    return market, None


def _command_judgment_ready(bot, market: str, *, require_digest: bool = False):
    judgment = getattr(bot, "today_judgment", None) or {}
    judgment_market = str(judgment.get("market") or "").upper() if isinstance(judgment, dict) else ""
    market_key = str(market or "").upper()
    if not isinstance(judgment, dict) or not judgment:
        return False, f"{market_key} 판단이 아직 로드되지 않았습니다. session_open 이후 실행하세요."
    if judgment_market != market_key:
        return False, f"{market_key} 판단이 현재 로드되어 있지 않습니다. 현재 판단: {judgment_market or '-'}"
    consensus = judgment.get("consensus")
    digest_prompt = str(judgment.get("digest_prompt") or "").strip()
    digest_raw = judgment.get("digest_raw")
    has_digest = bool(digest_prompt) or bool(digest_raw)
    if require_digest and not has_digest:
        return False, f"{market_key} 판단 digest가 없습니다. session_open 이후 실행하세요."
    if not isinstance(consensus, dict) or not consensus:
        return False, f"{market_key} 합의 판단이 아직 로드되지 않았습니다. session_open 이후 실행하세요."
    return True, ""


def _handle(text: str, bot) -> str:
    """명령어 파싱 후 응답 문자열 반환"""
    cmd = text.strip().lower().split()[0]
    args = text.strip().split()[1:]  # 추가 인자 (종목코드 등)
    intercepted, response = _danger_confirm_gate(cmd, args, bot)
    if intercepted:
        return response or ""

    # ── 도움말 ────────────────────────────────────────────────────────────────
    if cmd in ("?", "/help", "/h", "/menu", "/start"):
        return HELP_TEXT

    if cmd in ("/stop_cluster", "/cluster", "/losscluster"):
        return _cmd_stop_cluster(bot, args)

    if cmd in ("/stop_cluster_reset", "/cluster_reset", "/losscluster_reset"):
        return _cmd_stop_cluster_reset(bot, args)

    if cmd in (
        "/health", "/picks", "/errors", "/brain_pending", "/halt", "/resume", "/panic",
        "/buy_capacity", "/capacity",
        # 2026-08-21: 프리마켓(표시 전용). V2_TELEGRAM_COMMANDS 등록만으로는 부족하다 —
        # 이 화이트리스트를 통과해야 handle_v2_command까지 온다.
        "/premarket", "/pre",
        "/pathb_status", "/pathb_on", "/pathb_off", "/pathb_kill", "/pathb_closeall",
    ):
        try:
            from interface.v2_telegram import handle_v2_command
            msg = handle_v2_command(text, bot)
            if cmd == "/panic":
                try:
                    return msg + "\n\n" + _cmd_closeall(bot)
                except Exception as e:
                    return msg + f"\n\n전체 청산 요청 실패: {e}"
            return msg
        except Exception as e:
            return f"V2 명령 처리 실패: {e}"

    # ── 현재 상태 ─────────────────────────────────────────────────────────────
    if cmd in ("/s", "/status"):
        return _cmd_status(bot)

    # ── 손익 ──────────────────────────────────────────────────────────────────
    if cmd in ("/p", "/pnl"):
        return _cmd_pnl(bot)

    # ── 포지션 ────────────────────────────────────────────────────────────────
    if cmd in ("/pos", "/positions"):
        return _cmd_positions(bot)

    # ── 보유 포지션 즉시 Claude 재판단 ───────────────────────────────────────
    if cmd == "/review":
        # /review [KR|US] [ticker]
        market = bot.current_market or "KR"
        ticker_filter = ""
        if args:
            if args[0].upper() in ("KR", "US"):
                market = args[0].upper()
                ticker_filter = args[1].upper() if len(args) > 1 else ""
            else:
                ticker_filter = args[0].upper()
        try:
            bot._refresh_claude_control()
            bot.claude_control["pending_position_review"] = {
                "market": market,
                "ticker": ticker_filter,
                "source": "telegram_review",
                "requested_at": datetime.now(KST).isoformat(timespec="seconds"),
            }
            bot.claude_control["updated_at"] = datetime.now(KST).isoformat(timespec="seconds")
            bot.claude_control["updated_by"] = "telegram"
            bot._save_claude_control()
            target = f"{market} {ticker_filter}" if ticker_filter else market
            return f"✅ {target} 포지션 재판단 큐 등록 — 결과는 텔레그램으로 전송됩니다"
        except Exception as e:
            return f"❌ 재판단 실패: {e}"

    # ── 합의 모드 ─────────────────────────────────────────────────────────────
    if cmd == "/mode":
        return _cmd_mode(bot)

    # ── 학습 요약 ─────────────────────────────────────────────────────────────
    if cmd == "/brain":
        return _cmd_brain(bot)

    # ── 교훈 승인 컨베이어 ────────────────────────────────────────────────────
    if cmd == "/lessons":
        return _cmd_lessons(bot, args)

    # ── 크레딧 ────────────────────────────────────────────────────────────────
    if cmd == "/credit":
        return _cmd_credit()

    # ── 전체 매매 내역 ────────────────────────────────────────────────────────
    if cmd == "/trades":
        return _cmd_trades(bot, args)

    # ── 오늘 판단 요약 ────────────────────────────────────────────────────────
    if cmd == "/judge":
        return _cmd_judge(bot)

    # ── 리스크 파라미터 조회 ──────────────────────────────────────────────────
    if cmd == "/risk":
        return _cmd_risk(bot)

    # ── 최대 주문금액 변경 ────────────────────────────────────────────────────
    if cmd == "/setorder":
        if not args:
            return f"{_format_common_order_limit(bot)}\n변경: /setorder 500000"
        return _cmd_setorder(bot, args[0])

    # ── 일일 손실 한도 변경 ───────────────────────────────────────────────────
    if cmd == "/setloss":
        if not args:
            from risk_manager import HARD_RULES
            return f"현재 일일 손실 한도: <b>{HARD_RULES['max_daily_loss_pct']}%</b>\n변경: /setloss -5.0"
        return _cmd_setloss(bot, args[0])

    # ── 종목당 손절 기준 변경 ─────────────────────────────────────────────────
    if cmd == "/setsl":
        if not args:
            from risk_manager import HARD_RULES
            return f"현재 종목 손절 기준: <b>{HARD_RULES['max_single_loss_pct']}%</b>\n변경: /setsl -3.0"
        return _cmd_setsl(bot, args[0])

    # ── 기본 목표가 변경 ───────────────────────────────────────────────────────
    if cmd == "/settp":
        if not args:
            from risk_manager import HARD_RULES
            return f"현재 기본 목표가: <b>{HARD_RULES['take_profit_pct']}%</b>\n변경: /settp 6.0"
        return _cmd_settp(bot, args[0])

    # ── 트레일링 스탑 설정 ────────────────────────────────────────────────────
    if cmd == "/trail":
        if not args:
            st = "켜짐" if bot.enable_trailing_stop else "꺼짐"
            an = "켜짐" if bot.enable_trailing_analyst else "꺼짐"
            return (f"📈 <b>트레일링 스탑</b>\n"
                    f"  상태: {st}  폭: {bot.trailing_stop_pct*100:.1f}%\n"
                    f"  분석가 합의: {an}\n"
                    f"  변경: /trail on|off")
        return _cmd_trail(bot, args[0])

    if cmd == "/trail_pct":
        if not args:
            return f"현재 트레일링 폭: {bot.trailing_stop_pct*100:.1f}%\n변경: /trail_pct 3"
        return _cmd_trail_pct(bot, args[0])

    if cmd == "/trail_analyst":
        if not args:
            st = "켜짐" if bot.enable_trailing_analyst else "꺼짐"
            return f"현재 분석가 합의: {st}\n변경: /trail_analyst on|off"
        return _cmd_trail_analyst(bot, args[0])

    # ── entry_priority cutoff ─────────────────────────────────────────────────
    if cmd == "/entry":
        if not args:
            return _cmd_entry_status(bot)
        if args[0].lower() in ("on", "off"):
            return _cmd_entry_toggle(bot, args[0].lower())
        if args[0].lower() == "cutoff" and len(args) > 1:
            return _cmd_entry_cutoff(bot, args[1])
        return "사용법: /entry | /entry on|off | /entry cutoff 0.3"

    # ── Claude 긴급 재판단 ────────────────────────────────────────────────────
    if cmd == "/claude":
        return _cmd_reinvoke(bot, args[0] if args else None)

    if cmd == "/rescreen":
        return _cmd_rescreen(bot, args[0] if args else None)

    # ── 특정 종목 청산 ────────────────────────────────────────────────────────
    if cmd == "/close":
        if not args:
            return "❌ 종목코드를 입력하세요.\n예) /close 005930"
        return _cmd_close(bot, args[0].upper())

    # ── 전체 청산 ─────────────────────────────────────────────────────────────
    if cmd == "/closeall":
        return _cmd_closeall(bot)

    return f"❓ 알 수 없는 명령어: {cmd}\n? 를 입력하면 명령어 목록을 볼 수 있습니다."


# ── 명령어 핸들러 구현 ────────────────────────────────────────────────────────

def _legacy_cmd_status(bot) -> str:
    now = datetime.now(KST).strftime("%H:%M")
    lines = [f"⏱ <b>[현재 상태 {now}]</b>"]

    for market in ("KR", "US"):
        if not bot.session_active:
            lines.append(f"\n{market}: 세션 없음")
            continue
        j = bot.today_judgment
        if j.get("market") != market:
            continue
        mode = j.get("consensus", {}).get("mode", "-")
        pnl_pct = bot.risk.daily_pnl / max(bot.risk.session_start_equity, 1) * 100
        pnl_krw = int(bot.risk.daily_pnl)
        pnl_icon = "🟢" if pnl_pct > 0 else "🔴" if pnl_pct < 0 else "⚪"
        lines.append(
            f"\n<b>{market}</b>  모드: {_ko_mode(mode)}\n"
            f"{pnl_icon} 오늘 손익: {pnl_pct:+.2f}%  {pnl_krw:+,}원"
        )

    # 포지션
    pos = bot.risk.positions
    if pos:
        lines.append("\n📌 <b>보유 포지션</b>")
        for p in pos:
            entry = p.get("entry", 0)
            cur   = p.get("current_price", entry)
            pnl   = (cur / entry - 1) * 100 if entry else 0
            icon  = "🟢" if pnl > 0 else "🔴"
            lines.append(f"  {icon} {_display_symbol(p['ticker'])} {p['qty']}주 | {cur:,}원 | {pnl:+.2f}%")
    else:
        lines.append("\n📌 보유 포지션: 없음")

    # 설정
    lines.append(f"\n⚙️ 공통 최대주문: {int(bot.risk.max_order_krw):,}원  수수료: {int(bot.risk.total_fee):,}원")

    return "\n".join(lines)


def _fmt_price_for_market(value: float, market: str) -> str:
    if market == "US":
        return f"${float(value):.4f}"
    return f"{int(round(float(value))):,}원"


def _display_symbol(ticker: str, market: str = "", name: str = "") -> str:
    raw_ticker = str(ticker or "").strip().upper()
    inferred_market = market or infer_ticker_market(raw_ticker, unknown="KR")
    return _display_ticker(raw_ticker, inferred_market, name or "")


def _status_positions(bot) -> list[str]:
    lines = []
    for p in bot.risk.positions:
        market = resolve_position_market(p, unknown="KR")
        ticker_disp = _display_symbol(p.get("ticker", "-"), market, p.get("name", "") or "")
        entry = float(p.get("display_avg_price", p.get("avg_price", p.get("entry", 0))) or 0)
        current = float(p.get("display_current_price", p.get("current_price", entry)) or 0)
        pnl = (current / entry - 1) * 100 if entry > 0 and current > 0 else 0.0
        icon = "🟢" if pnl > 0 else "🔴" if pnl < 0 else "⚪"
        claude_state = "점검 전"
        adv = p.get("hold_advice") or {}
        if adv:
            action = str(adv.get("action", "") or "")
            claude_state = _ko_action(action) if action else "점검 완료"
        elif p.get("pending_next_open_sell"):
            claude_state = "다음 세션 청산 예정"
        lines.append(
            f"{icon} {ticker_disp} {int(p.get('qty', 0) or 0)}주"
            f" | 매수가 {_fmt_price_for_market(entry, market)}"
            f" | 현재가 {_fmt_price_for_market(current, market)}"
            f" | {pnl:+.2f}%"
            f" | Claude {claude_state}"
        )
    return lines


def _market_from_args(args: list[str], bot, default: str = "") -> str:
    for arg in args or []:
        upper = str(arg or "").strip().upper()
        if upper in ("KR", "US"):
            return upper
    current = str(getattr(bot, "current_market", "") or "").strip().upper()
    if current in ("KR", "US"):
        return current
    default = str(default or "").strip().upper()
    return default if default in ("KR", "US") else "KR"


def _stop_cluster_reason_label(reason: str) -> str:
    return {
        "SAME_DAY_REENTRY_AFTER_STOP": "당일 손절 종목 재진입 차단",
        "STOP_CLUSTER_FIRST_STOP_COOLDOWN": "첫 손절 쿨다운",
        "STOP_CLUSTER_MARKET_BLOCK": "시장 신규매수 차단",
        "STOP_CLUSTER_DISASTER_BLOCK": "재난 차단",
    }.get(str(reason or ""), str(reason or "정상"))


def _stop_cluster_payload(bot, market: str) -> dict:
    market_key = "US" if str(market or "").upper() == "US" else "KR"
    fn = getattr(bot, "_stop_cluster_status_payload", None)
    if callable(fn):
        return dict(fn(market_key) or {})
    state_fn = getattr(bot, "_daily_stop_cluster_state", None)
    if callable(state_fn):
        state = dict(state_fn(market_key) or {})
        details = dict(state.get("details") or {})
        return {
            "allowed": bool(state.get("allowed", True)),
            "blocked": bool(state.get("blocked", False)),
            "reason": str(state.get("reason") or ""),
            "scope": str(state.get("scope") or ""),
            "daily_stop_count": int(details.get("daily_stop_count", 0) or 0),
            "hard_block_count": int(details.get("hard_block_count", 0) or 0),
            "disaster_block_count": int(details.get("disaster_block_count", 0) or 0),
            "first_stop_freeze_minutes": int(details.get("first_stop_freeze_minutes", 0) or 0),
            "minutes_since_last_stop": details.get("minutes_since_last_stop"),
            "last_stop_at": details.get("last_stop_at", ""),
            "stopped_tickers": list(details.get("stopped_tickers", []) or []),
        }
    return {"allowed": True, "blocked": False, "daily_stop_count": 0, "hard_block_count": 0}


def _format_stop_cluster_line(bot, market: str) -> str:
    market_key = "US" if str(market or "").upper() == "US" else "KR"
    sc = _stop_cluster_payload(bot, market_key)
    count = int(sc.get("daily_stop_count", 0) or 0)
    hard = int(sc.get("hard_block_count", 0) or 0)
    disaster = int(sc.get("disaster_block_count", 0) or 0)
    reason = str(sc.get("reason") or "")
    blocked = bool(sc.get("blocked", False))
    pending = isinstance(sc.get("pending_reset"), dict) and bool(sc.get("pending_reset"))
    if blocked:
        state = f"중단: {_stop_cluster_reason_label(reason)}"
    elif count > 0:
        state = "허용: 감액운용"
    else:
        state = "정상"
    label = f"{market_key} {count}/{hard or '-'}"
    if disaster:
        label += f" 재난 {disaster}"
    if pending:
        state += " · 해제요청 대기"
    return f"{label} | {state}"


def _cmd_stop_cluster(bot, args=None) -> str:
    requested = [str(a).strip().upper() for a in (args or []) if str(a).strip().upper() in ("KR", "US")]
    markets = requested or ["KR", "US"]
    lines = ["<b>손실클러스터 상태</b>"]
    for market in markets:
        sc = _stop_cluster_payload(bot, market)
        lines.append(_format_stop_cluster_line(bot, market))
        last_stop = str(sc.get("last_stop_at") or "")
        minutes = sc.get("minutes_since_last_stop")
        stopped = list(sc.get("stopped_tickers") or [])
        freeze = int(sc.get("first_stop_freeze_minutes", 0) or 0)
        if last_stop:
            elapsed = f" · {minutes}분 전" if minutes is not None else ""
            lines.append(f"  마지막 손절: {last_stop[-14:]}{elapsed}")
        if freeze:
            lines.append(f"  첫 손절 쿨다운: {freeze}분")
        if stopped:
            lines.append(f"  당일 재진입 차단: {', '.join(stopped[:12])}")
        last_reset = sc.get("last_operator_reset") or {}
        if isinstance(last_reset, dict) and last_reset.get("at"):
            lines.append(
                f"  최근 수동해제: {str(last_reset.get('at'))[-14:]} "
                f"이전 count {int(last_reset.get('count_before', 0) or 0)}"
            )
    lines.append("")
    lines.append("해제: /stop_cluster_reset KR 또는 /stop_cluster_reset US")
    lines.append("해제해도 당일 손절 종목 재진입 차단은 유지됩니다.")
    return "\n".join(lines)


def _cmd_stop_cluster_reset(bot, args=None) -> str:
    market = _market_from_args(args or [], bot)
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    try:
        refresh = getattr(bot, "_refresh_claude_control", None)
        if callable(refresh):
            refresh()
        if not isinstance(getattr(bot, "claude_control", None), dict):
            bot.claude_control = {}
        bot.claude_control["pending_stop_cluster_reset"] = {
            "market": market,
            "requested_at": now_iso,
            "source": "telegram",
            "reason": "telegram_stop_cluster_reset",
            "keep_stopped_tickers": True,
        }
        bot.claude_control["updated_at"] = now_iso
        bot.claude_control["updated_by"] = "telegram"
        save = getattr(bot, "_save_claude_control", None)
        if callable(save):
            save()
        consume = getattr(bot, "_consume_pending_stop_cluster_reset", None)
        if callable(consume):
            consume(market)
        else:
            daily = getattr(bot, "_daily_sl_count", None)
            last = getattr(bot, "_daily_sl_last_at", None)
            if isinstance(daily, dict):
                daily[market] = 0
            if isinstance(last, dict):
                last[market] = None
    except Exception as exc:
        return f"손실클러스터 해제 실패: {exc}"
    return "손실클러스터 시장 카운터 해제 완료\n" + _cmd_stop_cluster(bot, [market])


def _cmd_status(bot) -> str:
    now = datetime.now(KST).strftime("%H:%M")
    total_equity = float(bot._kis_total_equity_krw())
    cash = float(bot.risk.cash)
    stock_value = max(total_equity - cash, 0.0)
    mode = "-"
    market = bot.current_market or (bot.today_judgment.get("market") if bot.today_judgment else "KR")
    if bot.today_judgment:
        mode = bot.today_judgment.get("consensus", {}).get("mode", "-")
    pnl_krw = int(getattr(bot.risk, "daily_pnl", 0) or 0)
    base_equity = max(float(getattr(bot.risk, "session_start_equity", 0) or 0), 1.0)
    pnl_pct = pnl_krw / base_equity * 100.0
    session_label = "진행중" if bot.session_active else "대기"
    pos_lines = _status_positions(bot)
    stop_cluster_line = _format_stop_cluster_line(bot, market)
    body = "\n".join(pos_lines) if pos_lines else "보유 포지션 없음"
    return (
        f"📊 <b>[현재 상태 {now}]</b>\n"
        f"시장: <b>{market}</b> | 세션: {session_label}\n"
        f"모드: <b>{_ko_mode(mode)}</b>\n"
        f"손실클러스터: {stop_cluster_line}\n"
        f"오늘 손익: {pnl_pct:+.2f}%  {pnl_krw:+,}원\n"
        f"현금: {cash:,.0f}원\n"
        f"주식평가: {stock_value:,.0f}원\n"
        f"총자산: {total_equity:,.0f}원\n"
        f"공통 주문한도: {int(bot.risk.max_order_krw):,}원 | 누적 수수료: {int(bot.risk.total_fee):,}원\n\n"
        f"보유 포지션\n{body}"
    )


def _cmd_credit(bot_dummy=None) -> str:
    try:
        from credit_tracker import summary as credit_summary
        cr = credit_summary()
        td = cr["today"]
        tot = cr["total"]
        budget = cr.get("budget", {}) or {}
        remain = []
        if budget.get("daily_remaining_usd") is not None:
            remain.append(f"일간예산 잔여 ${float(budget['daily_remaining_usd']):.3f}")
        if budget.get("monthly_remaining_usd") is not None:
            remain.append(f"월간예산 잔여 ${float(budget['monthly_remaining_usd']):.3f}")
        remain_line = f"\n{' | '.join(remain)}" if remain else ""
        return (
            f"🧾 <b>AI 크레딧 사용량</b>\n"
            f"────────\n"
            f"오늘: ${td['cost_usd']:.4f}  (₩{td['cost_krw']:,})\n"
            f"  입력 {td['input']:,}tok  출력 {td['output']:,}tok  {td['calls']}회\n"
            f"누적: ${tot['cost_usd']:.4f}  (₩{tot['cost_krw']:,})"
            f"{remain_line}\n"
            f"※ 실제 Claude 계정 잔액이 아니라 사용량/예산 기준입니다."
        )
    except Exception as e:
        return f"❌ 크레딧 조회 오류: {e}"


def _cmd_pnl(bot) -> str:
    now       = datetime.now(KST).strftime("%H:%M")
    equity    = bot.risk.equity()
    start_eq  = bot.risk.session_start_equity
    daily_pnl = bot.risk.daily_pnl
    pnl_pct   = daily_pnl / max(start_eq, 1) * 100
    cash      = bot.risk.cash
    total_fee = int(getattr(bot.risk, "total_fee", 0))

    # 실현손익 = 순손익 + 수수료 (역산)
    gross_pnl = daily_pnl + total_fee

    icon = "🟢" if daily_pnl > 0 else "🔴" if daily_pnl < 0 else "⚪"
    trades      = bot.risk.trade_log
    sell_trades = [t for t in trades if t.get("side") == "sell"]
    wins  = sum(1 for t in sell_trades if t.get("pnl", 0) > 0)
    total = len(sell_trades)
    wr    = f"{wins}/{total}승" if total else "거래 없음"

    lines = [
        f"💰 <b>[손익 상세 {now}]</b>",
        f"━━━━━━━━━━━━━━━━",
        f"{icon} 오늘 순손익: {pnl_pct:+.2f}%  {daily_pnl:+,.0f}원",
        f"  · 실현손익(수수료 전): {gross_pnl:+,.0f}원",
        f"  · 수수료(누적): -{total_fee:,.0f}원",
        f"📊 청산: {wr}  |  공통 최대주문: {int(bot.risk.max_order_krw):,}원",
        f"💵 현금: {cash:,.0f}원  |  평가액: {equity:,.0f}원",
    ]

    # ── 오늘 청산 내역 (수수료 분리 표시) ────────────────────────────────────
    if sell_trades:
        lines.append("\n<b>📋 오늘 청산 내역</b>")
        for t in sell_trades:
            pnl    = t.get("pnl", 0)
            pct    = t.get("pnl_pct", 0.0)
            reason = _ko_reason(t.get("reason", "-"))
            ticker = t.get("ticker", "-")
            qty    = t.get("qty", 0)
            price  = t.get("price", 0)
            ic     = "🟢" if pnl > 0 else "🔴"
            lines.append(
                f"  {ic} {ticker}  {qty}주 @{price:,}원\n"
                f"     순손익: {pnl:+,.0f}원 ({pct:+.2f}%)  [{reason}]"
            )
    else:
        lines.append("\n📋 오늘 청산 없음")

    # ── 분석가 성과 ───────────────────────────────────────────────────────────
    lines.append("\n<b>🧠 분석가 성과</b>")
    try:
        from claude_memory import brain as BrainDB
        market = bot.today_judgment.get("market", "KR") if bot.today_judgment else "KR"
        brain  = BrainDB.load()
        perf   = brain["markets"][market]["analyst_performance"]

        trend_icon = {"improving": "개선↑", "declining": "악화↓", "stable": "유지→"}
        for atype, icon_a in [("bull", "🟢"), ("bear", "🔴"), ("neutral", "⚪")]:
            p  = perf[atype]
            r7 = p.get("recent_7d", {}).get("rate", p["rate"]) * 100
            ti = trend_icon.get(p.get("trend", "stable"), "→")
            lines.append(
                f"  {icon_a} {_ko_analyst(atype)} "
                f"누적 {p['rate']*100:.1f}% ({p['total']}일)  "
                f"최근7일 {r7:.1f}% {ti}"
            )

        # hold_advisor 성과
        hp = brain.get("hold_advisor_performance")
        if hp and hp.get("total", 0) > 0:
            hold_n   = hp["hold_count"]
            hold_ok  = hp["hold_success"]
            hold_pct = hold_ok / hold_n * 100 if hold_n else 0
            extra    = hp.get("hold_avg_extra_pnl", 0.0)
            # 샘플 수 부족 경고 (30건 미만은 통계 신뢰도 낮음)
            sample_warn = " ⚠소표본" if hold_n < 30 else ""
            lines.append(
                f"\n  📈 목표가 도달 후 분석가 합의 (총 {hp['total']}건)\n"
                f"     보유 유지 {hold_n}건 성공 {hold_ok}건 ({hold_pct:.0f}%){sample_warn}"
                + (f"  평균 추가수익 {extra:+.2f}%" if hold_n > 0 else "")
            )
    except Exception as e:
        lines.append(f"  (분석가 데이터 없음: {e})")

    return "\n".join(lines)


def _cmd_positions(bot) -> str:
    broker_msg = _cmd_positions_from_broker_truth(bot)
    if broker_msg:
        return broker_msg
    pos = bot.risk.positions
    if not pos:
        return "📭 보유 포지션이 없습니다."

    usd_krw = float(getattr(bot, "usd_krw_rate", 0) or 0)
    lines = ["📦 <b>보유 포지션</b>", "━━━━━━━━"]

    for p in pos:
        market = resolve_position_market(p, unknown="KR")
        is_us = market == "US"
        ticker_disp = _display_symbol(p.get("ticker", "-"), market, p.get("name", "") or "")
        entry = float(p.get("display_avg_price", p.get("entry", 0)) or 0)
        cur = float(p.get("display_current_price", p.get("current_price", entry)) or 0)
        qty = int(p.get("qty", 0) or 0)
        pnl = (cur / entry - 1) * 100 if entry else 0.0
        pnl_icon = "🟢" if pnl > 0 else ("🔴" if pnl < 0 else "⚪")

        def px(v: float) -> str:
            if is_us:
                krw = f" (약 {int(round(v * usd_krw)):,}원)" if usd_krw > 0 else ""
                return f"${v:.2f}{krw}"
            return f"{v:,.0f}원"

        gross_pnl = (cur - entry) * qty
        fee_buy = entry * qty * 0.00015
        fee_sell = cur * qty * (0.00015 if is_us else 0.00195)
        net_pnl = gross_pnl - fee_buy - fee_sell
        if is_us:
            pnl_str = f"{net_pnl:+.2f}달러" + (f" · {int(round(net_pnl * usd_krw)):+,}원" if usd_krw > 0 else "")
        else:
            pnl_str = f"{int(round(net_pnl)):+,}원"

        is_trailing = bool(p.get("trailing", False))
        trail_sl = float(p.get("trail_sl", 0) or 0)
        sl = float(p.get("sl", 0) or 0)
        tp = float(p.get("tp", 0) or 0)
        tp_price = float(p.get("tp_price", 0) or 0)
        held = int(p.get("held_days", 0) or 0)
        max_hold = int(p.get("max_hold", 0) or 0)

        if is_trailing and trail_sl > 0:
            parts = []
            if tp > 0:
                parts.append(f"최초 목표 {px(tp)}")
            if tp_price > 0:
                parts.append(f"목표가 달성가 {px(tp_price)}")
            dist_pct = ((trail_sl / cur - 1) * 100) if cur > 0 else 0.0
            parts.append(f"현재 스탑 {px(trail_sl)} 이하 시 자동 매도 ({dist_pct:+.1f}%)")
            parts.append("상방 목표 고정 없음")
            exit_line = "  📉 " + " · ".join(parts)
        else:
            parts = []
            if sl > 0:
                parts.append(f"손절 {px(sl)}")
            if tp > 0:
                parts.append(f"목표 {px(tp)}")
            exit_line = f"  🎯 {' · '.join(parts)}" if parts else ""

        hold_line = ""
        if max_hold > 0:
            remain = max_hold - held
            hold_line = f"  📅 {held}일 보유 중 (최대 {max_hold}일 · {remain}일 남음)" if remain >= 0 else f"  📅 {held}일 보유 중 (최대 {max_hold}일 초과)"

        claude_line = ""
        adv = p.get("hold_advice")
        if adv:
            action = adv.get("action", "")
            action_ko = _ko_action(action) if action else "점검 완료"
            votes = adv.get("votes", {}) or {}
            reason = ""
            for v in votes.values():
                if v.get("action") == action and v.get("reason"):
                    reason = str(v.get("reason") or "")
                    break
            claude_line = f"  🤖 Claude: <b>{action_ko}</b>"
            if reason:
                claude_line += f"\n     → {reason[:120]}"
        elif p.get("pending_next_open_sell"):
            claude_line = "  🤖 Claude: <b>다음 세션 청산 예정</b>"
            pending_reason = str(p.get("pending_next_open_reason", "") or "").strip()
            if pending_reason:
                claude_line += f"\n     → {pending_reason[:120]}"
        else:
            claude_line = "  🤖 Claude: <b>아직 재판단 없음</b>"

        strat = p.get("strategy", "")
        if strat in ("broker_balance", "broker_sync", ""):
            strat = ""
        else:
            strat = _ko_strategy(strat)
        sub = " · ".join(filter(None, [strat, f"{qty}주", f"{held}일째" if held else ""]))

        block = [f"{pnl_icon} <b>{ticker_disp}</b>  {pnl:+.2f}%  <b>{pnl_str}</b>"]
        if sub:
            block.append(f"  {sub}")
        block.append(f"  매수가 {px(entry)} → 현재가 {px(cur)}")
        if exit_line:
            block.append(exit_line)
        if hold_line:
            block.append(hold_line)
        block.append(claude_line)
        lines.append("\n".join(block))

    return "\n\n".join(lines)


def _cmd_positions_from_broker_truth(bot) -> str:
    try:
        from interface.v2_ops_summary import build_v2_ops_summary

        summary = build_v2_ops_summary(bot=bot, runtime_mode=str(getattr(bot, "_mode", "live") or "live"))
    except Exception:
        return ""
    broker_truth = summary.get("broker_truth") or {}
    markets = broker_truth.get("markets") if isinstance(broker_truth.get("markets"), dict) else {}
    has_snapshot = any(
        isinstance(markets.get(market), dict)
        and not bool((markets.get(market) or {}).get("missing", True))
        and bool((markets.get(market) or {}).get("last_success_at"))
        for market in ("KR", "US")
    )
    if not has_snapshot:
        return ""
    covered_markets = {
        market for market in ("KR", "US")
        if isinstance(markets.get(market), dict)
        and not bool((markets.get(market) or {}).get("missing", True))
        and bool((markets.get(market) or {}).get("last_success_at"))
        and not bool((markets.get(market) or {}).get("stale"))
    }
    positions = [
        pos for pos in list(summary.get("positions") or [])
        if isinstance(pos, dict) and str(pos.get("market", "") or "KR").upper() in covered_markets
    ]
    seen = {
        (
            str(pos.get("market", "") or "KR").upper(),
            str(pos.get("ticker", "") or "").upper()
            if str(pos.get("market", "") or "KR").upper() == "US"
            else str(pos.get("ticker", "") or ""),
        )
        for pos in positions
        if isinstance(pos, dict)
    }
    fallback_markets = {market for market in ("KR", "US") if market not in covered_markets}
    local_positions = list(getattr(getattr(bot, "risk", None), "positions", []) or [])
    for local in local_positions:
        if not isinstance(local, dict):
            continue
        local_market = str(local.get("market", "") or "").upper()
        if not local_market:
            local_market = resolve_position_market(local, unknown="KR")
        if local_market not in fallback_markets:
            continue
        ticker = str(local.get("ticker", "") or "")
        key = (local_market, ticker.upper() if local_market == "US" else ticker)
        if key in seen:
            continue
        entry = float(local.get("display_avg_price", local.get("avg_price", local.get("entry", 0))) or 0)
        cur = float(local.get("display_current_price", local.get("current_price", entry)) or entry)
        pnl_pct = (cur / entry - 1) * 100 if entry > 0 and cur > 0 else 0.0
        path_label = str(local.get("buy_path_label", "") or "")
        if not path_label:
            path_label = "Path B" if (local.get("pathb_path_run_id") or local.get("path_type") == "claude_price") else "local"
        positions.append(
            {
                "market": local_market,
                "ticker": ticker,
                "name": str(local.get("name", "") or ""),
                "qty": int(local.get("qty", 0) or 0),
                "entry": entry,
                "current_price": cur,
                "pnl_pct": pnl_pct,
                "buy_path_label": path_label,
                "source": "local_fallback",
            }
        )
        seen.add(key)
    stale_markets = [
        market for market in ("KR", "US")
        if isinstance(markets.get(market), dict)
        and bool((markets.get(market) or {}).get("stale"))
        and bool((markets.get(market) or {}).get("last_success_at"))
    ]
    lines = ["<b>보유 포지션</b>", "기준: 계좌 조회 스냅샷"]
    if stale_markets:
        lines.append("주의: 오래된 계좌 조회 - " + ", ".join(stale_markets))
    local_fallback_markets = sorted({
        str(pos.get("market", "") or "KR").upper()
        for pos in positions
        if str(pos.get("source", "") or "") == "local_fallback"
    })
    if local_fallback_markets:
        lines.append("로컬 보완 기준: " + ", ".join(local_fallback_markets))
        lines.append("Local fallback: " + ", ".join(local_fallback_markets))
    if not positions:
        return "\n".join(lines + ["계좌 기준 보유 포지션 없음"])
    for pos in positions:
        market = str(pos.get("market", "") or "KR").upper()
        ticker_disp = _display_symbol(pos.get("ticker", "-"), market, pos.get("name", "") or "")
        entry = float(pos.get("entry", 0) or 0)
        cur = float(pos.get("current_price", entry) or entry)
        qty = int(pos.get("qty", 0) or 0)
        pnl_pct = float(pos.get("pnl_pct", 0) or ((cur / entry - 1) * 100 if entry > 0 and cur > 0 else 0.0))
        path_label = str(pos.get("buy_path_label", "") or "")
        source = str(pos.get("source", "") or "")
        source_label = _ko_source(source)
        if source and source not in source_label:
            source_label = f"{source_label} ({source})"
        lines.append(
            f"{ticker_disp} | {qty}주 | {pnl_pct:+.2f}% | "
            f"{_fmt_price_for_market(entry, market)} → {_fmt_price_for_market(cur, market)} | "
            f"{_ko_path(path_label)} | {source_label}"
        )
    return "\n".join(lines)


def _cmd_mode(bot) -> str:
    j = bot.today_judgment
    if not j:
        return "⚪ 오늘 판단 없음 (세션 미시작)"
    consensus = j.get("consensus", {})
    mode  = consensus.get("mode", "-")
    size  = consensus.get("size", "-")
    score = consensus.get("weighted_score")
    score_txt = f"  점수: {score:+.3f}" if score is not None else ""
    return (
        f"⚖️ <b>현재 합의 모드</b>\n"
        f"모드: <b>{_ko_mode(mode)}</b>  포지션 {size}%{score_txt}"
    )


def _cmd_brain(bot) -> str:
    try:
        from claude_memory import brain as BrainDB
        market = bot.today_judgment.get("market", "KR") if bot.today_judgment else "KR"
        summary = BrainDB.generate_prompt_summary(market)
        return f"🧠 <b>누적 학습 요약 [{market}]</b>\n{summary[:600]}"
    except Exception as e:
        return f"❌ 학습 요약 오류: {e}"


def _cmd_lessons(bot, args: str = "") -> str:
    """교훈 승인 컨베이어: /lessons 목록, /lessons ok <id>, /lessons no <id>."""
    try:
        import json as _json
        from runtime_paths import get_runtime_path
        from minority_report.lesson_approvals import approval_status, set_approval

        parts = list(args) if isinstance(args, (list, tuple)) else str(args or "").split()
        parts = [str(p) for p in parts]
        if len(parts) >= 2 and parts[0].lower() in {"ok", "no"}:
            lesson_id = parts[1].strip()
            status = "approved" if parts[0] == "ok" else "rejected"
            if set_approval(lesson_id, status, by="telegram"):
                emoji = "✅ 승인" if status == "approved" else "🚫 기각"
                return f"{emoji}: <code>{lesson_id}</code>\n승인된 교훈은 다음 판단부터 프롬프트에 주입됩니다."
            return f"❌ 처리 실패: {lesson_id}"

        path = get_runtime_path("state", "lesson_candidates.json")
        if not path.exists():
            return "교훈 후보 파일 없음"
        data = _json.loads(path.read_text(encoding="utf-8-sig"))
        lines = ["📚 <b>교훈 승인 대기열</b>"]
        pending = 0
        for mk, items in (data.get("markets") or {}).items():
            for it in items or []:
                lid = str(it.get("id") or "")
                if not lid:
                    continue
                status = approval_status(lid)
                if status == "rejected":
                    continue
                mark = "✅" if status == "approved" else "⏳"
                if status != "approved":
                    pending += 1
                lines.append(
                    f"{mark} [{mk}/{it.get('severity','?')}] <code>{lid}</code>\n"
                    f"   {str(it.get('summary') or '')[:80]}"
                )
        lines.append(f"\n대기 {pending}건 | 승인: <code>/lessons ok [id]</code> · 기각: <code>/lessons no [id]</code>")
        return "\n".join(lines[:40])
    except Exception as e:
        return f"❌ lessons 오류: {e}"


def _legacy_cmd_credit_runtime() -> str:
    try:
        from credit_tracker import summary as credit_summary
        cr  = credit_summary()
        td  = cr["today"]
        tot = cr["total"]
        return (
            f"🤖 <b>AI 크레딧 사용량</b>\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"오늘: ${td['cost_usd']:.4f}  (≈{td['cost_krw']:,}원)\n"
            f"  입력 {td['input']:,}tok  출력 {td['output']:,}tok  {td['calls']}회\n"
            f"누적: ${tot['cost_usd']:.4f}  (≈{tot['cost_krw']:,}원)"
        )
    except Exception as e:
        return f"❌ 크레딧 조회 오류: {e}"


def _cmd_judge(bot) -> str:
    j = bot.today_judgment
    if not j or not j.get("judgments"):
        return "⚪ 오늘 판단 없음 (세션 미시작)"
    judgments = j["judgments"]
    consensus = j.get("consensus", {})
    bull = judgments.get("bull", {}); bear = judgments.get("bear", {}); neut = judgments.get("neutral", {})
    mode = consensus.get("mode", "-")
    return (
        f"🧠 <b>오늘 아침 판단</b>\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"⚖️ 합의: <b>{_ko_mode(mode)}</b>  {consensus.get('size','-')}%\n\n"
        f"🟢 상승 분석가 ({int(bull.get('confidence',0)*100)}%)\n"
        f"  {bull.get('key_reason','')}\n\n"
        f"🔴 하락 분석가 ({int(bear.get('confidence',0)*100)}%)\n"
        f"  {bear.get('key_reason','')}\n\n"
        f"⚪ 중립 분석가 ({int(neut.get('confidence',0)*100)}%)\n"
        f"  {neut.get('key_reason','')}"
    )


def _cmd_reinvoke(bot, market_arg=None) -> str:
    if hasattr(bot, "is_claude_reinvoke_enabled") and not bot.is_claude_reinvoke_enabled():
        return "Claude 재판단 기능이 현재 꺼진 상태입니다."
    if not bot.session_active:
        return "❌ 세션이 활성화되어 있지 않습니다."
    try:
        market, error = _resolve_command_market(bot, market_arg)
    except ValueError:
        return "명령 시장 인자가 잘못되었습니다. 사용법: /claude KR 또는 /claude US"
    if error:
        return error
    ready, ready_error = _command_judgment_ready(bot, market, require_digest=True)
    if not ready:
        return ready_error
    _send(f"⏳ {market} Claude 재판단 시작... (1~2분 소요)")
    try:
        bot._reinvoke_analysts(market, "수동 명령: /claude")
        return f"✅ {market} Claude 재판단 완료. 텔레그램 알림을 확인하세요."
    except Exception as e:
        return f"❌ {market} Claude 재판단 실패: {e}"


def _cmd_rescreen(bot, market_arg=None) -> str:
    if not bot.session_active:
        return "세션이 비활성 상태입니다."
    try:
        market, error = _resolve_command_market(bot, market_arg)
    except ValueError:
        return "명령 시장 인자가 잘못되었습니다. 사용법: /rescreen KR 또는 /rescreen US"
    if error:
        return error
    ready, ready_error = _command_judgment_ready(bot, market, require_digest=False)
    if not ready:
        return ready_error
    if not market:
        return "시장 정보를 알 수 없습니다."
    _send(f"🔄 {market} 종목 재추천 요청... (10~30초 소요)")
    try:
        selected = bot.manual_rescreen(market)
        selected_disp = ", ".join(_display_symbol(t, market) for t in selected)
        return f"✅ <b>[{market} 종목 재추천 완료]</b>\n{selected_disp}"
    except Exception as e:
        return f"❌ 종목 재추천 실패: {e}"


def _cmd_close(bot, ticker: str) -> str:
    pos = next((p for p in bot.risk.positions if p["ticker"] == ticker), None)
    if not pos:
        return f"❌ {_display_symbol(ticker)} 포지션 없음"
    market = bot._ticker_market(ticker)
    ticker_disp = _display_symbol(ticker, market, pos.get("name", "") or "")
    try:
        from kis_api import place_order, get_price
        price_info = get_price(ticker, bot.token, market=market)
        raw_price = price_info.get("price", 0)
        close_price = bot._price_to_krw(raw_price, market)
        result = place_order(ticker, pos["qty"], raw_price, "sell", bot.token, market=market)
        if result.get("success"):
            ex = bot.risk.close_position(ticker, close_price, "manual_close")
            if not ex:
                return f"❌ 내부 포지션 정리 실패: {ticker_disp}"
            bot._save_positions()
            bot._write_live_status(market)
            bot._maybe_push_dashboard(force=True)
            pnl = ex["pnl"]
            icon = "🟢" if pnl > 0 else "🔴"
            return (
                f"{icon} <b>[수동 청산]</b> {ticker_disp}\n"
                f"  {pos['qty']}주 @{raw_price:,}{'원' if market == 'KR' else '$'}\n"
                f"  손익: {pnl:+,}원"
            )
        else:
            return f"❌ 청산 실패: {result.get('msg','')}"
    except Exception as e:
        return f"❌ 청산 오류: {e}"


def _cmd_setorder(bot, amount_str: str) -> str:
    try:
        amount = int(amount_str.replace(",", "").replace("원", ""))
        if amount < COMMON_ORDER_MIN_KRW:
            return f"❌ 최소 {COMMON_ORDER_MIN_KRW:,}원 이상이어야 합니다."
        if amount > COMMON_ORDER_MAX_KRW:
            return f"❌ 1회 최대주문은 {COMMON_ORDER_MAX_KRW:,}원을 초과할 수 없습니다."
        old = int(bot.risk.max_order_krw)
        runtime_mode = _bot_runtime_mode(bot)
        if runtime_mode == "paper":
            bot.risk.max_order_krw = float(amount)
            log.info(f"[commander] paper max_order_krw 변경: {old:,} → {amount:,}")
            return (
                f"✅ <b>paper 최대주문 금액 변경</b>\n"
                f"  {old:,}원 → <b>{amount:,}원</b>\n"
                f"  모의투자 변경은 현재 실행에만 적용하며 live 시작 설정에는 저장하지 않습니다."
            )
        if runtime_mode != "live":
            log.warning("[commander] MAX_ORDER_KRW update blocked: runtime mode unknown")
            return (
                f"❌ <b>공통 최대주문 금액 변경 실패</b>\n"
                f"  runtime mode를 확인할 수 없어 live 시작 설정을 변경하지 않았습니다."
            )
        try:
            _write_start_config_common_order_krw(amount)
        except StartConfigWriteError as exc:
            log.warning(f"[commander] MAX_ORDER_KRW start config update failed: {exc}")
            return (
                f"❌ <b>공통 최대주문 금액 변경 실패</b>\n"
                f"  다음 시작 설정 저장 실패: {exc}\n"
                f"  현재 주문한도는 변경하지 않았습니다."
            )
        bot.risk.max_order_krw = float(amount)
        log.info(f"[commander] max_order_krw 변경: {old:,} → {amount:,}")
        return (
            f"✅ <b>공통 최대주문 금액 변경</b>\n"
            f"  {old:,}원 → <b>{amount:,}원</b>\n"
            f"  다음 시작 공통설정도 함께 저장했습니다."
        )
    except ValueError:
        return "❌ 숫자를 입력하세요.\n예) /setorder 300000"


def _cmd_risk(bot) -> str:
    from risk_manager import HARD_RULES
    dl = HARD_RULES["max_daily_loss_pct"]
    sl = HARD_RULES["max_single_loss_pct"]
    tp = HARD_RULES["take_profit_pct"]
    daily_ret = bot.risk.daily_return() if hasattr(bot.risk, "daily_return") else 0.0
    return (
        f"⚙️ <b>리스크 파라미터</b>\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"  일일 손실 한도:  <b>{dl:.1f}%</b>  ← /setloss\n"
        f"  종목 손절 기준:  <b>{sl:.1f}%</b>  ← /setsl\n"
        f"  기본 목표가 기준: <b>{tp:.1f}%</b>  ← /settp\n"
        f"  공통 1회 최대주문: <b>{int(bot.risk.max_order_krw):,}원</b>  ← /setorder\n"
        f"━━━━━━━━━━━━━━━━\n"
        f"  오늘 수익률: <b>{daily_ret:+.2f}%</b>"
    )


def _cmd_setloss(bot, val: str) -> str:
    from risk_manager import HARD_RULES
    try:
        pct = float(val.replace("%", ""))
        if pct > 0:
            pct = -pct  # 양수로 입력해도 음수로 처리
        if pct < -30:
            return "❌ -30% 이하는 설정할 수 없습니다."
        old = HARD_RULES["max_daily_loss_pct"]
        HARD_RULES["max_daily_loss_pct"] = pct
        log.info(f"[commander] max_daily_loss_pct 변경: {old} → {pct}")
        return (
            f"✅ <b>일일 손실 한도 변경</b>\n"
            f"  {old:.1f}% → <b>{pct:.1f}%</b>\n"
            f"  (재시작 시 .env 값으로 복원)"
        )
    except ValueError:
        return "❌ 숫자를 입력하세요. 예) /setloss -5.0"


def _cmd_setsl(bot, val: str) -> str:
    from risk_manager import HARD_RULES
    try:
        pct = float(val.replace("%", ""))
        if pct > 0:
            pct = -pct
        if pct < -20:
            return "❌ -20% 이하는 설정할 수 없습니다."
        old = HARD_RULES["max_single_loss_pct"]
        HARD_RULES["max_single_loss_pct"] = pct
        log.info(f"[commander] max_single_loss_pct 변경: {old} → {pct}")
        return (
            f"✅ <b>종목 손절 기준 변경</b>\n"
            f"  {old:.1f}% → <b>{pct:.1f}%</b>\n"
            f"  (재시작 시 .env 값으로 복원)"
        )
    except ValueError:
        return "❌ 숫자를 입력하세요. 예) /setsl -3.0"


def _cmd_settp(bot, val: str) -> str:
    from risk_manager import HARD_RULES
    try:
        pct = float(val.replace("%", ""))
        if pct <= 0:
            return "❌ 양수 값을 입력하세요. 예) /settp 6.0"
        if pct > 50:
            return "❌ 50% 이하로 입력하세요."
        old = HARD_RULES["take_profit_pct"]
        HARD_RULES["take_profit_pct"] = pct
        log.info(f"[commander] take_profit_pct 변경: {old} → {pct}")
        return (
            f"✅ <b>기본 목표가 기준 변경</b>\n"
            f"  {old:.1f}% → <b>{pct:.1f}%</b>\n"
            f"  (재시작 시 .env 값으로 복원)"
        )
    except ValueError:
        return "❌ 숫자를 입력하세요. 예) /settp 6.0"


def _cmd_trail(bot, val: str) -> str:
    v = val.strip().lower()
    if v in ("on", "1", "true"):
        bot.enable_trailing_stop = True
        return "✅ 트레일링 스탑 <b>켜짐</b>"
    elif v in ("off", "0", "false"):
        bot.enable_trailing_stop = False
        return "⏹ 트레일링 스탑 <b>꺼짐</b> (목표가 도달 시 즉시 청산)"
    return "❌ on 또는 off 를 입력하세요."


def _cmd_trail_pct(bot, val: str) -> str:
    try:
        pct = float(val.replace("%", ""))
        if not 1 <= pct <= 10:
            return "❌ 1%~10% 범위로 입력하세요."
        bot.trailing_stop_pct = pct / 100
        return f"✅ 트레일링 폭 → <b>{pct:.1f}%</b>"
    except ValueError:
        return "❌ 숫자를 입력하세요. 예) /trail_pct 3"


def _cmd_trail_analyst(bot, val: str) -> str:
    v = val.strip().lower()
    if v in ("on", "1", "true"):
        bot.enable_trailing_analyst = True
        return "✅ 분석가 합의 <b>켜짐</b> (목표가 도달 시 3명 판단)"
    elif v in ("off", "0", "false"):
        bot.enable_trailing_analyst = False
        return "⏹ 분석가 합의 <b>꺼짐</b> (트레일링 즉시 활성화)"
    return "❌ on 또는 off 를 입력하세요."


def _cmd_entry_status(bot) -> str:
    enabled = getattr(bot, "entry_priority_cutoff_enabled", False)
    cutoff  = getattr(bot, "entry_priority_cutoff", 0.20)
    st = "켜짐" if enabled else "꺼짐"
    return (
        f"📊 <b>진입 우선순위</b>\n"
        f"  신호 정렬: 항상 활성 (점수 높은 순)\n"
        f"  임계값 필터: <b>{st}</b>  기준값: {cutoff:.2f}\n"
        f"변경: /entry on|off | /entry cutoff 0.3"
    )


def _cmd_entry_toggle(bot, val: str) -> str:
    bot.entry_priority_cutoff_enabled = (val == "on")
    st = "켜짐" if bot.entry_priority_cutoff_enabled else "꺼짐"
    cutoff = getattr(bot, "entry_priority_cutoff", 0.20)
    return f"✅ 진입 우선순위 임계값 필터: <b>{st}</b>  기준값: {cutoff:.2f}"


def _cmd_entry_cutoff(bot, val: str) -> str:
    try:
        v = float(val)
        if not 0.0 <= v <= 2.0:
            return "❌ 임계값은 0~2 사이로 입력하세요."
        bot.entry_priority_cutoff = v
        st = "켜짐" if getattr(bot, "entry_priority_cutoff_enabled", False) else "꺼짐"
        return f"✅ 임계값 → <b>{v:.2f}</b>  (필터 {st})"
    except ValueError:
        return "❌ 숫자를 입력하세요. 예) /entry cutoff 0.3"


def _cmd_trades(bot, args: list) -> str:
    """
    전체 매매 내역 날짜 순 나열.
    args: [] → 기본 20건
          ['30'] → 30건
          ['005930'] → 종목 필터
    """
    limit  = 20
    ticker_filter = None

    for arg in args:
        arg_clean = arg.replace(",", "").upper()
        # 건수 판단: 순수 숫자이고 3자리 이하(1~999) → 건수
        # 4자리 이상 숫자는 KR 종목코드로 처리 (예: 005930, 000660)
        if arg_clean.isdigit() and 1 <= int(arg_clean) <= 999:
            limit = int(arg_clean)
        else:
            ticker_filter = arg_clean

    all_trades = list(getattr(bot.risk, "all_trade_log", []))
    if not all_trades:
        return "📒 매매 내역 없음"

    # 종목 필터
    if ticker_filter:
        all_trades = [t for t in all_trades if t.get("ticker", "").upper() == ticker_filter]
        if not all_trades:
            return f"📒 {_display_symbol(ticker_filter)} 매매 내역 없음"

    # 최근 limit건 (뒤에서 자름)
    all_trades = all_trades[-limit:]

    # 날짜별 그룹화
    from collections import defaultdict
    grouped = defaultdict(list)
    for t in all_trades:
        day = t.get("date", "날짜미상")
        grouped[day].append(t)

    title = f"📒 <b>매매 내역</b>"
    if ticker_filter:
        title += f" [{_display_symbol(ticker_filter)}]"
    title += f" (최근 {len(all_trades)}건)"

    lines = [title, "━━━━━━━━━━━━━━━━"]

    for day in sorted(grouped.keys(), reverse=True):  # 최신 날짜 먼저
        lines.append(f"\n<b>{day}</b>")
        for t in grouped[day]:
            side   = t.get("side", "-")
            ticker = t.get("ticker", "-")
            mkt    = resolve_position_market(t, unknown="KR")
            ticker_disp = _display_symbol(ticker, mkt, t.get("name", "") or "")
            qty    = t.get("qty", 0)
            price  = t.get("price", 0)
            strat  = _ko_strategy(t.get("strategy", "-"))

            if side == "buy":
                fee_r = 0.00015
                krw_price = price if mkt == "KR" else price * getattr(bot, "usd_krw_rate", 1350)
                fee_est = int(krw_price * qty * fee_r)
                unit = "원" if mkt == "KR" else "$"
                lines.append(
                    f"  🟢 매수  {ticker_disp}  {qty}주 @{price:,}{unit}"
                    f"  수수료≈{fee_est:,}원  [{strat}]"
                )
            else:
                pnl    = t.get("pnl", 0)
                pct    = t.get("pnl_pct", 0.0)
                reason = _ko_reason(t.get("reason", "-"))
                unit   = "원" if mkt == "KR" else "$"
                ic     = "🟢" if pnl > 0 else "🔴"
                lines.append(
                    f"  {ic} 매도  {ticker_disp}  {qty}주 @{price:,}{unit}"
                    f"  순손익 {pnl:+,.0f}원 ({pct:+.2f}%)  [{reason}]"
                )

    if len(getattr(bot.risk, "all_trade_log", [])) > limit:
        total_cnt = len(getattr(bot.risk, "all_trade_log", []))
        lines.append(f"\n📌 전체 {total_cnt}건 중 최근 {limit}건 표시")
        lines.append(f"   더 보기: /trades {limit + 20}")

    return "\n".join(lines)


def _cmd_closeall(bot) -> str:
    pos_list = list(bot.risk.positions)
    if not pos_list:
        return "📌 보유 포지션 없음"
    _send(f"⚠️ 전체 청산 시작: {len(pos_list)}개 포지션")
    results = []
    for pos in pos_list:
        r = _cmd_close(bot, pos["ticker"])
        results.append(r)
    return "\n\n".join(results) + f"\n\n✅ 전체 청산 완료 ({len(pos_list)}건)"


# ── 폴링 루프 ─────────────────────────────────────────────────────────────────

class TelegramCommander:
    def __init__(self):
        self._bot   = None
        self._offset = 0
        self._thread = None
        self._running = False

    def start(self, bot):
        """백그라운드 스레드로 폴링 시작"""
        self._bot = bot
        self._running = True
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="tg-commander")
        self._thread.start()
        log.info("[TelegramCommander] 명령어 수신 시작")

    def stop(self):
        self._running = False

    # 12-04 실측: api.telegram.org ConnectTimeout이 하루 6회 WARNING — 다음 폴링에서 바로 회복되는 일시 장애.
    # 연속 실패 POLL_WARN_AFTER회부터만 WARNING(이후 10회마다), 그 전은 INFO. 대기는 5→10→…→60초 지수 증가, 성공 시 초기화.
    POLL_WARN_AFTER = 3

    @staticmethod
    def _poll_fail_level(consecutive: int, warn_after: int = 3) -> str:
        if consecutive < warn_after:
            return "info"
        return "warning" if (consecutive - warn_after) % 10 == 0 else "info"

    def _poll_loop(self):
        fails = 0
        while self._running:
            try:
                updates = self._get_updates()
                if fails >= self.POLL_WARN_AFTER:
                    log.info(f"[commander] 폴링 복구(연속 실패 {fails}회 뒤)")
                fails = 0
                for upd in updates:
                    self._offset = upd["update_id"] + 1
                    callback = upd.get("callback_query")
                    if callback:
                        self._handle_callback_query(callback)
                        continue
                    msg = upd.get("message") or upd.get("edited_message")
                    if not msg:
                        continue
                    # 인증된 채팅방만 처리
                    if str(msg.get("chat", {}).get("id")) != CHAT_ID:
                        continue
                    text = msg.get("text", "").strip()
                    if not text:
                        continue
                    # 명령어 처리
                    first = text.split()[0].lower()
                    is_cmd = first.startswith("/") or first == "?"
                    if is_cmd:
                        log.info(f"[commander] 명령 수신: {text}")
                        response = _handle(text, self._bot)
                        _send(response, reply_markup=_reply_markup_for_text_command(text, self._bot))
            except Exception as e:
                fails += 1
                level = self._poll_fail_level(fails, self.POLL_WARN_AFTER)
                getattr(log, level)(f"[commander] 폴링 오류(연속 {fails}회): {mask_secrets(e)}")
                time.sleep(min(60, 5 * (2 ** min(fails - 1, 4))))

    def _handle_callback_query(self, callback: dict) -> None:
        callback_id = str(callback.get("id") or "")
        message = callback.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id") or "")
        if chat_id != CHAT_ID:
            _answer_callback_query(callback_id, "권한이 없습니다.")
            return
        data = str(callback.get("data") or "")
        _answer_callback_query(callback_id)
        log.info(f"[commander] 버튼 수신: {data}")
        response, reply_markup = _handle_callback_data(data, self._bot)
        message_id = int(message.get("message_id") or 0)
        if not _edit_message_text(chat_id, message_id, response, reply_markup=reply_markup):
            _send(response, reply_markup=reply_markup)

    def _get_updates(self) -> list:
        if not TOKEN:
            time.sleep(10)
            return []
        resp = requests.get(
            f"https://api.telegram.org/bot{TOKEN}/getUpdates",
            params={"offset": self._offset, "timeout": 30, "allowed_updates": ["message", "callback_query"]},
            timeout=35,
        )
        resp.raise_for_status()
        return resp.json().get("result", [])


# 전역 싱글톤
commander = TelegramCommander()


def _legacy_cmd_status_runtime(bot) -> str:
    now = datetime.now(KST).strftime("%H:%M")
    total_equity = float(bot._kis_total_equity_krw())
    cash = float(bot.risk.cash)
    stock_value = max(total_equity - cash, 0.0)
    lines = [f"📋<b>[현재 상태 {now}]</b>"]

    for market in ("KR", "US"):
        if not bot.session_active:
            lines.append(f"\n{market}: 세션 없음")
            continue
        j = bot.today_judgment
        if j.get("market") != market:
            continue
        mode = j.get("consensus", {}).get("mode", "-")
        pnl_pct = bot.risk.daily_pnl / max(bot.risk.session_start_equity, 1) * 100
        pnl_krw = int(bot.risk.daily_pnl)
        pnl_icon = "📈" if pnl_pct > 0 else "📉" if pnl_pct < 0 else "➖"
        lines.append(
            f"\n<b>{market}</b>  모드: {_ko_mode(mode)}\n"
            f"{pnl_icon} 오늘 손익: {pnl_pct:+.2f}%  {pnl_krw:+,}원"
        )

    pos = bot.risk.positions
    if pos:
        lines.append("\n💦 <b>보유 포지션</b>")
        for p in pos:
            entry = p.get("entry", 0)
            cur = p.get("current_price", entry)
            pnl = (cur / entry - 1) * 100 if entry else 0
            icon = "📈" if pnl > 0 else "📉"
            lines.append(f"  {icon} {_display_symbol(p['ticker'])} {p['qty']}주 | {cur:,.0f}원 | {pnl:+.2f}%")
    else:
        lines.append("\n💦 보유 포지션 없음")

    lines.append(
        f"\n현금: {cash:,.0f}원 | 주식평가: {stock_value:,.0f}원 | 총자산: {total_equity:,.0f}원"
    )
    lines.append(
        f"공통 주문한도: {int(bot.risk.max_order_krw):,}원 | 수수료: {int(bot.risk.total_fee):,}원"
    )
    return "\n".join(lines)
