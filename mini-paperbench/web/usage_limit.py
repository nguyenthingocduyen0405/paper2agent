"""Claude 구독 사용량을 보고 LLM을 쓰는 단계를 시작할지, 워커를 쉬게 할지 정한다.

claude-bridge는 Claude Code가 호출마다 알려 주는 구독 사용량(5시간 창, 7일 창의 사용 비율과 다시 채워지는 시각)을
GET /v1/usage로 보여 준다(LLM을 부르지 않는다). 웹은 이것을 CACHE_SEC마다 읽어
- 사용 비율이 시작 기준(5시간 START_MAX_5H, 7일 START_MAX_7D) 이상이면 LLM을 쓰는 새 단계(채점 기준 설계, 코드 작성,
  검증, 코드 고치기, GPU 실행)를 시작하지 않고 작업을 '사용 한도 대기'로 둔다. 진행 중인 단계는 끝까지 간다.
- 한도에 걸렸거나(맨 위 상태 rejected) 5시간·7일 창이 멈춤 기준(PAUSE_AT) 이상이면 다시 채워질 때까지 judge 워커도 쉬게 한다
  (judge/common.py의 LLM_PAUSE_KEY). 남은 몫은 사람이 직접 쓰는 Claude를 위해 남겨 둔다.
창이 다시 채워지는 시각이 지나면 그 창은 0으로 본다. 다음 호출이 실제 값을 다시 알려 준다.
사용량을 모르면(브리지가 막 다시 떴거나 응답하지 않음) 막지 않는다. 한도에 걸리면 그때 각 단계가 기다린다.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from datetime import datetime, timedelta, timezone

from judge.common import LLM_PAUSE_REASON_KEY, llm_paused_until, pause_llm

log = logging.getLogger("usage_limit")

START_MAX_5H = float(os.environ.get("CLAUDE_START_MAX_5H", "0.80"))
START_MAX_7D = float(os.environ.get("CLAUDE_START_MAX_7D", "0.90"))
PAUSE_AT = float(os.environ.get("CLAUDE_PAUSE_AT", "0.95"))
UNKNOWN_RESET_SEC = 600  # 다시 채워지는 시각을 모를 때 기다렸다가 다시 보는 시간
GATE_WINDOWS = ("five_hour", "seven_day")  # 일을 막는 데 쓰는 창
CACHE_SEC = 20
REDIS_USAGE_KEY = "paperbench:claude_usage_last"
REDIS_USAGE_TTL_SEC = 8 * 24 * 3600
WINDOW_LABEL = {"five_hour": "5시간", "seven_day": "7일", "seven_day_opus": "7일(Opus)",
                "seven_day_sonnet": "7일(Sonnet)", "overage": "추가 사용"}

_cache: dict = {"at": 0.0, "data": None}
KST = timezone(timedelta(hours=9))


def fmt_kst(t: float | None) -> str:
    """이벤트 글에 쓰는 한국 시각(예: 12-03 02:00)."""
    return datetime.fromtimestamp(t, KST).strftime("%m-%d %H:%M") if t else "알 수 없는 시각"


def _url() -> str | None:
    if os.environ.get("LLM_USAGE_URL"):
        return os.environ["LLM_USAGE_URL"]
    base = os.environ.get("LLM_BASE_URL", "").rstrip("/")
    return f"{base}/usage" if base else None


def fetch(force: bool = False) -> dict | None:
    """브리지가 마지막으로 받은 사용량. 읽지 못하면 마지막으로 읽은 값(없으면 None)."""
    now = time.time()
    if not force and now - _cache["at"] < CACHE_SEC:
        return _cache["data"]
    _cache["at"] = now
    url = _url()
    if not url:
        return _cache["data"]
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            data = json.loads(resp.read())
        if isinstance(data, dict):
            _cache["data"] = data
    except Exception as e:  # 브리지가 다시 뜨는 중이거나 예전 버전(이 경로가 없음): 막지 않는다
        log.debug("usage fetch failed: %s", e)
    return _cache["data"]


def _start_max(window: str) -> float:
    return START_MAX_5H if window == "five_hour" else START_MAX_7D


def _now_value(util, status, reset, updated, now):
    """창 하나의 지금 값 (사용 비율, 상태, 다시 채워지는 시각). 그 시각이 지났으면 다시 채워진 것(0)으로 본다.
    시각을 모르면 받은 때부터 UNKNOWN_RESET_SEC 동안만 믿고, 그 뒤에는 모르는 값(None)으로 본다
    (다음 호출이 새 값을 알려 준다. 시각이 매번 뒤로 밀려 영원히 쉬는 일이 없게)."""
    if reset:
        return (0.0, "allowed", None) if reset <= now else (util, status, reset)
    until = (updated or now) + UNKNOWN_RESET_SEC
    return (util, status, until) if until > now else (None, None, None)


def decide(usage: dict | None, paused_until: float | None, now: float | None = None) -> dict:
    """사용량과 워커 쉼 표시로 정한다.
    start: LLM을 쓰는 새 단계를 시작해도 되는가. pause_until: 워커를 이 시각까지 쉬게 할 것(없으면 None).
    until: 막혔으면 다시 볼 수 있는 시각. reason: 화면에 쓸 이유. windows: 창마다 사용 비율과 다시 채워지는 시각.
    일을 막는 데는 5시간·7일 창(GATE_WINDOWS)의 사용 비율과 맨 위 상태만 쓴다. 요청이 거절되는지는 창마다의 상태가 아니라
    맨 위 상태가 말한다(Claude Code의 사용 한도 정보 설명). 다른 창(모델별 7일 등)은 보여 주기만 한다."""
    now = time.time() if now is None else now
    usage = usage or {}
    updated = usage.get("updated_at")
    windows: dict[str, dict] = {}
    for name, w in (usage.get("windows") or {}).items():
        util, status, reset = _now_value(w.get("utilization"), w.get("status"), w.get("resets_at"), updated, now)
        gates = name in GATE_WINDOWS
        windows[name] = {"utilization": util, "resets_at": reset, "status": status, "label": WINDOW_LABEL.get(name, name),
                         "gates": gates, "start_max": _start_max(name) if gates else None}
    gating = [(n, w) for n, w in windows.items() if w["gates"] and w["utilization"] is not None]
    hard = [(n, w) for n, w in gating if w["utilization"] >= PAUSE_AT]
    soft = [(n, w) for n, w in gating if w["utilization"] >= w["start_max"]]
    _, top_status, top_reset = _now_value(None, usage.get("status"), usage.get("resets_at"), updated, now)
    refused = top_status == "rejected"
    out = {"start": True, "pause_until": None, "until": None, "reason": "", "windows": windows,
           "known": bool(windows) or usage.get("status") is not None, "updated_at": updated,
           "start_max": {"5h": START_MAX_5H, "7d": START_MAX_7D}, "pause_at": PAUSE_AT}
    if refused or hard:
        until = max([w["resets_at"] for _, w in hard] + ([top_reset] if refused else []))
        what = f"{WINDOW_LABEL.get(usage.get('type'), '사용')} 한도에 걸림" if refused else _describe(hard)
        out.update(start=False, pause_until=until, until=until,
                   reason=f"Claude 사용량이 한도에 가까워({what}) 다시 채워질 때까지 LLM 호출을 쉽니다")
    elif soft:
        out.update(start=False, until=max(w["resets_at"] for _, w in soft),
                   reason=f"Claude 사용량이 시작 기준을 넘어({_describe(soft)}) 새 단계를 시작하지 않습니다")
    if paused_until and paused_until > now:
        out["paused"] = paused_until
        if out["until"] is None or paused_until > out["until"]:
            out.update(start=False, until=paused_until,
                       reason=out["reason"] or "Claude 사용 한도에 걸려 다시 채워질 때까지 LLM 호출을 쉽니다")
    return out


def _describe(items: list[tuple[str, dict]]) -> str:
    return ", ".join(f"{w['label']} {round(100 * (w['utilization'] or 0))}%" for _, w in items)


def _has_usage_data(u: dict | None) -> bool:
    return isinstance(u, dict) and (bool(u.get("windows")) or u.get("status") is not None)


def _sync_usage_with_redis(r, live: dict | None) -> dict | None:
    """claude-bridge가 재시작돼 메모리 캐시가 비었더라도 Redis에 저장된 직전 사용량을 이어받는다."""
    if r is None:
        return live
    if _has_usage_data(live):
        try:
            r.set(REDIS_USAGE_KEY, json.dumps(live), ex=REDIS_USAGE_TTL_SEC)
        except Exception:
            log.debug("could not persist usage snapshot to Redis", exc_info=True)
        return live
    try:
        raw = r.get(REDIS_USAGE_KEY)
        if raw:
            cached = json.loads(raw)
            if _has_usage_data(cached):
                return cached
    except Exception:
        log.debug("could not read cached usage snapshot from Redis", exc_info=True)
    return live


def snapshot(r) -> dict:
    """화면용: 지금 판단(바꾸는 것 없음). 워커가 쉬는 중이면 그 이유도 붙인다."""
    paused = None
    why = None
    if r is not None:
        try:
            paused = llm_paused_until(r)
            why = r.get(LLM_PAUSE_REASON_KEY) if paused else None
        except Exception:
            log.debug("could not read the LLM pause key", exc_info=True)
    g = decide(_sync_usage_with_redis(r, fetch()), paused)
    g["paused_until"], g["pause_reason"] = paused, why
    return g


def gate(r) -> dict:
    """이번 차례의 판단. 브리지가 멈춤 기준을 넘었다고 하면 워커도 쉬게 한다(r: Redis, 없으면 None)."""
    paused = None
    if r is not None:
        try:
            paused = llm_paused_until(r)
        except Exception:
            log.debug("could not read the LLM pause key", exc_info=True)
    g = decide(_sync_usage_with_redis(r, fetch()), paused)
    if r is not None and g["pause_until"] and (paused is None or g["pause_until"] > paused):
        try:
            pause_llm(r, g["pause_until"], g["reason"])
        except Exception:
            log.warning("could not set the LLM pause key", exc_info=True)
    return g


OPEN = {"start": True, "pause_until": None, "until": None, "reason": "", "windows": {}, "known": False}


def future_or_none(t: float | None, now: float | None = None) -> float | None:
    """한도가 풀리는 시각이 앞으로의 시각이면 그대로, 이미 지났거나 없으면 None(낡은 값으로 바로 다시 시작하지 않게)."""
    now = time.time() if now is None else now
    return t if t and t > now else None
