"""자동 장애 실험(web/chaos.py, /admin/chaos)을 fakeredis와 실제 워커 코드로 확인한다."""
from __future__ import annotations

import collections
import json
import time

import pytest

fakeredis = pytest.importorskip("fakeredis")

from judge import common, worker  # noqa: E402
from web import chaos, loadtest  # noqa: E402


class _Limiter:
    def acquire(self, _tokens):
        return 0.0


@pytest.fixture()
def r(monkeypatch, tmp_path):
    monkeypatch.setenv("MOCK_DELAY_SEC", "0")
    monkeypatch.setattr(loadtest, "_root", lambda: tmp_path / "loadtest")
    monkeypatch.setitem(worker.STOP, "requested", False)
    return fakeredis.FakeRedis(decode_responses=True)


def _drain(r, consumer):
    cache, state = collections.OrderedDict(), {}
    while worker.multi_step(r, consumer, _Limiter(), cache, state, block_ms=None):
        pass


def _hold_one(r, run, consumer):
    """워커 consumer가 항목 하나를 가져가 채점을 시작한 상태(ACK 전)를 만든다."""
    stream = common.k(run, "tasks")
    resp = r.xreadgroup(common.GROUP, consumer, {stream: ">"}, count=1)
    leaf_id = resp[0][1][0][1]["leaf_id"]
    r.rpush(common.k(run, "events"), json.dumps({"leaf_id": leaf_id, "worker": consumer, "event": "start", "t": time.time()}))
    return leaf_id


def test_killed_worker_loses_nothing_and_the_report_measures_recovery(r, monkeypatch):
    monkeypatch.setattr(worker, "MOCK_CLAIM_IDLE_SEC", 0)
    exp = chaos.start(r, 12, kills=1, first_sec=1, every_sec=10, by="boss")
    assert exp["plan"] == [1] and chaos.current(r)["id"] == exp["id"]
    held = _hold_one(r, exp["run"], "judge-worker-aaa-7")       # 이 Pod가 일을 들고 있다가 죽는다
    workers = lambda: {"ready": 3, "want": 3}

    t0 = exp["started_at"]
    chaos.tick(r, lambda _t="": "judge-worker-aaa", workers, now=t0 + 0.5)    # 아직 죽일 시각이 아니다
    assert chaos.current(r)["kills"] == []
    cur = chaos.current(r)
    cur["started_at"] -= 2                    # 시작한 지 2초 지난 것으로: 종료 요청을 실제 지금 시각으로 남긴다
    chaos.save(r, cur)
    chaos.tick(r, lambda _t="": "judge-worker-aaa", workers)    # 재처리 완료 시각은 이 종료 요청보다 뒤가 된다
    assert [kl["pod"] for kl in chaos.current(r)["kills"]] == ["judge-worker-aaa"]

    _drain(r, "judge-worker-bbb-9")                                  # 살아 있는 워커가 나머지와 주인 잃은 일을 끝낸다
    out = chaos.tick(r, lambda _t="": "x", workers)
    assert out["status"] == "finished" and chaos.current(r) is None

    s = out["report"]["summary"]
    assert s["total"] == 12 and s["done"] == 12 and s["lost"] == 0 and s["errors"] == 0
    assert s["kills"] == 1 and s["orphans"] == 1 and s["unrecovered"] == 0
    assert s["duplicates"] == 1           # 죽은 워커가 하던 항목 하나만 다시 채점했다
    assert s["passed"] is True and s["recovery_max_sec"] is not None and s["recovery_max_sec"] >= 0
    assert s["handed_over"] == 1 and s["self_finished"] == 0
    kill = out["report"]["kills"][0]
    assert kill["items"][0]["leaf_id"] == held and kill["items"][0]["by"] == "judge-worker-bbb"
    assert kill["items"][0]["self_finished"] is False
    assert sum(out["report"]["completions"]) == 12
    assert [e["kind"] for e in loadtest.events(r)] == ["load", "chaos", "kill", "chaos"]
    assert chaos.recent(r)[0]["summary"]["passed"] is True


