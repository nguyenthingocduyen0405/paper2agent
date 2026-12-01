"""Claude 구독 사용량에 따라 작업을 기다리게 하는 부분(web/usage_limit.py, orchestrator, judge 워커, agent/llm.py, 브리지)."""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import httpx
import pytest
from openai import RateLimitError

from judge.common import LLM_PAUSE_KEY, k, llm_paused_until
from web import orchestrator, usage_limit

ROOT = Path(__file__).resolve().parents[1]
RESET = int(time.time()) + 6 * 3600  # 제한이 풀리는 시각: 늘 미래여야 한다(고정 값은 그 시각이 지나면 시험이 깨졌다)


def _usage(five=0.5, seven=0.7, five_status="allowed", seven_status="allowed", five_reset=None, seven_reset=None):
    now = time.time()
    return {"updated_at": now, "windows": {
        "five_hour": {"utilization": five, "resets_at": five_reset or now + 3600, "status": five_status},
        "seven_day": {"utilization": seven, "resets_at": seven_reset or now + 86400, "status": seven_status}}}


def _limit_error(text: str | None = None) -> RateLimitError:
    text = text or f"Claude subscription rate limit reached (resets_at={RESET})"
    resp = httpx.Response(429, request=httpx.Request("POST", "http://bridge/v1/chat/completions"))
    return RateLimitError(text, response=resp, body=None)


class DictRedis:
    """fakeredis 없이 쓰는 작은 Redis 대역(이 시험에 필요한 명령만)."""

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


# ---------------------------------------------------------------- 판단(web/usage_limit.py)

def test_decide_opens_when_usage_is_unknown_or_low():
    assert usage_limit.decide(None, None)["start"]
    g = usage_limit.decide(_usage(0.46, 0.73), None)
    assert g["start"] and g["pause_until"] is None and g["known"]


def test_decide_holds_new_work_above_the_start_level_and_pauses_near_the_limit():
    now = time.time()
    g = usage_limit.decide(_usage(five=0.85, five_reset=now + 1800), None, now)
    assert not g["start"] and g["pause_until"] is None and g["until"] == pytest.approx(now + 1800)
    assert "5시간 85%" in g["reason"]
    g = usage_limit.decide(_usage(seven=0.91, seven_reset=now + 7200), None, now)  # 7일 창 기준 90%
    assert not g["start"] and g["until"] == pytest.approx(now + 7200)
    g = usage_limit.decide(_usage(five=0.96, five_reset=now + 600), None, now)  # 멈춤 기준 95%
    assert not g["start"] and g["pause_until"] == pytest.approx(now + 600)
    refused = dict(_usage(0.5, 0.7), status="rejected", resets_at=now + 900, type="five_hour")  # 맨 위 상태가 거절을 말한다
    g = usage_limit.decide(refused, None, now)
    assert g["pause_until"] == pytest.approx(now + 900) and "5시간 한도에 걸림" in g["reason"]


def test_decide_does_not_stop_for_a_rejected_side_window_alone():
    now = time.time()
    u = _usage(0.4, 0.5)
    u["windows"]["seven_day_opus"] = {"utilization": 1.0, "resets_at": now + 86400, "status": "rejected"}
    g = usage_limit.decide(u, None, now)
    assert g["start"] and not g["windows"]["seven_day_opus"]["gates"]


def test_decide_with_unknown_reset_time_holds_a_fixed_while_then_opens():
    t0 = 1_000_000.0
    u = {"updated_at": t0, "status": "rejected", "resets_at": None, "type": None, "windows": {
        "five_hour": {"utilization": 0.97, "resets_at": None, "status": "allowed"}}}
    a = usage_limit.decide(u, None, t0 + 10)
    b = usage_limit.decide(u, None, t0 + 300)
    assert not a["start"] and a["pause_until"] == b["pause_until"] == t0 + usage_limit.UNKNOWN_RESET_SEC  # 뒤로 밀리지 않는다
    c = usage_limit.decide(u, None, t0 + usage_limit.UNKNOWN_RESET_SEC + 1)
    assert c["start"]  # 낡은 값은 믿지 않는다(다음 호출이 새 값을 알려 준다)


