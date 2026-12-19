"""자동 확장 검토 뒤 고친 워커 동작: 종료 신호, 사용 한도 중 모의 채점, 모의 채점의 빠른 되찾기.
(XAUTOCLAIM 커서 따라가기는 fakeredis가 count*10 훑기 제한을 흉내 내지 않아 여기서 시험하지 않는다.)"""
from __future__ import annotations

import collections
import signal
import time
from pathlib import Path

import pytest

fakeredis = pytest.importorskip("fakeredis")

from judge import backlog as bl, common, generate_tasks, worker  # noqa: E402


class _Limiter:
    def acquire(self, _tokens):
        return 0.0


def _leaves(prefix: str, n: int) -> list[dict]:
    return [{"id": f"{prefix}{i}", "requirements": f"req {prefix}{i}", "task_category": "Code Development",
             "preceding": []} for i in range(1, n + 1)]


def _paper(tmp_path: Path, name: str) -> tuple[Path, Path]:
    paper, sub = tmp_path / f"paper_{name}", tmp_path / f"sub_{name}"
    paper.mkdir()
    sub.mkdir()
    (paper / "paper.md").write_text(f"# Paper {name}\n", encoding="utf-8")
    return paper, sub


@pytest.fixture()
def r(monkeypatch):
    monkeypatch.setenv("MOCK_DELAY_SEC", "0")
    monkeypatch.setitem(worker.STOP, "requested", False)
    return fakeredis.FakeRedis(decode_responses=True)


def _step(r, consumer="w1"):
    return worker.multi_step(r, consumer, _Limiter(), collections.OrderedDict(), {}, block_ms=None)


def test_sigterm_finishes_the_current_item_then_the_loop_ends(r, tmp_path, monkeypatch):
    pa, sa = _paper(tmp_path, "A")
    generate_tasks.enqueue_run(r, "runA", pa, sa, _leaves("a", 3), global_queue=True, mock=True)
    real = worker.judge_leaf

    def judge_and_get_sigterm(*a, **kw):
        worker._request_stop(signal.SIGTERM, None)   # KEDA가 줄이는 중: 채점 도중 종료 신호가 온다
        return real(*a, **kw)

    monkeypatch.setattr(worker, "judge_leaf", judge_and_get_sigterm)
    worker.run_multi_loop(r, "w1", _Limiter())       # 신호를 받았으니 이 항목만 끝내고 돌아온다
    assert r.hlen(common.k("runA", "results")) == 1
    assert r.xpending(common.k("runA", "tasks"), common.GROUP)["pending"] == 0   # 끝낸 항목은 ACK했다


def test_while_paused_only_mock_runs_are_judged_and_counted(r, tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "PAUSE_POLL_SEC", 0)
    pa, sa = _paper(tmp_path, "A")
    pb, sb = _paper(tmp_path, "B")
    generate_tasks.enqueue_run(r, "real", pa, sa, _leaves("r", 4), global_queue=True, mock=False)
    generate_tasks.enqueue_run(r, "loadtest-x", pb, sb, _leaves("m", 2), global_queue=True, mock=True)
    common.pause_llm(r, time.time() + 600, "limit")

    out = bl.backlog(r)
    assert out["backlog"] == 2 and out["waiting_for_limit"] == 4   # 할 수 없는 일로 워커를 늘리지 않는다

    while _step(r):
        pass
    assert r.hlen(common.k("loadtest-x", "results")) == 2
    assert r.hlen(common.k("real", "results")) == 0


def test_mock_items_of_a_dead_worker_are_reclaimed_sooner(r, tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "CLAIM_IDLE_SEC", 900)
    monkeypatch.setattr(worker, "MOCK_CLAIM_IDLE_SEC", 0)
    pa, sa = _paper(tmp_path, "A")
    pb, sb = _paper(tmp_path, "B")
    s_real = generate_tasks.enqueue_run(r, "real", pa, sa, _leaves("r", 1), global_queue=True, mock=False)
    s_mock = generate_tasks.enqueue_run(r, "mock", pb, sb, _leaves("m", 1), global_queue=True, mock=True)
    for s in (s_real, s_mock):
        assert r.xreadgroup(common.GROUP, "dead", {s: ">"}, count=1)
    assert worker._reclaim_one(r, "w2", _Limiter(), collections.OrderedDict())
    assert r.hlen(common.k("mock", "results")) == 1
    assert r.hlen(common.k("real", "results")) == 0   # 실제 채점은 아직 다른 워커가 하는 중일 수 있다
    assert not worker._reclaim_one(r, "w2", _Limiter(), collections.OrderedDict())

