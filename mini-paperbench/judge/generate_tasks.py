"""루브릭을 읽어 리프마다 메시지 1개를 Redis Stream에 넣고, 전체 작업 수를 기록한다.

사용: python -m judge.generate_tasks --run r1 [--limit 20] [--category "Code Development"] [--category ...]
"""
import argparse
import json
import os
import time
from pathlib import Path

from redis.exceptions import ResponseError

from judge.common import ACTIVE_RUNS, GROUP, RUN_TTL_SEC, connect, k
from judge.rubric import load_leaves

# 실험 격자 칸을 한 메시지(= judge 호출 1회)에 몇 개까지 묶는가. 1이면 묶지 않는다(칸마다 따로 채점)
JUDGE_GROUP_MAX = int(os.environ.get("JUDGE_GROUP_MAX", "12"))


def batch_leaves(leaves: list[dict], group_max: int | None = None) -> list[list[dict]]:
    """리프를 메시지 단위로 나눈다. 같은 실험 격자(group)에 연달아 있는 리프는 group_max개씩 묶고 나머지는 하나씩."""
    group_max = JUDGE_GROUP_MAX if group_max is None else group_max
    out: list[list[dict]] = []
    for leaf in leaves:
        g = leaf.get("group")
        prev = out[-1] if out else None
        if g and group_max > 1 and prev and prev[0].get("group") == g and len(prev) < group_max:
            prev.append(leaf)
        else:
            out.append([leaf])
    return out


def enqueue_run(r, run: str, paper_dir: Path, submission_dir: Path, leaves: list[dict],
                *, global_queue: bool = False, mock: bool = False, quick: bool = False) -> str:
    if r.exists(k(run, "total")):
        raise SystemExit(f"run '{run}' already exists; use a new --run name")
    if r.exists(k(run, "aborted")):
        # 이 Job이 뜨는 사이에 작업이 취소됐다. 넣지 않는다(넣으면 아무도 정리하지 않는 키가 남는다).
        print(f"run '{run}' was cancelled before its tasks were created; nothing enqueued")
        return ""
    # 항목은 항상 run별 스트림에 넣는다. multi-run 워커는 ACTIVE_RUNS 목록의 run을 돌아가며 한 항목씩
    # 가져가므로, 먼저 들어온 큰 작업이 끝날 때까지 뒤 작업이 기다리지 않는다.
    stream = k(run, "tasks")
    try:
        r.xgroup_create(stream, GROUP, id="0", mkstream=True)
    except ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise
    target = r.pipeline(transaction=True) if hasattr(r, "pipeline") else r
    target.hset(k(run, "meta"), mapping={
        "paper_dir": str(Path(paper_dir).resolve()),
        "submission_dir": str(Path(submission_dir).resolve()),
        "mock": "1" if mock else "0",
        "quick": "1" if quick else "0",
        "created_at": time.time(),
    })
    target.set(k(run, "total"), len(leaves))  # 결과는 묶음이어도 리프마다 하나씩 남는다
    for batch in batch_leaves(leaves):
        leaf = batch[0]
        fields = {"leaf_id": leaf["id"], "leaf": json.dumps(leaf)}
        if len(batch) > 1:
            fields["group"] = json.dumps(batch)
        if global_queue:
            fields["run"] = run
        target.xadd(stream, fields)
    if global_queue:
        target.rpush(ACTIVE_RUNS, run)  # 항목과 total을 넣은 뒤에 목록에 올린다(빈 run으로 보고 지우지 않게)
    if RUN_TTL_SEC > 0:
        # 처음부터 만료 시간을 둔다. 작업이 끝나면 orchestrator가 끝난 시각부터 다시 잰다(expire_run).
        # 취소와 겹쳐 아무도 expire_run을 부르지 않아도 키가 영원히 남지 않는다.
        for name in ("tasks", "meta", "total"):
            target.expire(k(run, name), RUN_TTL_SEC)
    if target is not r:
        target.execute()
    return stream


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--paper-dir", default="data/papers/semantic-self-consistency")
    ap.add_argument("--submission-dir", default="data/judge_eval/semantic-self-consistency/0/submission")
    ap.add_argument("--limit", type=int, default=None, help="앞에서부터 N개 리프만")
    ap.add_argument("--category", action="append", default=None, help="여러 번 줄 수 있다")
    ap.add_argument("--global-queue", action="store_true", help="multi-run 워커가 돌아가며 처리하는 run 목록(pb:global:runs)에 올린다")
    ap.add_argument("--mock", action="store_true", help="이 run만 모의 채점(MOCK_JUDGE)으로 표시한다")
    ap.add_argument("--quick", action="store_true", help="GPU 실행이 QUICK=1 모드로 돌았음을 judge에 알린다")
    args = ap.parse_args()

    r = connect()
    leaves = load_leaves(Path(args.paper_dir) / "rubric.json")
    if args.category:
        leaves = [l for l in leaves if l["task_category"] in args.category]
    leaves = leaves[: args.limit]
    stream = enqueue_run(r, args.run, Path(args.paper_dir), Path(args.submission_dir), leaves,
                         global_queue=args.global_queue, mock=args.mock, quick=args.quick)
    print(f"run={args.run} tasks={len(leaves)} stream={stream}")


if __name__ == "__main__":
    main()
