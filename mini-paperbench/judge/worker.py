"""워커: Stream에서 리프를 하나씩 받아 채점하고, 결과를 저장한 뒤 XACK한다.

장애 복구: 매 반복마다 먼저 XAUTOCLAIM으로 CLAIM_IDLE_SEC 넘게 ACK되지 않은 메시지
(죽은 워커가 들고 있던 것)를 가져온다. 없으면 XREADGROUP으로 새 메시지를 읽는다.
결과는 리프 ID를 키로 HSET하므로 같은 리프가 두 번 처리돼도 결과는 1개다.

모드:
- RUN_ID=multi (또는 *, auto): 여러 run의 작업을 재시작 없이 동시에 처리한다. 채점 중인 run은
  목록(pb:global:runs)에 있고, 워커는 그 목록을 돌아가며 run마다 한 항목씩 가져간다(라운드 로빈).
  그래서 먼저 들어온 큰 작업이 끝날 때까지 뒤 작업이 기다리지 않고 모든 run이 같이 진행된다.
  항목은 run별 스트림(pb:<run>:tasks)에 있고, 각 메시지의 run 필드로 논문·제출물을 찾아 채점한다.
  예전 공용 스트림(pb:global:tasks)에 남은 메시지도 처리한다.
- RUN_ID=<run>: 기존 단일 run 모드(scripts/k8s_run.sh, k8s_bench.sh와 호환).

Claude 구독 사용 한도: 채점하다 한도에 걸리면 run을 멈추지 않는다. 그 항목을 새 메시지로 다시 넣고(배달 횟수가 쌓여
실패로 끝나지 않게), 한도가 풀리는 시각까지 모든 워커가 새 항목을 가져가지 않는다(judge/common.py의 LLM_PAUSE_KEY).
웹도 사용량이 멈춤 기준을 넘으면 같은 키를 적는다. 풀리면 남은 항목을 이어서 채점한다.

프롬프트 캐시: 같은 run의 같은 종류 리프는 system 메시지(논문 + 제출물)가 같아서 캐시를 같이 쓴다(judge/judge.py).
워커 여러 개가 run의 첫 리프들을 한꺼번에 채점하면 아무도 캐시를 못 읽고 모두 처음부터 읽는다. 그래서 run·종류마다
한 워커가 먼저 하나를 채점해 캐시를 채우고, 다른 워커는 그동안(최대 WARM_WAIT_SEC) 기다린다.
호출 한도(RATE_LIMIT_TPM)에는 캐시를 채운 뒤로는 캐시에서 읽는 부분을 10%로 쳐서 넣는다.

사용: python -m judge.worker --run multi
     python -m judge.worker --run r1 [--exit-when-done]
"""
import argparse
import collections
import json
import os
import random
import signal
import socket
import sys
import time
from pathlib import Path

from redis.exceptions import ResponseError

from judge.common import (ACTIVE_RUNS, CLAIM_IDLE_SEC, GLOBAL_STREAM, GROUP, MAX_DELIVERIES,
                          MOCK_CLAIM_IDLE_SEC, MULTI_RUN_IDS, RATE_LIMIT_RPM, RATE_LIMIT_TPM, connect, is_mock_run, k,
                          llm_paused_until, pause_llm)
from judge.judge import (GROUP_TOKENS_PER_CELL, is_fatal_llm_error, is_quota_error, judge_group, judge_leaf,
                         quota_resets_at, read_submission)
from judge.ratelimit import RateLimiter