def test_decide_treats_a_window_whose_reset_time_passed_as_refilled():
    now = time.time()
    g = usage_limit.decide(_usage(five=1.0, five_status="rejected", five_reset=now - 5), None, now)
    assert g["start"] and g["windows"]["five_hour"]["utilization"] == 0.0


def test_decide_follows_a_pause_set_by_a_worker():
    now = time.time()
    g = usage_limit.decide(_usage(0.3, 0.3), now + 500, now)
    assert not g["start"] and g["until"] == pytest.approx(now + 500)


def test_gate_writes_the_pause_key_for_workers(monkeypatch):
    now = time.time()
    monkeypatch.setattr(usage_limit, "fetch", lambda force=False: _usage(five=0.97, five_reset=now + 1200))
    r = pytest.importorskip("fakeredis").FakeRedis(decode_responses=True)
    g = usage_limit.gate(r)
    assert not g["start"] and llm_paused_until(r) == pytest.approx(now + 1200)


# ---------------------------------------------------------------- orchestrator

@pytest.fixture()
def quiet(monkeypatch):
    created = []
    monkeypatch.setattr(orchestrator.k8s, "create_job", lambda tpl, name, args: created.append((tpl, name, args)))
    monkeypatch.setattr(orchestrator, "_expire_run", lambda run: None)
    return created


def _closed(until):
    return {**usage_limit.OPEN, "start": False, "until": until, "reason": "Claude 사용량이 시작 기준을 넘어(5시간 85%) 새 단계를 시작하지 않습니다"}


def test_queued_job_waits_for_usage_and_starts_when_it_drops(quiet):
    job = {"id": "q1", "stage": "queued", "status": "running", "paper_dir": "/p", "events": []}
    busy = {"prepare": 0, "agent": 0, "judge": 0, "gpu": 0, "llm": _closed(time.time() + 600)}
    orchestrator.step(job, busy)
    orchestrator.step(job, busy)
    assert job["stage"] == "queued" and job["quota_wait"]["what"] == "코드 작성" and not quiet
    assert len(job["events"]) == 1  # 기다리기 시작할 때 한 번만 적는다
    busy["llm"] = usage_limit.OPEN
    orchestrator.step(job, busy)
    assert job["stage"] == "agent" and "quota_wait" not in job and quiet[0][0] == "agent-run"
    assert any("기준 아래로" in e["text"] for e in job["events"])


def test_only_stages_that_call_the_llm_wait(quiet):
    closed = _closed(time.time() + 600)
    base = {"stage": "judge_wait", "status": "running", "paper_dir": "/p", "submission_dir": "/s"}
    mock = dict(base, id="q2", judge_run="q2", mock=True, events=[])
    orchestrator.step(mock, {"prepare": 0, "agent": 0, "judge": 0, "gpu": 0, "llm": closed})
    assert mock["stage"] == "judge"  # 모의 채점은 LLM을 부르지 않는다
    real = dict(base, id="q3", judge_run="q3", mock=False, events=[])
    orchestrator.step(real, {"prepare": 0, "agent": 0, "judge": 0, "gpu": 0, "llm": closed})
    assert real["stage"] == "judge_wait" and real["quota_wait"]["what"] == "검증"
    prep = {"stage": "prepare_wait", "status": "running", "paper_dir": "/p", "rubric_auto": True, "prepare_pdf": True}
    pdf_only = dict(prep, id="q4", prepare_match=True, events=[])
    orchestrator.step(pdf_only, {"prepare": 0, "agent": 0, "judge": 0, "gpu": 0, "llm": closed})
    assert pdf_only["stage"] == "prepare"  # PDF를 글로 바꾸기만 하는 단계는 LLM을 쓰지 않는다
    design = dict(prep, id="q5", prepare_match=False, events=[])
    orchestrator.step(design, {"prepare": 0, "agent": 0, "judge": 0, "gpu": 0, "llm": closed})
    assert design["stage"] == "prepare_wait" and design["quota_wait"]["what"] == "채점 기준 설계"