def test_unfinished_items_are_reported_as_lost_after_timeout(r, monkeypatch):
    monkeypatch.setattr(chaos, "MAX_SEC", 5)
    exp = chaos.start(r, 4, kills=0, first_sec=1, every_sec=1, by="boss")
    _hold_one(r, exp["run"], "judge-worker-aaa-7")   # 아무도 되찾지 않는다
    out = chaos.tick(r, lambda _t="": "x", lambda: {"ready": 1, "want": 1}, now=exp["started_at"] + 10)
    s = out["report"]["summary"]
    assert out["status"] == "timeout" and s["lost"] == 4 and s["passed"] is False
    assert r.exists(common.k(exp["run"], "aborted"))   # 남은 가짜 일은 버린다


def test_only_one_experiment_at_a_time_and_limits(r):
    chaos.start(r, 3, kills=1, first_sec=5, every_sec=5, by="boss")
    with pytest.raises(ValueError):
        chaos.start(r, 3, kills=1, first_sec=5, every_sec=5, by="boss")
    chaos.stop(r, "boss")
    assert chaos.current(r) is None and chaos.recent(r)[0]["status"] == "stopped"
    with pytest.raises(ValueError):
        chaos.start(r, 3, kills=chaos.MAX_KILLS + 1, first_sec=5, every_sec=5, by="boss")
    with pytest.raises(ValueError):
        chaos.start(r, 0, kills=1, first_sec=5, every_sec=5, by="boss")


def test_a_failed_kill_is_recorded_and_the_experiment_goes_on(r):
    exp = chaos.start(r, 2, kills=1, first_sec=1, every_sec=1, by="boss")

    def no_pod(_t=""):
        raise LookupError("지울 수 있는 judge 워커 Pod가 없습니다")

    out = chaos.tick(r, no_pod, lambda: {"ready": 0, "want": 0}, now=exp["started_at"] + 2)
    assert out["status"] == "running" and out["kills"][0]["pod"] is None and "Pod" in out["kills"][0]["error"]


def test_chaos_pages_are_admin_only(temp_db, monkeypatch, r):
    from fastapi.testclient import TestClient

    from web import app as web_app, auth

    async def _noop():
        web_app._ready.set()

    monkeypatch.setattr(web_app, "_orchestrate", _noop)
    monkeypatch.setattr(web_app, "_cache_redis", lambda: r)
    auth.ensure_accounts()
    auth.create_user("boss", "test-pass-123", role="admin")
    auth.create_user("tester", "test-pass-123", role="user")
    origin = {"Origin": "http://testserver"}

    with TestClient(web_app.app, base_url="http://testserver") as client:
        web_app._ready.set()
        client.post("/login", data={"username": "tester", "password": "test-pass-123"}, headers=origin,
                    follow_redirects=False)
        assert client.post("/admin/chaos/start", data={"n": "5"}, headers=origin).status_code == 403
        assert client.get("/admin/chaos").status_code == 403
        assert chaos.current(r) is None
        client.post("/logout", headers=origin, follow_redirects=False)
        client.cookies.clear()

        client.post("/login", data={"username": "boss", "password": "test-pass-123"}, headers=origin,
                    follow_redirects=False)
        res = client.post("/admin/chaos/start", data={"n": "5", "kills": "1", "first_sec": "300", "every_sec": "10"},
                          headers=origin, follow_redirects=False)
        exp = chaos.current(r)
        assert res.status_code == 303 and res.headers["location"] == f"/admin/chaos?exp={exp['id']}"
        page = client.get(res.headers["location"]).text
        assert exp["id"] in page and "테스트 중단" in page
        d = client.get(f"/api/chaos/{exp['id']}").json()
        assert d["status"] == "running" and d["report"]["summary"]["total"] == 5

        res = client.post("/admin/chaos/start", data={"n": "5"}, headers=origin, follow_redirects=False)
        assert "error=" in res.headers["location"]          # 한 번에 하나만
        client.post("/admin/chaos/stop", headers=origin, follow_redirects=False)
        assert chaos.current(r) is None
        assert client.get("/api/chaos/nope").status_code == 404


