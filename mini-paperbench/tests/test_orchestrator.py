from __future__ import annotations

from web import orchestrator


def test_wants_repair_conditions():
    base = {"id": "j1", "mock": False, "skip_agent": False}
    assert orchestrator._wants_repair(base, {"passed": 3, "judged": 5, "errors": 0})
    assert not orchestrator._wants_repair(base, {"passed": 5, "judged": 5, "errors": 0})
    assert not orchestrator._wants_repair({**base, "mock": True}, {"passed": 1, "judged": 5, "errors": 0})
    assert not orchestrator._wants_repair({**base, "skip_agent": True}, {"passed": 1, "judged": 5, "errors": 0})
    assert not orchestrator._wants_repair({**base, "repair": {"before": {}}}, {"passed": 1, "judged": 5, "errors": 0})


def test_finish_and_fail_expire_redis_runs(monkeypatch):
    expired_runs: list[str] = []
    monkeypatch.setattr(orchestrator, "_expire_run", lambda run: expired_runs.append(run) if run else None)

    job = {"id": "j1", "stage": "analyze", "status": "running", "judge_run": "j1r1",
           "repair": {"first_run": "j1"}, "events": []}
    orchestrator._finish(job, {"passed": 4, "judged": 4, "errors": 0})
    assert job["status"] == "done" and job["stage"] == "done"
    assert expired_runs == ["j1r1", "j1"]

    expired_runs.clear()
    job2 = {"id": "j2", "stage": "judge", "status": "running", "judge_run": "j2", "events": []}
    orchestrator._fail(job2, "실패", "HTTP 429 rate limit exceeded")
    assert job2["status"] == "failed"
    assert "한도" in job2["error"]
    assert expired_runs == ["j2"]


def test_step_queued_skip_agent_moves_to_judge_wait():
    job = {"id": "j3", "stage": "queued", "status": "running", "skip_agent": True, "events": []}
    orchestrator.step(job, {"prepare": 0, "agent": 0, "judge": 0, "gpu": 0})
    assert job["stage"] == "judge_wait"
    assert job["events"]


def test_step_judge_wait_multi_run_allows_parallel_without_worker_reassign(monkeypatch):
    created = []
    reassigned = []
    monkeypatch.setattr(orchestrator, "MULTI_RUN_JUDGE", True)
    monkeypatch.setattr(orchestrator, "MAX_JUDGE_JOBS", 4)
    monkeypatch.setattr(orchestrator.k8s, "create_job", lambda tpl, name, args: created.append((tpl, name, args)))
    monkeypatch.setattr(orchestrator.k8s, "assign_workers", lambda *a, **kw: reassigned.append(a))

    busy = {"prepare": 0, "agent": 0, "judge": 2, "gpu": 0}
    job = {
        "id": "j4", "stage": "judge_wait", "status": "running",
        "judge_run": "j4", "paper_dir": "/data/p", "submission_dir": "/data/s",
        "mock": True, "events": [],
    }
    orchestrator.step(job, busy)
    assert job["stage"] == "judge" and job["judge_step"] == "gen"
    assert busy["judge"] == 3
    assert "--global-queue" in created[0][2] and "--mock" in created[0][2]
    assert reassigned == []


def test_cancel_marks_run_aborted_at_once_and_is_not_reported_as_llm_failure(monkeypatch):
    fakeredis = __import__("pytest").importorskip("fakeredis")
    from judge.common import k
    from web import admin

    r = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(orchestrator, "_redis", r)
    monkeypatch.setattr(orchestrator, "MULTI_RUN_JUDGE", True)
    patched = {}
    monkeypatch.setattr(admin.store, "patch", lambda job_id, **kw: patched.update(kw))

    job = {"id": "j5", "stage": "judge", "judge_step": "scoring", "status": "running",
           "judge_run": "j5", "events": []}
    r.set(k("j5", "total"), 10)
    assert admin.request_cancel(job, "admin") == ""
    assert patched == {"cancel_requested": "admin"}
    assert r.get(k("j5", "aborted")) == "cancelled by admin"  # 워커는 다음 차례를 기다리지 않고 바로 멈춘다

    # 취소 요청을 아직 읽지 못한 차례: 실패로 끝내지 않고 취소 처리를 기다린다
    orchestrator.step(job, {"prepare": 0, "agent": 0, "judge": 1, "gpu": 0})
    assert job["status"] == "running" and "error" not in job

    # Claude 한도 등 진짜 중단은 그대로 실패로 처리한다
    r.set(k("j5", "aborted"), "RateLimitError: subscription rate limit")
    monkeypatch.setattr(orchestrator, "_expire_run", lambda run: None)
    orchestrator.step(job, {"prepare": 0, "agent": 0, "judge": 1, "gpu": 0})
    assert job["status"] == "failed"