def test_agent_job_that_hit_the_limit_waits_and_restarts_under_a_new_name(quiet, monkeypatch):
    r = DictRedis()
    monkeypatch.setattr(orchestrator, "_redis", r)
    monkeypatch.setattr(orchestrator, "_save_log", lambda *a: None)
    monkeypatch.setattr(orchestrator.k8s, "job_state", lambda name: ("failed", "BackoffLimitExceeded"))
    logs = ("LLM_QUOTA_EXCEEDED: Claude subscription limit reached at step P3\nTraceback ...\n"
            f"agent.llm.QuotaExceeded: LLM_QUOTA_EXCEEDED resets_at={RESET} Error code: 429")
    monkeypatch.setattr(orchestrator.k8s, "job_logs", lambda name, tail=30: logs)
    job = {"id": "q6", "stage": "agent", "status": "running", "paper_dir": "/p", "events": []}
    first_name = orchestrator.agent_job(job)
    orchestrator.step(job, {"prepare": 0, "agent": 1, "judge": 0, "gpu": 0})
    assert job["status"] == "running" and job["stage"] == "queued" and job["quota_resumes"] == 1
    assert job["quota_wait"]["until"] == RESET and float(r.get(LLM_PAUSE_KEY)) == RESET
    assert orchestrator.agent_job(job) != first_name  # 실패한 Job과 이름이 겹치지 않는다

    other = {"id": "q7", "stage": "agent", "status": "running", "paper_dir": "/p", "events": []}
    monkeypatch.setattr(orchestrator.k8s, "job_logs", lambda name, tail=30: "SyntaxError: boom")
    orchestrator.step(other, {"prepare": 0, "agent": 1, "judge": 0, "gpu": 0})
    assert other["status"] == "failed"  # 한도가 아닌 실패는 예전처럼

    worn = {"id": "q8", "stage": "agent", "status": "running", "paper_dir": "/p", "events": [],
            "quota_resumes": orchestrator.MAX_QUOTA_RESUMES}
    monkeypatch.setattr(orchestrator.k8s, "job_logs", lambda name, tail=30: logs)
    orchestrator.step(worn, {"prepare": 0, "agent": 1, "judge": 0, "gpu": 0})
    assert worn["status"] == "failed" and "한도" in worn["error"]  # 끝없이 다시 하지 않는다


def test_repair_round_that_hit_the_limit_is_redone(quiet, monkeypatch, tmp_path):
    from web import records, store

    monkeypatch.setattr(store, "DATA", tmp_path)
    monkeypatch.setattr(orchestrator, "_redis", DictRedis())
    monkeypatch.setattr(orchestrator, "_save_log", lambda *a: None)
    monkeypatch.setattr(records, "after_repair", lambda job: None)
    monkeypatch.setattr(orchestrator.k8s, "job_state", lambda name: ("failed", ""))
    monkeypatch.setattr(orchestrator.k8s, "job_logs", lambda name, tail=30: f"LLM_QUOTA_EXCEEDED resets_at={RESET}")
    job = {"id": "q9", "stage": "repair", "status": "running", "judge_run": "q9r1", "submission_dir": str(tmp_path / "s"),
           "events": [], "repair": {"before": {"passed": 1, "judged": 3, "errors": 0}, "first_run": "q9", "round": 2,
                                    "rounds": [{"round": 1, "run": "q9r1", "score": {"passed": 2, "judged": 3, "errors": 0}}]}}
    orchestrator.step(job, {"prepare": 0, "agent": 1, "judge": 0, "gpu": 0})
    assert job["stage"] == "repair_wait" and job["status"] == "running" and job["repair"]["round"] == 2