MAX_RUN_CACHE = 16
# multi-run 모드에서 죽은 워커가 들고 있던 항목을 이 간격(초)마다 찾는다(CLAIM_IDLE_SEC보다 훨씬 짧으면 된다)
RECLAIM_EVERY_SEC = float(os.environ.get("RECLAIM_EVERY_SEC", "15"))
RECLAIM_SCAN_PAGES = 20
# 캐시를 채우는 첫 채점을 다른 워커가 기다리는 최대 시간(초). 기다리는 동안에도 메시지를 들고 있으므로
# 기다린 시간 + 채점 시간(claude-bridge 최대 600초)이 CLAIM_IDLE_SEC보다 짧아야 다른 워커가 같은 항목을 되찾아 가지
# 않는다(k8s: 900초 → 120초). 첫 채점이 이보다 오래 걸리면 기다리던 워커는 캐시 없이 채점한다(비용만 더 든다).
WARM_WAIT_SEC = float(os.environ.get("WARM_WAIT_SEC", str(min(120.0, CLAIM_IDLE_SEC / 6))))
WARM_POLL_SEC = 2.0
WARM_TTL_SEC = 3600  # '캐시를 채웠다' 표시를 남겨 두는 시간. 같은 run을 계속 채점하는 동안은 캐시도 살아 있다
CRITERION_TOKENS = 2_000  # 리프마다 바뀌는 부분(기준 + 채점 지시)의 대략적인 토큰 수
# 한도에 걸렸는데 풀리는 시각을 모를 때 쉬는 시간(초). 쉬는 동안 이 간격 이하로 깨어 키를 다시 본다
QUOTA_RETRY_SEC = float(os.environ.get("QUOTA_RETRY_SEC", "600"))
PAUSE_POLL_SEC = 15.0

# 종료 요청(SIGTERM: KEDA가 워커를 줄이거나 배포로 Pod를 바꿀 때). 받으면 새 항목을 가져가지 않고,
# 지금 채점 중인 항목을 끝내고 ACK한 뒤 종료한다. 그래야 축소할 때 채점이 버려지고 CLAIM_IDLE_SEC 뒤
# 다시 채점(Claude 사용량 두 배)되지 않는다. Pod의 terminationGracePeriodSeconds는 채점 1건보다 길어야 한다.
STOP = {"requested": False}


def _request_stop(signum, _frame) -> None:
    if not STOP["requested"]:
        print(f"got signal {signum}; finishing the current item, then exiting", flush=True)
    STOP["requested"] = True


def install_stop_handler() -> None:
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)


def claim_idle_sec(r, run: str | None) -> float:
    """이 run의 항목을 죽은 워커의 것으로 볼 때까지 기다리는 시간(초). 모의 채점은 몇 초면 끝나서 짧게 둔다."""
    if run and is_mock_run(r, run):
        return min(MOCK_CLAIM_IDLE_SEC, CLAIM_IDLE_SEC)
    return CLAIM_IDLE_SEC


def wait_while_paused(r, consumer: str, state: dict, sleep: bool = True) -> bool:
    """LLM 호출을 쉬는 중이면 조금 기다리고 True(이번 반복에는 실제 채점 항목을 가져가지 않는다).
    sleep=False면 기다리지 않고 바로 알려 준다(그동안 모의 채점 항목은 처리할 수 있다)."""
    until = llm_paused_until(r)
    if until is None:
        if state.pop("paused", None):
            print(f"[{consumer}] Claude usage limit wait is over; resuming", flush=True)
        return False
    if not state.get("paused"):
        print(f"[{consumer}] Claude usage limit: not taking items until {time.strftime('%Y-%m-%d %H:%M', time.localtime(until))}",
              flush=True)
        state["paused"] = True
    if sleep:
        _sleep_unless_stopping(max(1.0, min(PAUSE_POLL_SEC, until - time.time())))
    return True


def _sleep_unless_stopping(sec: float) -> None:
    end = time.time() + sec
    while not STOP["requested"] and time.time() < end:
        time.sleep(min(1.0, end - time.time()))


def wait_for_run(r, run: str, poll_sec: float = 5.0) -> None:
    """작업 생성기보다 워커가 먼저 뜰 수 있다(쿠버네티스). run이 생길 때까지 한 번만 알리고 기다린다."""
    logged = False
    while not r.exists(k(run, "total")):
        if not logged:
            print(f"waiting for run '{run}' to be created", flush=True)
            logged = True
        time.sleep(poll_sec)