def test_the_kill_targets_the_worker_that_just_took_an_item(r):
    exp = chaos.start(r, 6, kills=1, first_sec=1, every_sec=1, by="boss")
    _hold_one(r, exp["run"], "judge-worker-old-1")
    _hold_one(r, exp["run"], "judge-worker-new-2")    # 가장 최근에 가져갔다
    asked = []
    out = chaos.tick(r, lambda t="": asked.append(t) or (t or "judge-worker-any"), lambda: {"ready": 2, "want": 2},
                     now=exp["started_at"] + 2)
    assert asked == ["judge-worker-new"] and out["kills"][0]["pod"] == "judge-worker-new"


def test_the_kill_falls_back_to_any_worker_if_the_busy_pod_is_gone(r):
    exp = chaos.start(r, 3, kills=1, first_sec=1, every_sec=1, by="boss")
    _hold_one(r, exp["run"], "judge-worker-gone-1")

    def kill(t=""):
        if t:
            raise LookupError("없음")
        return "judge-worker-any"

    out = chaos.tick(r, kill, lambda: {"ready": 1, "want": 1}, now=exp["started_at"] + 2)
    assert out["kills"][0]["pod"] == "judge-worker-any"


def test_an_item_the_dying_pod_finished_itself_is_not_counted_as_a_handover(r):
    exp = chaos.start(r, 1, kills=1, first_sec=1, every_sec=1, by="boss")
    leaf = _hold_one(r, exp["run"], "judge-worker-aaa-7")
    chaos.tick(r, lambda t="": "judge-worker-aaa", lambda: {"ready": 1, "want": 1}, now=time.time() + 1.5)
    kt = chaos.load(r, exp["id"])["kills"][0]["t"]
    # 지우는 요청 뒤 컨테이너가 멈추기 전에 그 워커가 결과를 남겼다
    r.hset(common.k(exp["run"], "results"), leaf, json.dumps({"worker": "judge-worker-aaa-7", "finished_at": kt + 0.4}))
    s = chaos.report(r, chaos.load(r, exp["id"]) | {"status": "finished"})
    kill = s["kills"][0]
    assert kill["orphans"] == 1 and kill["recovered"] == 1 and kill["handed_over"] == 0 and kill["self_finished"] == 1
    assert kill["recovery_max_sec"] is None and s["summary"]["recovery_max_sec"] is None
    assert s["summary"]["unrecovered"] == 0 and s["summary"]["lost"] == 0


def test_an_item_another_pod_finished_before_the_kill_is_not_an_orphan(r):
    exp = chaos.start(r, 1, kills=1, first_sec=1, every_sec=1, by="boss")
    leaf = _hold_one(r, exp["run"], "judge-worker-aaa-7")
    r.hset(common.k(exp["run"], "results"), leaf, json.dumps({"worker": "judge-worker-bbb-1", "finished_at": time.time()}))
    chaos.tick(r, lambda t="": "judge-worker-aaa", lambda: {"ready": 1, "want": 1}, now=time.time() + 1.5)
    kill = chaos.report(r, chaos.load(r, exp["id"]) | {"status": "finished"})["kills"][0]
    assert kill["orphans"] == 0 and kill["handed_over"] == 0 and kill["recovery_max_sec"] is None


def test_a_result_without_a_worker_is_not_counted_as_a_handover(r):
    exp = chaos.start(r, 1, kills=1, first_sec=1, every_sec=1, by="boss")
    leaf = _hold_one(r, exp["run"], "judge-worker-aaa-7")
    chaos.tick(r, lambda t="": "judge-worker-aaa", lambda: {"ready": 1, "want": 1}, now=time.time() + 1.5)
    kt = chaos.load(r, exp["id"])["kills"][0]["t"]
    r.hset(common.k(exp["run"], "results"), leaf, json.dumps({"finished_at": kt + 40}))
    kill = chaos.report(r, chaos.load(r, exp["id"]) | {"status": "finished"})["kills"][0]
    assert kill["orphans"] == 1 and kill["recovered"] == 1
    assert kill["handed_over"] == 0 and kill["self_finished"] == 0 and kill["recovery_max_sec"] is None