def test_judging_is_not_stalled_while_workers_wait_for_the_limit(quiet, monkeypatch):
    run = "q10"
    r = DictRedis({k(run, "total"): "4", k(run, "results"): {"a": "1"}, LLM_PAUSE_KEY: str(time.time() + 900)})
    monkeypatch.setattr(orchestrator, "_redis", r)
    monkeypatch.setattr(orchestrator, "MULTI_RUN_JUDGE", True)
    monkeypatch.setattr(orchestrator, "JUDGE_STALL_SEC", 0.0)
    job = {"id": run, "stage": "judge", "judge_step": "scoring", "status": "running", "judge_run": run, "events": []}
    orchestrator._judge_seen[run] = (1, time.time() - 10_000)  # 오래전부터 결과가 그대로
    orchestrator.step(job, {"prepare": 0, "agent": 0, "judge": 1, "gpu": 0})
    assert job["status"] == "running" and job["quota_wait"]["what"] == "검증"
    del r.data[LLM_PAUSE_KEY]
    orchestrator.step(job, {"prepare": 0, "agent": 0, "judge": 1, "gpu": 0})
    assert job["status"] == "running" and "quota_wait" not in job and "이어서" in job["events"][-1]["text"]
    orchestrator._judge_seen.pop(run, None)


# ---------------------------------------------------------------- judge 워커

def test_worker_requeues_the_item_and_pauses_everyone_on_the_limit(monkeypatch):
    fakeredis = pytest.importorskip("fakeredis")
    from judge import worker
    from judge.common import GROUP

    class RateLimiter:  # fakeredis에는 실제 RateLimiter가 쓰는 Lua 스크립트(evalsha)가 없다
        def __init__(self, *a):
            pass

        def acquire(self, tokens):
            return 0.0

    r = fakeredis.FakeRedis(decode_responses=True)
    run, stream = "w1", k("w1", "tasks")
    r.set(k(run, "total"), 1)
    r.hset(k(run, "meta"), mapping={"paper_dir": str(ROOT / "tests"), "submission_dir": str(ROOT / "tests"), "mock": "0"})
    r.xgroup_create(stream, GROUP, id="0", mkstream=True)
    leaf = {"id": "L1", "requirements": "x", "task_category": "Code Development", "preceding": []}
    r.xadd(stream, {"run": run, "leaf_id": "L1", "leaf": json.dumps(leaf)})
    monkeypatch.setattr(worker, "_load_run_ctx", lambda r_, run_, cache: {
        "paper_md": "p", "addendum": "", "submission_dir": ROOT, "est_tokens": 10, "est_tokens_warm": 1,
        "mock": False, "quick": False})
    monkeypatch.setattr(worker, "wait_or_warm", lambda *a, **kw: False)
    monkeypatch.setattr(worker, "judge_leaf", lambda *a, **kw: (_ for _ in ()).throw(_limit_error()))
    msg_id, fields = r.xreadgroup(GROUP, "c1", {stream: ">"}, count=1)[0][1][0]
    worker.process_message(r, stream, "c1", RateLimiter(r, 1000, 10**9), msg_id, fields, reclaimed=False)
    assert float(r.get(LLM_PAUSE_KEY)) == RESET
    assert r.get(k(run, "aborted")) is None and r.hlen(k(run, "results")) == 0  # 실패로 남기지 않는다
    assert r.xpending(stream, GROUP)["pending"] == 0 and r.xlen(stream) == 2  # 원래 메시지는 ACK, 같은 항목을 새로 넣었다
    # 쉬는 동안에는 새 항목을 가져가지 않는다
    monkeypatch.setattr(worker.time, "sleep", lambda s: None)
    assert worker.multi_step(r, "c1", RateLimiter(r, 1000, 10**9), {}, {"group_ready": True}) is False
    assert r.xpending(stream, GROUP)["pending"] == 0


# ---------------------------------------------------------------- agent/llm.py

