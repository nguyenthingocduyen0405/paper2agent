"""채점 큐에 남은 일(judge/backlog.py)과 KEDA가 읽는 API(/api/queue/backlog)를 실제 Redis 명령(fakeredis)으로 확인한다."""
from __future__ import annotations

import collections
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
    return fakeredis.FakeRedis(decode_responses=True)


def test_empty_queue_has_no_backlog(r):
    out = bl.backlog(r)
    assert out["backlog"] == 0 and out["runs"] == 0 and out["paused_until"] is None


def test_backlog_counts_every_waiting_item_across_runs_and_goes_down_as_workers_finish(r, tmp_path):
    pa, sa = _paper(tmp_path, "A")
    pb, sb = _paper(tmp_path, "B")
    generate_tasks.enqueue_run(r, "runA", pa, sa, _leaves("a", 5), global_queue=True, mock=True)
    generate_tasks.enqueue_run(r, "runB", pb, sb, _leaves("b", 3), global_queue=True, mock=True)
    out = bl.backlog(r)
    assert out["backlog"] == 8 and out["per_run"] == {"runA": 5, "runB": 3}

    # 워커가 한 항목을 채점하면 하나 줄어든다
    cache, state = collections.OrderedDict(), {}
    assert worker.multi_step(r, "w1", _Limiter(), cache, state, block_ms=None)
    assert bl.backlog(r)["backlog"] == 7

    while worker.multi_step(r, "w1", _Limiter(), cache, state, block_ms=None):
        pass
    assert bl.backlog(r)["backlog"] == 0


def test_items_held_by_a_dead_worker_still_count(r, tmp_path):
    """가져갔지만 ACK하지 않은 항목(죽은 워커)은 끝난 것이 아니다. 다른 워커가 되찾아야 하므로 센다."""
    pa, sa = _paper(tmp_path, "A")
    generate_tasks.enqueue_run(r, "runA", pa, sa, _leaves("a", 3), global_queue=True, mock=True)
    r.xreadgroup(common.GROUP, "dead", {common.k("runA", "tasks"): ">"}, count=2)   # 가져가고 죽음
    out = bl.backlog(r)
    assert out["backlog"] == 3


def test_aborted_run_is_not_counted(r, tmp_path):
    pa, sa = _paper(tmp_path, "A")
    generate_tasks.enqueue_run(r, "runA", pa, sa, _leaves("a", 4), global_queue=True, mock=True)
    r.set(common.k("runA", "aborted"), "user")
    assert bl.backlog(r)["backlog"] == 0


def test_run_without_stream_falls_back_to_total_minus_results(r):
    r.rpush(common.ACTIVE_RUNS, "old")
    r.set(common.k("old", "total"), 10)
    r.hset(common.k("old", "results"), mapping={"x1": "{}", "x2": "{}"})
    assert bl.backlog(r)["per_run"] == {"old": 8}


def test_pause_is_reported(r):
    common.pause_llm(r, time.time() + 600, "limit")
    assert bl.backlog(r)["paused_until"] is not None


def test_backlog_api_is_for_admin_and_service_token_only(temp_db, monkeypatch, r):
    from fastapi.testclient import TestClient

    from web import app as web_app, auth

    async def _noop():
        web_app._ready.set()

    monkeypatch.setattr(web_app, "_orchestrate", _noop)
    monkeypatch.setattr(web_app, "_cache_redis", lambda: r)
    monkeypatch.setenv("SERVICE_TOKEN", "keda-test-token")
    auth.ensure_accounts()
    auth.create_user("tester", "test-pass-123", role="user")
    r.rpush(common.ACTIVE_RUNS, "old")
    r.set(common.k("old", "total"), 4)

    with TestClient(web_app.app, base_url="http://testserver") as client:
        web_app._ready.set()
        assert client.get("/api/queue/backlog").status_code == 401
        assert client.get("/api/queue/backlog", headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = client.get("/api/queue/backlog", headers={"Authorization": "Bearer keda-test-token"})
        assert ok.status_code == 200 and ok.json()["backlog"] == 4

        client.post("/login", data={"username": "tester", "password": "test-pass-123"},
                    headers={"Origin": "http://testserver"}, follow_redirects=False)
        assert client.get("/api/queue/backlog").status_code == 403


def test_scaling_dashboard_shows_queue_even_when_kubernetes_cannot_be_read(temp_db, monkeypatch, r):
    from fastapi.testclient import TestClient

    from web import app as web_app, auth, k8s

    async def _noop():
        web_app._ready.set()

    def _no_cluster():
        raise RuntimeError("not in a cluster")

    monkeypatch.setattr(web_app, "_orchestrate", _noop)
    monkeypatch.setattr(web_app, "_cache_redis", lambda: r)
    monkeypatch.setattr(k8s, "worker_replicas", lambda: {"want": 3, "ready": 2})
    monkeypatch.setattr(k8s, "worker_pods", _no_cluster)
    monkeypatch.setattr(k8s, "keda_scaling", lambda: {"enabled": True, "min": 1, "max": 8, "target": 4.0,
                                                      "desired": 3, "current": 2})
    auth.ensure_accounts()
    auth.create_user("boss", "test-pass-123", role="admin")
    auth.create_user("tester", "test-pass-123", role="user")
    r.rpush(common.ACTIVE_RUNS, "old")
    r.set(common.k("old", "total"), 5)

    with TestClient(web_app.app, base_url="http://testserver") as client:
        web_app._ready.set()
        assert client.get("/api/queue/scaling").status_code == 401
        client.post("/login", data={"username": "tester", "password": "test-pass-123"},
                    headers={"Origin": "http://testserver"}, follow_redirects=False)
        assert client.get("/api/queue/scaling").status_code == 403
        client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        client.cookies.clear()

        client.post("/login", data={"username": "boss", "password": "test-pass-123"},
                    headers={"Origin": "http://testserver"}, follow_redirects=False)
        d = client.get("/api/queue/scaling").json()
        assert d["queue"]["backlog"] == 5
        assert d["workers"] == {"want": 3, "ready": 2}
        assert d["keda"]["desired"] == 3
        assert "error" in d["pods"]  # 한 칸이 실패해도 나머지는 보인다
        page = client.get("/admin/scaling")
        assert page.status_code == 200 and "/api/queue/scaling" in page.text and "자동 확장" in page.text
