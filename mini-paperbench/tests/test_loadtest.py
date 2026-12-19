"""자동 확장 시연(web/loadtest.py, /admin/scaling 버튼)을 fakeredis와 실제 워커 코드로 확인한다."""
from __future__ import annotations

import collections

import pytest

fakeredis = pytest.importorskip("fakeredis")

from judge import backlog as bl, common, worker  # noqa: E402
from web import loadtest  # noqa: E402


class _Limiter:
    def acquire(self, _tokens):
        return 0.0


@pytest.fixture()
def r(monkeypatch, tmp_path):
    monkeypatch.setenv("MOCK_DELAY_SEC", "0")
    monkeypatch.setattr(loadtest, "_root", lambda: tmp_path / "loadtest")
    return fakeredis.FakeRedis(decode_responses=True)


def test_load_test_items_are_mock_judged_by_real_workers_and_leave_a_chart_event(r):
    run = loadtest.start(r, 7, "boss")
    assert run.startswith(loadtest.PREFIX) and loadtest.active_runs(r) == [run]
    assert bl.backlog(r)["backlog"] == 7
    assert r.hget(common.k(run, "meta"), "mock") == "1"   # LLM을 부르지 않는다
    assert [e["kind"] for e in loadtest.events(r)] == ["load"]

    cache, state = collections.OrderedDict(), {}
    while worker.multi_step(r, "w1", _Limiter(), cache, state, block_ms=None):
        pass
    assert bl.backlog(r)["backlog"] == 0
    assert r.hlen(common.k(run, "results")) == 7


def test_item_held_by_a_killed_worker_shows_as_stalled(r, monkeypatch):
    run = loadtest.start(r, 3, "boss")
    r.xreadgroup(common.GROUP, "dead", {common.k(run, "tasks"): ">"}, count=1)   # 가져가고 죽음
    st = loadtest.stuck(r)
    assert st["count"] == 1 and st["stalled"] == 0
    monkeypatch.setattr(loadtest, "STALLED_SEC", -1.0)
    assert loadtest.stuck(r)["stalled"] == 1


def test_stop_aborts_only_load_test_runs(r, tmp_path):
    run = loadtest.start(r, 5, "boss")
    r.rpush(common.ACTIVE_RUNS, "real-job")
    assert loadtest.stop(r, "boss") == 1
    assert r.exists(common.k(run, "aborted")) and not r.exists(common.k("real-job", "aborted"))
    assert bl.backlog(r)["per_run"][run] == 0


def test_item_count_is_limited(r):
    for bad in (0, loadtest.MAX_ITEMS + 1):
        with pytest.raises(ValueError):
            loadtest.start(r, bad, "boss")


def test_buttons_are_admin_only_and_redirect_back(temp_db, monkeypatch, r):
    from fastapi.testclient import TestClient

    from web import app as web_app, auth, k8s

    async def _noop():
        web_app._ready.set()

    killed = []
    monkeypatch.setattr(web_app, "_orchestrate", _noop)
    monkeypatch.setattr(web_app, "_cache_redis", lambda: r)
    monkeypatch.setattr(k8s, "kill_worker", lambda name="": killed.append(1) or "judge-worker-abc")
    auth.ensure_accounts()
    auth.create_user("boss", "test-pass-123", role="admin")
    auth.create_user("tester", "test-pass-123", role="user")
    origin = {"Origin": "http://testserver"}

    with TestClient(web_app.app, base_url="http://testserver") as client:
        web_app._ready.set()
        client.post("/login", data={"username": "tester", "password": "test-pass-123"}, headers=origin,
                    follow_redirects=False)
        assert client.post("/admin/scaling/load", data={"n": "5"}, headers=origin).status_code == 403
        assert client.post("/admin/scaling/kill", headers=origin).status_code == 403
        assert not killed and not loadtest.active_runs(r)
        client.post("/logout", headers=origin, follow_redirects=False)
        client.cookies.clear()

        client.post("/login", data={"username": "boss", "password": "test-pass-123"}, headers=origin,
                    follow_redirects=False)
        res = client.post("/admin/scaling/load", data={"n": "5"}, headers=origin, follow_redirects=False)
        assert res.status_code == 303 and res.headers["location"] == "/admin/scaling?ok=load&n=5"
        assert len(loadtest.active_runs(r)) == 1
        assert client.post("/admin/scaling/load", data={"n": "5000"}, headers=origin).status_code == 400

        res = client.post("/admin/scaling/kill", headers=origin, follow_redirects=False)
        assert res.status_code == 303 and killed == [1]
        assert "judge-worker-abc" in client.get(res.headers["location"]).text

        d = client.get("/api/queue/scaling").json()
        assert [e["kind"] for e in d["events"]] == ["load", "kill"]
        assert d["stuck"]["count"] == 0 and len(d["loadtest_runs"]) == 1

        res = client.post("/admin/scaling/stop", headers=origin, follow_redirects=False)
        assert res.status_code == 303 and not r.exists(common.k("nope", "aborted"))
        assert client.get("/api/queue/scaling").json()["queue"]["backlog"] == 0


def test_kill_worker_deletes_only_a_running_judge_worker_pod_at_once(monkeypatch):
    from types import SimpleNamespace as NS

    from web import k8s

    calls = {}

    def pod(name, phase="Running", deleting=None):
        return NS(metadata=NS(name=name, deletion_timestamp=deleting), status=NS(phase=phase))

    class Core:
        def list_namespaced_pod(self, ns, label_selector="", **_kw):
            calls["selector"] = label_selector
            return NS(items=[pod("w-old", deleting="now"), pod("w-pending", phase="Pending"), pod("w-run")])

        def delete_namespaced_pod(self, name, ns, grace_period_seconds=None, **_kw):
            calls["deleted"] = (name, grace_period_seconds)

    monkeypatch.setattr(k8s, "_api", lambda: (None, Core(), None))
    assert k8s.kill_worker() == "w-run"
    assert calls == {"selector": "app=judge-worker", "deleted": ("w-run", 0)}
    with pytest.raises(LookupError):
        k8s.kill_worker("someone-else")