def _load_run_ctx(r, run: str, cache: collections.OrderedDict) -> dict | None:
    """run별 논문·제출물 메타를 LRU 캐시로 불러온다."""
    if run in cache:
        cache.move_to_end(run)
        return cache[run]
    meta = r.hgetall(k(run, "meta"))
    if not meta or "paper_dir" not in meta or "submission_dir" not in meta:
        return None
    paper_dir = Path(meta["paper_dir"])
    submission_dir = Path(meta["submission_dir"])
    try:
        paper_md = (paper_dir / "paper.md").read_text()
        addendum = "\n".join(
            (paper_dir / f).read_text() for f in ("addendum.md", "judge.addendum.md") if (paper_dir / f).exists()
        ).strip()
    except OSError:
        return None
    try:
        submission_chars = len(read_submission(submission_dir, "Code Development"))
    except OSError:
        submission_chars = 40_000
    context_tokens = (len(paper_md) + len(addendum) + submission_chars + 8_000) // 4  # system 메시지
    ctx = {
        "paper_md": paper_md,
        "addendum": addendum,
        "submission_dir": submission_dir,
        "est_tokens": context_tokens + CRITERION_TOKENS,               # 캐시를 못 읽을 때
        "est_tokens_warm": context_tokens // 10 + CRITERION_TOKENS,   # 캐시에서 읽을 때(10%로 친다)
        "mock": meta.get("mock") == "1" or os.environ.get("MOCK_JUDGE") == "1",
        "quick": meta.get("quick") == "1",
    }
    cache[run] = ctx
    while len(cache) > MAX_RUN_CACHE:
        cache.popitem(last=False)
    return ctx


def _warm_keys(run: str, category: str) -> tuple[str, str]:
    return k(run, f"warm:{category}"), k(run, f"warming:{category}")


def wait_or_warm(r, run: str, category: str, consumer: str, wait_sec: float | None = None) -> bool:
    """이 run·종류의 캐시가 채워졌으면 바로 False. 아무도 채우고 있지 않으면 이 워커가 맡고 True(채점 뒤 warm_done).
    다른 워커가 채우는 중이면 끝날 때까지 기다린다. 그 워커가 실패하면 이어받고, wait_sec이 지나면 그냥 채점한다."""
    warm, warming = _warm_keys(run, category)
    wait_sec = WARM_WAIT_SEC if wait_sec is None else wait_sec
    deadline = time.time() + wait_sec
    while not r.exists(warm):
        if r.set(warming, consumer, nx=True, ex=max(1, int(wait_sec))):
            return True
        if time.time() >= deadline or r.exists(k(run, "aborted")):
            break
        time.sleep(WARM_POLL_SEC)
    return False


def warm_done(r, run: str, category: str, ok: bool, consumer: str) -> None:
    warm, warming = _warm_keys(run, category)
    if ok:
        r.set(warm, "1", ex=WARM_TTL_SEC)
    if r.get(warming) == consumer:  # 시간이 지나 다른 워커가 이어받았으면 그 워커의 표시는 지우지 않는다
        r.delete(warming)  # 실패했으면 기다리던 워커 하나가 이어받는다