def test_failed_judge_stops_remaining_items_but_keeps_an_earlier_reason(monkeypatch):
    fakeredis = __import__("pytest").importorskip("fakeredis")
    from judge.common import k

    r = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(orchestrator, "_redis", r)
    monkeypatch.setattr(orchestrator, "MULTI_RUN_JUDGE", True)
    monkeypatch.setattr(orchestrator, "_expire_run", lambda run: None)

    job = {"id": "j6", "stage": "judge", "status": "running", "judge_run": "j6", "events": []}
    orchestrator._fail(job, "작업을 진행하다 같은 오류가 계속 났습니다", "boom")
    assert r.get(k("j6", "aborted")).startswith("failed:")  # 워커가 남은 항목을 버린다

    r.set(k("j7", "aborted"), "stalled")
    job7 = {"id": "j7", "stage": "judge", "status": "running", "judge_run": "j7", "events": []}
    orchestrator._fail(job7, "멈춤")
    assert r.get(k("j7", "aborted")) == "stalled"

    job8 = {"id": "j8", "stage": "agent", "status": "running", "judge_run": "j8", "events": []}
    orchestrator._fail(job8, "코드 작성 실패")
    assert r.get(k("j8", "aborted")) is None  # 검증 전 단계의 실패는 run을 건드리지 않는다


def _repair_job(tmp_path, monkeypatch, k: int, rounds: list[dict]):
    """k번째 수정 바퀴를 다시 검증하던 작업. 코드 폴더와 바퀴마다 시작할 때 코드 사본을 만든다."""
    from web import records, store

    monkeypatch.setattr(store, "DATA", tmp_path)
    monkeypatch.setattr(orchestrator, "_expire_run", lambda run: None)
    monkeypatch.setattr(orchestrator, "MAX_REPAIR_ROUNDS", 3)
    calls = []
    monkeypatch.setattr(records, "after_rejudge", lambda job: calls.append(("rejudge", job["judge_run"])))
    monkeypatch.setattr(records, "after_judge", lambda job: calls.append(("judge", job["judge_run"])))
    job = {"id": "j9", "stage": "analyze", "status": "running", "judge_run": f"j9r{k}", "events": [],
           "submission_dir": str(tmp_path / "sub"),
           "repair": {"before": {"passed": 2, "judged": 10, "errors": 0, "weighted": 0.2}, "first_run": "j9",
                      "round": k, "rounds": rounds, "rejudge": True, "run": f"j9r{k}", "changed": ["src/a.py"]}}
    (tmp_path / "sub").mkdir(parents=True)
    (tmp_path / "sub" / "a.py").write_text(f"round {k}\n")
    before = records.agent_dir(job) / "submission_before_repair"
    before.mkdir(parents=True)
    (before / "a.py").write_text("round 0\n")
    for i in range(2, k + 1):
        start = records.repair_dir(job, i) / "submission_start"
        start.mkdir(parents=True)
        (start / "a.py").write_text(f"round {i - 1}\n")
    return job, calls


def test_repair_goes_another_round_while_the_score_rises(tmp_path, monkeypatch):
    job, calls = _repair_job(tmp_path, monkeypatch, 1, [])
    orchestrator._after_rejudge(job, {"passed": 6, "judged": 10, "errors": 0, "weighted": 0.6})
    assert job["stage"] == "repair_wait" and job["status"] == "running"
    assert job["repair"]["round"] == 2 and job["repair"]["rounds"][0]["run"] == "j9r1"
    assert orchestrator.repair_job(job).endswith("n2")  # 바퀴마다 쿠버네티스 Job 이름이 다르다
    assert calls == [("rejudge", "j9r1")]