def test_agent_llm_stops_at_once_on_the_limit(tmp_path, monkeypatch):
    from agent import llm as L

    for key, v in (("LLM_BASE_URL", "http://127.0.0.1:9/v1"), ("LLM_API_KEY", "x"), ("LLM_MODEL", "m")):
        monkeypatch.setenv(key, v)
    client = L.LLM(tmp_path)
    calls = []

    def create(**kw):
        calls.append(1)
        raise _limit_error()

    monkeypatch.setattr(client.client.chat.completions, "create", create)
    with pytest.raises(L.QuotaExceeded) as info:
        client.chat("P1", [{"role": "user", "content": "hi"}])
    assert len(calls) == 1 and info.value.resets_at == RESET  # 다시 시도하지 않는다
    assert f"LLM_QUOTA_EXCEEDED resets_at={RESET}" in str(info.value)
    assert not L.is_quota_error(_limit_error("Rate limit: 30 requests per minute"))  # 분당 한도는 예전처럼 재시도


def test_repair_round_started_before_begins_again_from_its_start_copy(tmp_path, monkeypatch):
    from agent import repair

    for key, v in (("LLM_BASE_URL", "http://127.0.0.1:9/v1"), ("LLM_API_KEY", "x"), ("LLM_MODEL", "m")):
        monkeypatch.setenv(key, v)
    run_dir, rep_dir, paper = tmp_path / "run", tmp_path / "run" / "repair", tmp_path / "paper"
    (run_dir / "submission" / "src").mkdir(parents=True)
    (run_dir / "submission" / "src" / "a.py").write_text("half edited\n")
    (rep_dir / "submission_start" / "src").mkdir(parents=True)
    (rep_dir / "submission_start" / "src" / "a.py").write_text("original\n")
    (rep_dir / "plan.json").write_text(json.dumps({"fixes": [], "not_fixable": []}))  # 계획은 그대로 쓴다(호출 없음)
    paper.mkdir()
    (paper / "paper.md").write_text("paper")
    results = tmp_path / "results.json"
    results.write_text(json.dumps({"leaves": {"L1": {"score": 0, "requirements": "r", "reason": "no",
                                                     "category": "Code Development"}}}))
    repair.repair(run_dir, rep_dir, run_dir / "submission_before_repair", paper, results, "Code Development")
    assert (run_dir / "submission" / "src" / "a.py").read_text() == "original\n"


# ---------------------------------------------------------------- claude-bridge

def test_bridge_keeps_the_latest_usage_and_reports_the_reset_time():
    sdk = pytest.importorskip("claude_agent_sdk")
    pytest.importorskip("fastapi")
    spec = importlib.util.spec_from_file_location("bridge_app", ROOT / "claude-bridge" / "app.py")
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    raw = {"status": "allowed", "resetsAt": RESET, "rateLimitType": "five_hour", "overageStatus": "rejected",
           "unifiedWindows": {"five_hour": {"utilization": 0.46, "resetsAt": RESET, "status": "allowed"},
                              "seven_day": {"utilization": 0.73, "resetsAt": RESET + 130200, "status": "allowed"}}}
    app.record_usage(sdk.RateLimitInfo(status="allowed", resets_at=RESET, rate_limit_type="five_hour", raw=raw), now=1.0)
    assert app.USAGE["windows"]["seven_day"] == {"utilization": 0.73, "resets_at": RESET + 130200, "status": "allowed"}
    assert app.USAGE["updated_at"] == 1.0 and app.limit_resets_at() is None
    hit = dict(raw, status="rejected", unifiedWindows={"five_hour": {"utilization": 1.0, "resetsAt": RESET, "status": "rejected"}})
    info = sdk.RateLimitInfo(status="rejected", resets_at=RESET, rate_limit_type="five_hour", raw=hit)
    app.record_usage(info, now=2.0)
    assert app.USAGE["limited_at"] == 2.0 and app.limit_resets_at(info) == RESET and app.limit_resets_at() == RESET
    assert app._error_status("rate_limit")[0] == 429