def process_message(r, stream: str, consumer: str, limiter: RateLimiter,
                    msg_id: str, fields: dict, reclaimed: bool,
                    run_override: str | None = None,
                    cache: collections.OrderedDict | None = None) -> None:
    run = run_override or fields.get("run")
    leaf = json.loads(fields["leaf"])
    leaf_id = fields["leaf_id"]
    # 실험 격자 칸 묶음(judge/generate_tasks.py): 한 번에 채점하고 결과는 칸마다 남긴다. 묶음이 아니면 리프 하나
    batch = json.loads(fields["group"]) if fields.get("group") else [leaf]

    def log(msg: str) -> None:
        prefix = f"[{consumer} {run}]" if run_override is None and run else f"[{consumer}]"
        print(f"{prefix} {msg}", flush=True)

    def save(result: dict, lid: str = leaf_id) -> None:
        r.hset(k(run, "results"), lid, json.dumps(result, ensure_ascii=False))

    def ack_and_trim() -> None:
        r.xack(stream, GROUP, msg_id)
        if stream == GLOBAL_STREAM and hasattr(r, "xdel"):
            r.xdel(stream, msg_id)

    if not run or r.exists(k(run, "aborted")) or not r.exists(k(run, "total")):
        # 중단되었거나 이미 정리된 run의 메시지는 버리고 ACK한다(다른 run을 막지 않게)
        ack_and_trim()
        return

    if reclaimed:
        r.incr(k(run, "retries"))
        # 몇 번째 배달인지 확인해서, 계속 실패하는 메시지는 실패로 기록하고 끝낸다
        info = r.xpending_range(stream, GROUP, min=msg_id, max=msg_id, count=1)
        if info and info[0]["times_delivered"] > MAX_DELIVERIES:
            for lf in batch:
                save({"leaf_id": lf["id"], "error": "max deliveries exceeded", "worker": consumer}, lf["id"])
            ack_and_trim()
            log(f"gave up {leaf_id[:8]}" + (f" (+{len(batch) - 1} grid items)" if len(batch) > 1 else ""))
            return

    run_cache = cache if cache is not None else collections.OrderedDict()
    ctx = _load_run_ctx(r, run, run_cache)
    if ctx is None:
        # 논문·메타를 아직 못 읽는다(공유 볼륨이 늦게 붙었거나 잠깐 오류). 결과 없이 ACK하면 그 항목은 사라지고
        # run이 끝나지 않는다. ACK하지 않고 두면 다시 배달되고, MAX_DELIVERIES를 넘으면 오류 결과를 남기고 끝난다.
        log(f"cannot read paper/meta for {leaf_id[:8]}; leaving it for retry")
        return

    # 모의 채점은 LLM을 부르지 않으므로 캐시를 채울 일도, 공용 호출 한도를 쓸 일도 없다(실제 작업이 쓸 한도를 뺏지 않게)
    category = leaf["task_category"]
    warming = False if ctx["mock"] else wait_or_warm(r, run, category, consumer)
    if r.exists(k(run, "aborted")):  # 기다리는 동안 중단됐다
        if warming:
            warm_done(r, run, category, ok=False, consumer=consumer)
        ack_and_trim()
        return
    started = time.time()
    for lf in batch:
        r.rpush(k(run, "events"), json.dumps({"leaf_id": lf["id"], "worker": consumer, "event": "start", "t": started}))
    est = ctx["est_tokens"] if warming or not r.exists(_warm_keys(run, category)[0]) else ctx["est_tokens_warm"]
    est += GROUP_TOKENS_PER_CELL * (len(batch) - 1)  # 묶음은 칸마다 출력이 조금씩 는다
    waited = 0.0 if ctx["mock"] else limiter.acquire(est)
    try:
        if len(batch) > 1:
            outs = judge_group(ctx["paper_md"], ctx["addendum"], ctx["submission_dir"], batch,
                               mock=ctx["mock"], quick=ctx["quick"])
        else:
            outs = [judge_leaf(ctx["paper_md"], ctx["addendum"], ctx["submission_dir"], leaf,
                               mock=ctx["mock"], quick=ctx["quick"])]
    except Exception as e:  # ACK하지 않는다 → CLAIM_IDLE_SEC 뒤 다른 워커(또는 자신)가 다시 가져간다
        if warming:
            warm_done(r, run, category, ok=False, consumer=consumer)
        if is_quota_error(e):
            # 사용 한도: 실패가 아니다. 모든 워커를 쉬게 하고, 이 항목은 새 메시지로 다시 넣어 풀린 뒤 채점한다
            until = quota_resets_at(e)
            if not until or until <= time.time():  # 시각을 모르거나 이미 지났다: 조금 쉬었다가 다시 본다
                until = time.time() + QUOTA_RETRY_SEC
            pause_llm(r, until, f"{type(e).__name__}: {str(e)[:200]}")
            r.xadd(stream, fields)
            ack_and_trim()
            log(f"usage limit on {leaf_id[:8]}; requeued, all workers wait until "
                f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(until))}")
            return
        r.incr(k(run, "failures"))
        log(f"error on {leaf_id[:8]}: {type(e).__name__}: {str(e)[:200]}")
        if is_fatal_llm_error(e):
            # 사용 한도·인증 실패: 재시도해도 풀리지 않는다. run을 중단 표시한다.
            r.set(k(run, "aborted"), f"{type(e).__name__}: {str(e)[:300]}")
            if run_override is None:
                ack_and_trim()
        return
    finished = time.time()
    if warming:
        warm_done(r, run, category, ok=True, consumer=consumer)
    if len(outs) < len(batch):  # 묶음 채점이 칸을 덜 돌려줬다: 빠진 칸은 오류로 남긴다(조용히 사라지지 않게)
        missing = [lf for lf in batch[len(outs):]]
        for lf in missing:
            save({"leaf_id": lf["id"], "error": "missing in group output", "worker": consumer}, lf["id"])
        log(f"group output short by {len(missing)} for {leaf_id[:8]}")
    if r.exists(k(run, "total")) and not r.exists(k(run, "aborted")):
        for lf, out in zip(batch, outs):
            result = {
                "leaf_id": lf["id"],
                "category": lf["task_category"],
                "requirements": lf["requirements"],
                "score": out["score"],
                "verdict": out.get("verdict"),
                "summary": out.get("summary", ""),
                "reason": out["reason"],
                "usage": out["usage"],
                "parse_retries": out["parse_retries"],
                "worker": consumer,
                "started_at": started,
                "finished_at": finished,
                "ratelimit_wait_sec": round(waited, 2) if lf is batch[0] else 0.0,
            }
            if len(batch) > 1:  # 함께 채점한 칸 수. 호출 사용량은 첫 칸에만 적혀 있다
                result["group_size"] = out.get("group_size", len(batch))
                if out.get("group_fallback"):
                    result["group_fallback"] = True
            save(result, lf["id"])
            r.rpush(k(run, "events"), json.dumps({"leaf_id": lf["id"], "worker": consumer, "event": "done", "t": finished}))
    ack_and_trim()  # 결과 저장 후 ACK + 공용 스트림이면 XDEL로 메모리 누적 방지
    verdicts = " ".join(str(o.get("verdict") or o["score"]) for o in outs)
    log(f"done {leaf_id[:8]}{f' (grid of {len(batch)})' if len(batch) > 1 else ''} {verdicts} {finished - started:.1f}s")