def test_repair_stops_when_all_items_pass_or_no_gain(tmp_path, monkeypatch):
    job, _ = _repair_job(tmp_path, monkeypatch, 1, [])
    orchestrator._after_rejudge(job, {"passed": 10, "judged": 10, "errors": 0, "weighted": 1.0})
    assert job["status"] == "done" and job["score"]["passed"] == 10 and job["repair"]["after"]["passed"] == 10

    job, _ = _repair_job(tmp_path / "b", monkeypatch, 2, [
        {"round": 1, "run": "j9r1", "score": {"passed": 6, "judged": 10, "errors": 0, "weighted": 0.6}}])
    orchestrator._after_rejudge(job, {"passed": 6, "judged": 10, "errors": 0, "weighted": 0.6})
    assert job["status"] == "done" and job["judge_run"] == "j9r2"  # 같으면 새 코드로 마치고 더 돌지 않는다


def test_repair_round_that_lowers_the_score_is_undone(tmp_path, monkeypatch):
    r1 = {"round": 1, "run": "j9r1", "score": {"passed": 6, "judged": 10, "errors": 0, "weighted": 0.6}}
    job, calls = _repair_job(tmp_path, monkeypatch, 2, [r1])
    orchestrator._after_rejudge(job, {"passed": 5, "judged": 10, "errors": 0, "weighted": 0.5})
    assert job["status"] == "done"
    assert job["judge_run"] == "j9r1" and job["score"]["passed"] == 6  # 1번째 수정 결과로 마친다
    assert (tmp_path / "sub" / "a.py").read_text() == "round 1\n"  # 코드도 2번째 바퀴 전으로
    assert job["repair"]["kept"] == 1 and job["repair"]["after"]["passed"] == 6
    assert calls[-1] == ("rejudge", "j9r1")

    job, calls = _repair_job(tmp_path / "c", monkeypatch, 1, [])
    orchestrator._after_rejudge(job, {"passed": 1, "judged": 10, "errors": 0, "weighted": 0.1})
    assert job["judge_run"] == "j9" and job["repair"]["undone"] and job["repair"]["after"] is None
    assert (tmp_path / "c" / "sub" / "a.py").read_text() == "round 0\n"
    assert ("judge", "j9") in calls


def test_repair_failure_in_a_later_round_keeps_the_previous_round(tmp_path, monkeypatch):
    r1 = {"round": 1, "run": "j9r1", "score": {"passed": 6, "judged": 10, "errors": 0, "weighted": 0.6}}
    job, _ = _repair_job(tmp_path, monkeypatch, 2, [r1])
    job["repair"]["rejudge"] = False
    orchestrator._undo_repair(job, "오류 " + orchestrator._undo_text(job))
    assert job["status"] == "done" and job["judge_run"] == "j9r1" and job["score"]["passed"] == 6
    assert "1번째 수정 결과" in job["events"][-1]["text"]
    assert (tmp_path / "sub" / "a.py").read_text() == "round 1\n"


class _DictRedis:
    """fakeredis 없이도 도는 아주 작은 Redis 대역(get/exists/hlen/set만)."""

    def __init__(self, data: dict | None = None):
        self.data = dict(data or {})

    def get(self, key):
        return self.data.get(key)

    def exists(self, key):
        return int(key in self.data)

    def hlen(self, key):
        return len(self.data.get(key) or {})

    def set(self, key, value, **kw):
        self.data[key] = value


def test_step_judge_scoring_runs_without_fakeredis(monkeypatch):
    """검증 단계 한 차례가 예외 없이 돈다(step 안의 지역 변수가 Redis 키 함수 k를 가리던 오류의 회귀 시험)."""
    from judge.common import k

    r = _DictRedis({k("j10", "total"): "3", k("j10", "results"): {"a": "1"}})
    monkeypatch.setattr(orchestrator, "_redis", r)
    monkeypatch.setattr(orchestrator, "MULTI_RUN_JUDGE", True)
    job = {"id": "j10", "stage": "judge", "judge_step": "scoring", "status": "running", "judge_run": "j10", "events": []}
    orchestrator.step(job, {"prepare": 0, "agent": 0, "judge": 1, "gpu": 0})
    assert job["status"] == "running" and job["stage"] == "judge"