def test_gpu_run_waits_for_usage_too(monkeypatch):
    from web import gpu

    created = []
    monkeypatch.setattr(gpu.k8s, "create_job", lambda tpl, name, args: created.append(name))
    job = {"id": "g1", "submission_dir": "/s", "events": [],
           "gpu": {"status": "queued", "n": 1, "minutes": 10, "max_fixes": 1, "tier": "t"}}
    busy = {"gpu": 0, "judge": 0, "llm": _closed(time.time() + 600)}
    before = gpu._signature(job)
    gpu.step(job, busy)
    assert job["gpu"]["status"] == "queued" and job["gpu"]["quota_wait"]["what"] == "GPU 실행" and not created
    assert gpu._signature(job) != before  # 기다리는 것도 저장한다
    busy["llm"] = usage_limit.OPEN
    gpu.step(job, busy)
    assert job["gpu"]["status"] == "running" and "quota_wait" not in job["gpu"] and created


def test_waiting_and_its_time_are_saved():
    job = {"id": "s1", "stage": "queued", "status": "running"}
    a = orchestrator._signature(job)
    job["quota_wait"] = {"until": None}
    b = orchestrator._signature(job)
    job["quota_wait"] = {"until": 123.0}
    assert len({a, b, orchestrator._signature(job)}) == 3


def test_stale_reset_time_waits_instead_of_restarting_at_once(quiet, monkeypatch):
    monkeypatch.setattr(orchestrator, "_redis", DictRedis())
    monkeypatch.setattr(orchestrator, "_save_log", lambda *a: None)
    monkeypatch.setattr(orchestrator.k8s, "job_state", lambda name: ("failed", ""))
    monkeypatch.setattr(orchestrator.k8s, "job_logs", lambda name, tail=30: "LLM_QUOTA_EXCEEDED resets_at=1000 (stale)")
    busy = {"prepare": 0, "agent": 1, "judge": 0, "gpu": 0, "llm": dict(usage_limit.OPEN)}
    job = {"id": "q11", "stage": "agent", "status": "running", "paper_dir": "/p", "events": []}
    orchestrator.step(job, busy)
    assert job["quota_wait"]["until"] > time.time() + usage_limit.UNKNOWN_RESET_SEC - 5
    # 같은 차례의 다음 작업도 바로 막힌다
    nxt = {"id": "q12", "stage": "queued", "status": "running", "paper_dir": "/p", "events": []}
    orchestrator.step(nxt, dict(busy, agent=0))
    assert nxt["stage"] == "queued" and nxt["quota_wait"]["what"] == "코드 작성" and not quiet


def test_wait_banner_goes_away_when_usage_drops_even_without_a_free_slot(quiet):
    job = {"id": "q13", "stage": "queued", "status": "running", "paper_dir": "/p", "events": [],
           "quota_wait": {"kind": "start", "since": time.time(), "until": time.time() + 60, "reason": "r", "what": "코드 작성"}}
    orchestrator.step(job, {"prepare": 0, "agent": orchestrator.MAX_AGENT_JOBS, "judge": 0, "gpu": 0, "llm": usage_limit.OPEN})
    assert job["stage"] == "queued" and "quota_wait" not in job and not quiet  # 빈 자리를 기다리는 것은 한도 대기가 아니다


def test_waiting_too_long_fails_the_job(quiet, monkeypatch):
    monkeypatch.setattr(orchestrator, "QUOTA_MAX_WAIT_SEC", 10.0)
    job = {"id": "q14", "stage": "queued", "status": "running", "paper_dir": "/p", "events": [],
           "quota_wait": {"kind": "start", "since": time.time() - 60, "until": time.time() + 60, "reason": "r", "what": "코드 작성"}}
    orchestrator.step(job, {"prepare": 0, "agent": 0, "judge": 0, "gpu": 0, "llm": _closed(time.time() + 60)})
    assert job["status"] == "failed" and "풀리지 않아" in job["error"] and "quota_wait" not in job


