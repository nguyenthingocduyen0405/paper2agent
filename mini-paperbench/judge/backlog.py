"""채점 큐에 남은 일의 양. KEDA가 judge 워커 수를 정할 때 쓴다(k8s/60-judge-worker-keda.yaml).

남은 일 = 아직 아무 워커도 가져가지 않은 메시지(lag) + 가져갔지만 ACK하지 않은 메시지(pending).
메시지 하나는 채점 항목 하나이거나, 실험 조합 하나(그룹 채점)다.

- 채점 중인 run은 ACTIVE_RUNS 목록에 있고, run마다 스트림 pb:<run>:tasks가 있다.
- 예전 공용 스트림(pb:global:tasks)은 ACK한 메시지를 지우므로, 길이(XLEN)가 곧 남은 일이다.
- Claude 사용 한도로 쉬는 중(paused_until)이면 워커는 실제 채점을 멈추고 모의 채점만 한다(judge/worker.py).
  그래서 쉬는 동안 backlog에는 모의 채점 run만 넣는다. 실제 채점의 남은 일은 waiting_for_limit로 따로 알려 준다
  (넣으면 아무 일도 못 하는 워커가 8개까지 늘어난다).
"""
from __future__ import annotations

from redis.exceptions import ResponseError

from judge.common import ACTIVE_RUNS, GLOBAL_STREAM, GROUP, is_mock_run, k, llm_paused_until


def _group_backlog(r, stream: str) -> int | None:
    """스트림의 consumer group에 남은 메시지 수. 그룹이나 스트림이 없으면 None."""
    try:
        groups = r.xinfo_groups(stream)
    except ResponseError as e:
        if "no such key" not in str(e).lower():  # 그 밖의 오류(WRONGTYPE 등)는 추정치로 덮지 않고 알린다
            raise
        return None  # 스트림이 없다(만료되었거나 아직 안 만들었다)
    for g in groups:
        if g.get("name") != GROUP:
            continue
        pending = int(g.get("pending") or 0)
        lag = g.get("lag")
        if lag is None:  # 중간 메시지를 지운 스트림은 Redis가 lag를 계산하지 못한다
            return None
        return int(lag) + pending
    return None


def _run_backlog(r, run: str) -> int:
    if r.exists(k(run, "aborted")):  # 중단된 run의 메시지는 워커가 채점하지 않고 버린다
        return 0
    n = _group_backlog(r, k(run, "tasks"))
    if n is not None:
        return n
    # lag를 모를 때: 전체 항목 수 - 저장된 결과 수(그룹 채점이면 실제 메시지 수보다 크게 나온다. 늘리는 쪽으로만 틀린다)
    total = r.get(k(run, "total"))
    if total is None:
        return 0
    return max(0, int(total) - r.hlen(k(run, "results")))


def backlog(r) -> dict:
    """채점 큐 상태. KEDA는 backlog 값을 본다."""
    runs = list(dict.fromkeys(r.lrange(ACTIVE_RUNS, 0, -1)))   # 같은 run이 두 번 들어 있어도 한 번만 센다
    per_run = {run: _run_backlog(r, run) for run in runs}
    legacy = int(r.xlen(GLOBAL_STREAM)) if r.exists(GLOBAL_STREAM) else 0
    paused_until = llm_paused_until(r)
    waiting = 0
    if paused_until is not None:  # 쉬는 동안 워커가 할 수 있는 일은 모의 채점뿐이다
        waiting = legacy + sum(n for run, n in per_run.items() if not is_mock_run(r, run))
        total = sum(n for run, n in per_run.items() if is_mock_run(r, run))
    else:
        total = sum(per_run.values()) + legacy
    return {
        "backlog": total,
        "waiting_for_limit": waiting,
        "runs": len(runs),
        "per_run": per_run,
        "legacy": legacy,
        "paused_until": paused_until,
    }
