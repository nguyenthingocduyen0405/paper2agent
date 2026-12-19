"""큐·워커·집계가 같이 쓰는 Redis 키 이름과 설정."""
import os
import time

import redis
from dotenv import load_dotenv

load_dotenv()

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6380/0")
GROUP = "workers"
GLOBAL_STREAM = "pb:global:tasks"   # 예전 공용 스트림. 지금은 남은 메시지만 처리한다
# multi-run 모드에서 채점 중인 run 목록. 워커가 돌아가며 run마다 한 항목씩 가져간다(라운드 로빈).
ACTIVE_RUNS = "pb:global:runs"
MULTI_RUN_IDS = ("multi", "*", "auto")

# 이 시간(초) 동안 XACK되지 않은 메시지는 죽은 워커의 것으로 보고 다른 워커가 가져간다.
# 채점 1건의 최대 소요 시간보다 길어야 한다.
CLAIM_IDLE_SEC = float(os.environ.get("CLAIM_IDLE_SEC", "120"))
# 모의 채점(부하 시험 등)은 항목 하나가 몇 초면 끝나므로, 죽은 워커의 항목을 훨씬 빨리 되찾아도 된다.
MOCK_CLAIM_IDLE_SEC = float(os.environ.get("MOCK_CLAIM_IDLE_SEC", "30"))
MAX_DELIVERIES = int(os.environ.get("MAX_DELIVERIES", "3"))  # 이 횟수를 넘으면 실패로 기록하고 끝낸다

RATE_LIMIT_RPM = int(os.environ.get("RATE_LIMIT_RPM", "15"))
RATE_LIMIT_TPM = int(os.environ.get("RATE_LIMIT_TPM", "250000"))

# Claude 구독 사용 한도: 이 시각(unix 초)까지 워커가 새 항목을 가져가지 않는다. 키는 그 시각에 저절로 사라진다.
# 한도에 걸린 워커(judge/worker.py)와, 사용량이 멈춤 기준을 넘은 것을 본 웹(web/usage_limit.py)이 적는다.
LLM_PAUSE_KEY = "pb:global:llm_pause_until"
LLM_PAUSE_REASON_KEY = "pb:global:llm_pause_reason"


def is_mock_run(r, run: str) -> bool:
    """모의 채점(LLM을 부르지 않는) run인지. 사용 한도로 쉬는 중에도 채점할 수 있다."""
    return r.hget(k(run, "meta"), "mock") == "1" or os.environ.get("MOCK_JUDGE") == "1"


def llm_paused_until(r) -> float | None:
    """LLM 호출을 쉬는 중이면 다시 시작할 시각, 아니면 None."""
    v = r.get(LLM_PAUSE_KEY)
    try:
        until = float(v) if v else None
    except ValueError:
        return None
    return until if until and until > time.time() else None


def pause_llm(r, until: float, reason: str) -> None:
    """until까지 LLM 호출을 쉬게 한다. 이미 더 늦게까지 쉬기로 했으면 그대로 둔다."""
    current = llm_paused_until(r)
    if current and current >= until:
        return
    exat = int(until) + 1
    r.set(LLM_PAUSE_KEY, str(until), exat=exat)
    r.set(LLM_PAUSE_REASON_KEY, reason[:300], exat=exat)


# 완료된 run의 Redis 키를 이 시간(초) 뒤 자동 정리한다(기본 7일, 0 이하이면 유지).
RUN_TTL_SEC = int(os.environ.get("REDIS_RUN_TTL_SEC", str(7 * 24 * 3600)))
RUN_KEYS = ("tasks", "total", "meta", "results", "events", "retries", "failures", "aborted")


def connect() -> redis.Redis:
    return redis.Redis.from_url(REDIS_URL, decode_responses=True)


def k(run: str, name: str) -> str:
    """run별 키: tasks, total, meta, results, events, retries, failures, aborted"""
    return f"pb:{run}:{name}"


def expire_run(r, run: str, ttl_sec: int = RUN_TTL_SEC) -> int:
    """완료·중단된 run의 Redis 키에 만료 시간을 설정한다."""
    if ttl_sec <= 0 or not run:
        return 0
    updated = 0
    for suffix in RUN_KEYS:
        if r.expire(k(run, suffix), ttl_sec):
            updated += 1
    return updated