def _ensure_group(r, stream: str) -> None:
    try:
        r.xgroup_create(stream, GROUP, id="0", mkstream=True)
    except ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise


def _run_finished(r, run: str) -> bool:
    """더 채점할 항목이 없는 run인지: 기록이 지워졌거나, 중단됐거나, 결과가 다 모였다."""
    total = r.get(k(run, "total"))
    if total is None or r.exists(k(run, "aborted")):
        return True
    return r.hlen(k(run, "results")) >= int(total)


def _reclaim_one(r, consumer: str, limiter: RateLimiter, cache: collections.OrderedDict,
                 only_mock: bool = False) -> bool:
    """죽은 워커가 오래(실제 채점 CLAIM_IDLE_SEC, 모의 채점 MOCK_CLAIM_IDLE_SEC) 들고 있던 항목을 하나 가져와
    채점한다. 채점했으면 True. only_mock이면 모의 채점 run만 본다(사용 한도로 쉬는 동안)."""
    runs = list(dict.fromkeys(r.lrange(ACTIVE_RUNS, 0, -1)))
    # 목록 순서대로 찾으면 장애 뒤 쌓인 항목을 앞 작업부터 다 되찾느라 뒤 작업이 멈춘다. 순서를 섞어 고르게 되찾는다.
    random.shuffle(runs)
    targets = [(run, k(run, "tasks")) for run in runs if not only_mock or is_mock_run(r, run)]
    if not only_mock:
        targets.append((None, GLOBAL_STREAM))
    for run, stream in targets:
        if not r.exists(stream):  # run 기록이 만료되었거나 지워졌다
            continue
        min_idle = int(claim_idle_sec(r, run) * 1000)
        cursor = "0-0"
        # XAUTOCLAIM은 한 번에 pending 항목을 count*10개까지만 훑는다. 앞쪽에 아직 채점 중인(idle이 짧은) 항목이
        # 몰려 있으면 뒤의 죽은 항목을 못 찾으므로, 돌려준 다음 커서로 이어서 찾는다(한 번에 최대 RECLAIM_SCAN_PAGES쪽).
        for _ in range(RECLAIM_SCAN_PAGES):
            try:
                resp = r.xautoclaim(stream, GROUP, consumer, min_idle_time=min_idle, start_id=cursor, count=1)
            except ResponseError as e:
                if "NOGROUP" in str(e):  # run 기록이 만료되어 스트림이 없다
                    break
                raise
            for msg_id, fields in resp[1]:
                if not fields:  # 이미 지워진 메시지
                    r.xack(stream, GROUP, msg_id)
                    continue
                print(f"[{consumer}] reclaimed {fields.get('run', '?')}/{fields['leaf_id'][:8]}", flush=True)
                process_message(r, stream, consumer, limiter, msg_id, fields, reclaimed=True, cache=cache)
                return True
            cursor = resp[0]
            if cursor in ("0-0", b"0-0"):
                break
    return False


