"""자동 확장 시연용 부하 시험(관리자 화면 /admin/scaling).

- start: 모의 채점(LLM을 부르지 않음) 항목 n개를 새 run으로 큐에 넣는다. Claude 한도와 비용을 쓰지 않는다.
  워커는 항목마다 MOCK_DELAY_SEC(기본 3초) 기다린 뒤 무작위 판정을 낸다.
- stop: 아직 남은 시험 run을 중단한다. 워커는 중단된 run의 항목을 채점하지 않고 버린다.
- stuck: 워커가 가져갔지만 아직 끝내지 않은 항목. 워커를 갑자기 죽이면 그 워커가 들고 있던 항목이 여기 남고,
  MOCK_CLAIM_IDLE_SEC(기본 30초)가 지나면 다른 워커가 가져간다(XAUTOCLAIM). 실제 채점은 CLAIM_IDLE_SEC(k8s 900초).
- 시험과 워커 종료는 events 목록에 남겨 그래프에 세로선으로 표시한다.

시험 run의 키는 다른 run처럼 RUN_TTL_SEC 뒤 저절로 지워진다. 작업 기록(DB)에는 남지 않는다.
"""
from __future__ import annotations

import json
import secrets
import shutil
import time
from pathlib import Path

from judge.common import ACTIVE_RUNS, CLAIM_IDLE_SEC, GROUP, MOCK_CLAIM_IDLE_SEC, k

# 시험 run은 모의 채점이라 죽은 워커의 항목을 이 시간 뒤 되찾는다(judge/worker.py claim_idle_sec)
RECLAIM_AFTER_SEC = min(MOCK_CLAIM_IDLE_SEC, CLAIM_IDLE_SEC)
from judge.generate_tasks import enqueue_run

PREFIX = "loadtest-"
EVENTS = "pb:loadtest:events"
MAX_ITEMS = 1000
KEEP_EVENTS = 50
CATEGORIES = ("Code Development", "Code Execution", "Result Analysis")


def _root() -> Path:
    from web import store
    return Path(store.DATA) / "loadtest"


def add_event(r, kind: str, text: str) -> None:
    r.lpush(EVENTS, json.dumps({"t": time.time(), "kind": kind, "text": text}, ensure_ascii=False))
    r.ltrim(EVENTS, 0, KEEP_EVENTS - 1)


def events(r) -> list[dict]:
    out = []
    for raw in r.lrange(EVENTS, 0, KEEP_EVENTS - 1):
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return list(reversed(out))   # 오래된 것부터


def active_runs(r) -> list[str]:
    """아직 끝나지 않은 시험 run(중단됐거나 결과가 다 모인 run은 뺀다)."""
    out = []
    for run in dict.fromkeys(r.lrange(ACTIVE_RUNS, 0, -1)):
        total = r.get(k(run, "total"))
        if not run.startswith(PREFIX) or total is None or r.exists(k(run, "aborted")):
            continue
        if r.hlen(k(run, "results")) < int(total):
            out.append(run)
    return out


def start(r, n: int, by: str) -> str:
    """모의 채점 항목 n개를 넣고 run 이름을 돌려준다."""
    if not 1 <= n <= MAX_ITEMS:
        raise ValueError(f"항목 수는 1에서 {MAX_ITEMS} 사이여야 합니다")
    run = f"{PREFIX}{time.strftime('%m%d-%H%M%S')}-{secrets.token_hex(2)}"   # 같은 초에 두 번 눌러도 이름이 겹치지 않게
    base = _root() / run
    paper, sub = base / "paper", base / "submission"
    paper.mkdir(parents=True, exist_ok=True)
    sub.mkdir(parents=True, exist_ok=True)
    # 워커는 모의 채점이어도 run의 paper.md를 먼저 읽는다(공유 볼륨 /app/data).
    (paper / "paper.md").write_text("# Load test\n\n자동 확장 시연용 가짜 논문입니다. 모의 채점만 합니다.\n", encoding="utf-8")
    (sub / "README.md").write_text("load test\n", encoding="utf-8")
    leaves = [{"id": f"lt{i}", "requirements": f"load test item {i}", "task_category": CATEGORIES[i % 3],
               "preceding": []} for i in range(1, n + 1)]
    enqueue_run(r, run, paper, sub, leaves, global_queue=True, mock=True)
    add_event(r, "load", f"테스트 작업 {n}개")
    _cleanup_dirs(r)
    return run


def stop(r, by: str) -> int:
    runs = active_runs(r)
    for run in runs:
        r.set(k(run, "aborted"), f"load test stopped by {by}", nx=True)
    if runs:
        add_event(r, "stop", "테스트 중단")
    return len(runs)


STALLED_SEC = 30.0   # 모의 채점은 3초면 끝난다. 이보다 오래 ACK가 없으면 워커가 죽었을 가능성이 크다


def stuck(r) -> dict:
    """가져갔지만 아직 ACK하지 않은 항목 수, 그중 STALLED_SEC 넘게 멈춘 항목 수, 가장 오래 멈춘 시간(초).
    실제 LLM 채점은 몇 분 걸릴 수 있으니 stalled는 부하 시험(모의 채점)에서만 뜻이 있다."""
    count, stalled, oldest = 0, 0, 0.0
    for run in dict.fromkeys(r.lrange(ACTIVE_RUNS, 0, -1)):
        try:
            rows = r.xpending_range(k(run, "tasks"), GROUP, min="-", max="+", count=200)
        except Exception:
            continue
        for row in rows:
            idle = float(row.get("time_since_delivered") or 0) / 1000
            count += 1
            stalled += idle > STALLED_SEC
            oldest = max(oldest, idle)
    return {"count": count, "stalled": stalled, "oldest_sec": round(oldest, 1), "claim_after_sec": RECLAIM_AFTER_SEC}


def _cleanup_dirs(r) -> None:
    """키가 이미 만료된 지난 시험 run의 폴더를 지운다."""
    root = _root()
    if not root.is_dir():
        return
    for d in root.iterdir():
        if d.is_dir() and d.name.startswith(PREFIX) and not r.exists(k(d.name, "meta")):
            shutil.rmtree(d, ignore_errors=True)