def test_admin_retry_counts_quota_restarts_afresh(monkeypatch):
    from web import admin

    monkeypatch.setattr(admin.store, "add_event", lambda job, text: None)
    monkeypatch.setattr(admin.store, "save", lambda job: None)
    job = {"id": "q15", "status": "failed", "stage": "agent", "failed_stage": "agent", "quota_resumes": 20,
           "error": "x", "events": []}
    before = orchestrator.agent_job(job)
    assert admin.retry(job, "admin") == ""
    assert "quota_resumes" not in job and orchestrator.agent_job(job) != before


def test_worker_waits_when_the_reset_time_is_already_past(monkeypatch):
    fakeredis = pytest.importorskip("fakeredis")
    from judge import worker
    from judge.common import GROUP

    class Limiter:
        def acquire(self, tokens):
            return 0.0

    r = fakeredis.FakeRedis(decode_responses=True)
    run, stream = "w2", k("w2", "tasks")
    r.set(k(run, "total"), 1)
    r.xgroup_create(stream, GROUP, id="0", mkstream=True)
    r.xadd(stream, {"run": run, "leaf_id": "L1", "leaf": json.dumps({"id": "L1", "requirements": "x",
                                                                      "task_category": "Code Development", "preceding": []})})
    monkeypatch.setattr(worker, "_load_run_ctx", lambda *a: {"paper_md": "p", "addendum": "", "submission_dir": ROOT,
                                                             "est_tokens": 1, "est_tokens_warm": 1, "mock": False, "quick": False})
    monkeypatch.setattr(worker, "wait_or_warm", lambda *a, **kw: False)
    monkeypatch.setattr(worker, "judge_leaf", lambda *a, **kw: (_ for _ in ()).throw(
        _limit_error("Claude subscription rate limit reached (resets_at=1000)")))
    msg_id, fields = r.xreadgroup(GROUP, "c1", {stream: ">"}, count=1)[0][1][0]
    worker.process_message(r, stream, "c1", Limiter(), msg_id, fields, reclaimed=False)
    assert llm_paused_until(r) > time.time() + worker.QUOTA_RETRY_SEC - 5  # 지난 시각이면 바로 다시 하지 않는다


def test_bridge_drops_reset_times_already_past():
    sdk = pytest.importorskip("claude_agent_sdk")
    pytest.importorskip("fastapi")
    spec = importlib.util.spec_from_file_location("bridge_app2", ROOT / "claude-bridge" / "app.py")
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    info = sdk.RateLimitInfo(status="rejected", resets_at=1000, rate_limit_type="five_hour",
                             raw={"unifiedWindows": {"five_hour": {"utilization": 1.0, "resetsAt": 1000, "status": "rejected"}}})
    app.record_usage(info, now=999.0)
    assert app.USAGE["status"] == "rejected" and app.USAGE["resets_at"] == 1000 and app.USAGE["type"] == "five_hour"
    assert app.limit_resets_at(info, now=999.0) == 1000 and app.limit_resets_at(info, now=2000.0) is None


def test_admin_backup_card_reads_the_status_file(tmp_path, monkeypatch):
    from web import admin, store

    monkeypatch.setattr(store, "DATA", tmp_path)
    assert admin._backup() == {"enabled": False}
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "backup_status.json").write_text(json.dumps(
        {"last_ok": time.time() - 3600, "snapshot": "ab12cd34", "summary": "snapshot ab12cd34", "error": None,
         "last_try": time.time() - 3600, "repo_s3": "s3.us-east-1.amazonaws.com/b/backups/restic"}))
    b = admin._backup()
    assert b["enabled"] and not b["stale"] and b["snapshot"] == "ab12cd34"
    (tmp_path / "web" / "backup_status.json").write_text(json.dumps({"last_ok": time.time() - 40 * 3600, "error": "boom"}))
    b = admin._backup()
    assert b["stale"] and b["error"] == "boom"