def _read_one(r, consumer: str, limiter: RateLimiter, cache: collections.OrderedDict,
              only_mock: bool = False) -> bool:
    """채점 중인 run을 돌아가며 새 항목 하나를 가져와 채점한다. 채점했으면 True.

    LMOVE로 목록 맨 앞 run을 맨 뒤로 옮기면서 가져오므로, 여러 워커가 같이 돌아도 run마다 차례가 돌아간다.
    새 항목이 없는 run은 건너뛰고, 다 끝난 run은 목록에서 뺀다.
    """
    for _ in range(r.llen(ACTIVE_RUNS)):
        run = r.lmove(ACTIVE_RUNS, ACTIVE_RUNS, "LEFT", "RIGHT")
        if run is None:
            break
        stream = k(run, "tasks")
        resp = None
        if only_mock and not is_mock_run(r, run):
            continue
        if r.exists(stream):  # 없으면 run 기록이 만료되었거나 지워졌다
            try:
                resp = r.xreadgroup(GROUP, consumer, {stream: ">"}, count=1)
            except ResponseError as e:
                if "NOGROUP" not in str(e):
                    raise
        if resp and resp[0][1]:
            msg_id, fields = resp[0][1][0]
            process_message(r, stream, consumer, limiter, msg_id, fields, reclaimed=False, cache=cache)
            return True
        if _run_finished(r, run):
            r.lrem(ACTIVE_RUNS, 0, run)
    return False


def multi_step(r, consumer: str, limiter: RateLimiter, cache: collections.OrderedDict, state: dict,
               block_ms: int | None = 1000) -> bool:
    """multi-run 워커의 한 번 반복. 항목 하나를 채점했으면 True."""
    if not state.get("group_ready"):
        _ensure_group(r, GLOBAL_STREAM)
        state["group_ready"] = True
    if wait_while_paused(r, consumer, state, sleep=False):
        # 사용 한도로 쉬는 중: 실제 채점은 멈추고, LLM을 부르지 않는 모의 채점(부하 시험 등)만 계속한다
        if _reclaim_one(r, consumer, limiter, cache, only_mock=True) or \
                _read_one(r, consumer, limiter, cache, only_mock=True):
            return True
        _sleep_unless_stopping(PAUSE_POLL_SEC)
        return False
    now = time.time()
    if now - state.get("last_reclaim", 0.0) >= RECLAIM_EVERY_SEC:
        state["last_reclaim"] = now
        if _reclaim_one(r, consumer, limiter, cache):
            state["last_reclaim"] = 0.0  # 하나 찾았으면 다음 반복에서 또 찾는다
            return True
    if _read_one(r, consumer, limiter, cache):
        return True
    # 새 항목이 없다: 예전 공용 스트림에 남은 항목을 잠깐 기다리며 본다(빈 반복으로 CPU를 쓰지 않게)
    resp = r.xreadgroup(GROUP, consumer, {GLOBAL_STREAM: ">"}, count=1, block=block_ms)
    if resp and resp[0][1]:
        msg_id, fields = resp[0][1][0]
        process_message(r, GLOBAL_STREAM, consumer, limiter, msg_id, fields, reclaimed=False, cache=cache)
        return True
    return False


def run_multi_loop(r, consumer: str, limiter: RateLimiter) -> None:
    """채점 중인 여러 run을 재시작 없이 돌아가며 처리한다(라운드 로빈)."""
    cache: collections.OrderedDict = collections.OrderedDict()
    state: dict = {}
    print(f"[{consumer}] started (multi-run, round robin over {ACTIVE_RUNS})", flush=True)
    while not STOP["requested"]:
        try:
            multi_step(r, consumer, limiter, cache, state)
        except ResponseError as e:
            if "NOGROUP" in str(e):
                state["group_ready"] = False  # 예전 공용 스트림이 지워졌다: 다음 반복에서 다시 만든다
                continue
            print(f"[{consumer}] redis error: {type(e).__name__}: {str(e)[:200]}", flush=True)
            time.sleep(2)
        except Exception as e:
            print(f"[{consumer}] unexpected loop error: {type(e).__name__}: {str(e)[:200]}", flush=True)
            time.sleep(2)
    print(f"[{consumer}] stopped cleanly", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default=os.environ.get("RUN_ID"))
    ap.add_argument("--exit-when-done", action="store_true", help="모든 작업이 끝나면 종료")
    args = ap.parse_args()
    if not args.run:
        ap.error("--run or RUN_ID is required")

    r = connect()
    run = args.run
    consumer = f"{socket.gethostname()}-{os.getpid()}"
    limiter = RateLimiter(r, RATE_LIMIT_RPM, RATE_LIMIT_TPM)
    install_stop_handler()

    if run in MULTI_RUN_IDS:
        run_multi_loop(r, consumer, limiter)
        return

    stream = k(run, "tasks")
    wait_for_run(r, run)
    cache: collections.OrderedDict = collections.OrderedDict()
    _load_run_ctx(r, run, cache)

    print(f"[{consumer}] started", flush=True)
    total = int(r.get(k(run, "total")))
    idle_logged = False
    pause_state: dict = {}
    while not STOP["requested"]:
        if wait_while_paused(r, consumer, pause_state):
            continue
        if r.exists(k(run, "aborted")):
            print(f"[{consumer}] run aborted: {r.get(k(run, 'aborted'))}", flush=True)
            sys.exit(3)
        if not r.exists(k(run, "total")):
            # run 기록이 지워졌다(정리했거나 Redis가 다시 떴다). 죽지 않고 다른 run을 맡을 때까지 쉰다.
            if not idle_logged:
                print(f"[{consumer}] run is gone from Redis; idle until reassigned", flush=True)
                idle_logged = True
            time.sleep(30)
            continue
        idle_logged = False
        try:
            # 1) 죽은 워커가 들고 있던 메시지 먼저
            _, claimed, _ = r.xautoclaim(stream, GROUP, consumer, min_idle_time=int(claim_idle_sec(r, run) * 1000),
                                         count=1)
            if claimed:
                msg_id, fields = claimed[0]
                print(f"[{consumer}] reclaimed {fields['leaf_id'][:8]}", flush=True)
                process_message(r, stream, consumer, limiter, msg_id, fields, reclaimed=True,
                                run_override=run, cache=cache)
                continue
            # 2) 새 메시지
            resp = r.xreadgroup(GROUP, consumer, {stream: ">"}, count=1, block=2000)
        except ResponseError as e:
            if "NOGROUP" not in str(e):
                raise
            continue  # 스트림이 방금 지워졌다: 위에서 run이 없어진 것으로 처리한다
        if resp:
            msg_id, fields = resp[0][1][0]
            process_message(r, stream, consumer, limiter, msg_id, fields, reclaimed=False,
                            run_override=run, cache=cache)
            continue
        # 3) 읽을 게 없음
        if args.exit_when_done and r.hlen(k(run, "results")) >= total:
            print(f"[{consumer}] all tasks done, exiting", flush=True)
            break


if __name__ == "__main__":
    main()
