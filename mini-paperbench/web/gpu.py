"""GPU 실행 단계: 작업이 끝난 뒤 사용자가 고르면 코드를 학교 공용 GPU(JPUShare)에서 실행하고, 실행·결과 항목을 검증한다.

작업 자체의 status는 'done' 그대로 두고 job["gpu"]에 진행을 적는다. GPU 실행이 잘못돼도 코드 작성·검증 결과는 남는다.
  queued → running(k8s Job gpu-run, agent/gpu_run.py) → judge_wait → judging(작업 생성 → 워커 채점) → analyze → done
  끝: done | failed(실행 자체를 못 함) | cancelled
gpu_runs 테이블: 진행 중인 실행을 찾고(오케스트레이터) 통계를 낸다. 공용 GPU라 동시에 MAX_GPU_RUNS개만 돌린다.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from sqlalchemy import select

from judge.common import connect, expire_run, k, llm_paused_until
from judge.rubric import load_leaves
from web import db, k8s, records, runtime_profiles, store, usage_limit

log = logging.getLogger("gpu")
EXEC_CATEGORIES = ("Code Execution", "Result Analysis")
ACTIVE = ("queued", "running", "judge_wait", "judging", "analyze")
MAX_GPU_RUNS = int(os.environ.get("MAX_GPU_RUNS", "1"))
MAX_CPU_RUNS = int(os.environ.get("MAX_CPU_RUNS", "2"))
GPU_MINUTES = int(os.environ.get("GPU_RUN_MINUTES", "30"))
GPU_MAX_FIXES = int(os.environ.get("GPU_MAX_FIXES", "2"))
GPU_TIER = os.environ.get("GPU_TIER", "jpu-48-edu")
JUDGE_STALL_SEC = float(os.environ.get("JUDGE_STALL_SEC", "1800"))
QUOTA_MAX_WAIT_SEC = float(os.environ.get("QUOTA_MAX_WAIT_SEC", str(8 * 24 * 3600)))  # orchestrator와 같은 값
_redis = None
_seen: dict[str, tuple[int, float]] = {}

# JPUShare 키가 있는 곳(bootstrap.sh가 GPU_RUN=1)만 GPU 실행을 묻고 버튼을 보인다
ENABLED = os.environ.get("GPU_RUN", "1") != "0"


def redis():
    global _redis
    if _redis is None:
        _redis = connect()
    return _redis


def gpu_dir(job: dict) -> Path:
    return store.DATA / "agent_runs" / job["id"] / "gpu"


def state(job: dict) -> str | None:
    return (job.get("gpu") or {}).get("status")


def is_active(job: dict) -> bool:
    return state(job) in ACTIVE


def runnable(job: dict) -> str:
    """실행할 수 없으면 그 이유, 할 수 있으면 빈 문자열."""
    if not ENABLED:
        return "이 서버에서는 GPU 실행을 쓰지 않습니다."
    if job.get("status") != "done":
        return "작업이 끝난 뒤에 실행할 수 있습니다."
    if job.get("skip_agent"):
        return "PaperAgent가 만든 코드가 아니어서 실행하지 않습니다."
    if not (Path(job["submission_dir"]) / "reproduce.sh").is_file():
        return "reproduce.sh가 없어 실행할 수 없습니다."
    if (job.get("safety") or {}).get("high"):
        return "안전 점검에서 위험해 보이는 명령이 나와 실행하지 않습니다(작업 화면의 안전 점검 참고)."
    if is_active(job):
        return "이미 실행하고 있습니다."
    return ""


def exec_leaves(job: dict) -> int:
    try:
        return sum(1 for leaf in load_leaves(Path(job["paper_dir"]) / "rubric.json")
                   if leaf["task_category"] in EXEC_CATEGORIES)
    except (OSError, ValueError, KeyError):
        return 0


def _save_run(job: dict) -> None:
    g = job["gpu"]
    res = g.get("result") or {}
    last = (res.get("attempts") or [{}])[-1]
    score = g.get("exec_score") or {}
    with db.engine().begin() as conn:
        db.upsert(conn, db.gpu_runs, {
            "job_id": job["id"], "n": g["n"], "user_id": g.get("user_id"), "state": g["status"],
            "final": res.get("final"), "tier": g.get("tier"), "attempts": len(res.get("attempts") or []) or None,
            "fixes": sum(1 for a in res.get("attempts") or [] if a.get("fix")) if res else None,
            "run_sec": last.get("run_sec"), "queue_sec": last.get("queue_sec"),
            "exec_passed": score.get("passed"), "exec_judged": score.get("judged"),
            "requested_at": g["requested_at"], "finished_at": g.get("finished_at")}, ["job_id", "n"])


def profile_of(job: dict) -> runtime_profiles.RuntimeProfile:
    g = job.get("gpu") or {}
    return runtime_profiles.resolve(g.get("profile") or job.get("runtime_profile"))


def request(job: dict, user: dict, profile: str | None = None) -> None:
    prof = runtime_profiles.resolve(profile or job.get("runtime_profile"))
    n = (job.get("gpu") or {}).get("n", 0) + 1
    is_cpu = prof.kind == "cpu"
    minutes = prof.default_minutes if is_cpu else GPU_MINUTES
    tier = prof.id if is_cpu else GPU_TIER
    max_fixes = 0 if is_cpu else GPU_MAX_FIXES
    job["gpu"] = {"choice": "run", "status": "queued", "n": n, "requested_at": time.time(),
                  "requested_by": user["username"], "user_id": user["id"], "exec_run": f"{job['id']}g{n}",
                  "profile": prof.id, "kind": prof.kind, "minutes": minutes, "tier": tier, "max_fixes": max_fixes}
    label = f"격리 CPU 실행({prof.short_label})" if is_cpu else "GPU 실행"
    store.add_event(job, f"{label}을 요청했습니다({n}번째, 최대 {minutes}분)")
    store.save(job)
    _save_run(job)


def cancel(job: dict) -> str:
    g = job.get("gpu") or {}
    if g.get("status") == "queued":
        _end(job, "cancelled", "")
        store.add_event(job, "GPU 실행 요청을 취소했습니다")
    elif g.get("status") == "running":
        d = gpu_dir(job)
        d.mkdir(parents=True, exist_ok=True)
        (d / "cancel").write_text("cancel requested by the user\n")  # gpu-run Job이 보고 JPUShare 작업을 취소한다
        g["cancel_requested"] = True
        store.add_event(job, "GPU 실행 취소를 요청했습니다")
    else:
        return "지금은 취소할 수 없습니다."
    store.save(job)
    _save_run(job)
    return ""


def active_jobs() -> list[dict]:
    q = (select(db.gpu_runs.c.job_id).where(db.gpu_runs.c.state.in_(ACTIVE))
         .order_by(db.gpu_runs.c.requested_at))
    with db.engine().connect() as conn:
        ids = list(dict.fromkeys(conn.execute(q).scalars()))
    jobs = [store.load(i) for i in ids]
    return [j for j in jobs if j and is_active(j)]


def judge_count(jobs: list[dict] | None = None) -> int:
    return sum(1 for j in (jobs if jobs is not None else active_jobs()) if state(j) in ("judging", "analyze"))


def judge_busy(jobs: list[dict] | None = None) -> bool:
    return judge_count(jobs) > 0


def _end(job: dict, status: str, error: str) -> None:
    g = job["gpu"]
    g.pop("quota_wait", None)
    g.update(status=status, finished_at=time.time())
    if error:
        g["error"] = error
    if g.get("exec_run"):
        try:
            expire_run(redis(), g["exec_run"])
        except Exception:
            log.debug("failed to set TTL for gpu exec_run %s", g["exec_run"], exc_info=True)
    job["archived_at"] = None   # GPU 실행 결과까지 다시 S3에 올린다


def _summary(result: dict) -> dict:
    attempts = []
    for a in result.get("attempts") or []:
        sub, start, end = a.get("submitted_at"), a.get("started_at"), a.get("finished_at")
        attempts.append({
            "n": a.get("n"), "jpushare_id": a.get("jpushare_id"), "state": a.get("state"), "exit_code": a.get("exit_code"),
            "queue_sec": round(start - sub, 1) if sub and start else None,
            "run_sec": round(end - start, 1) if start and end else None,
            "time_limit": a.get("time_limit"), "unavailable": a.get("unavailable") or [],
            "packages": len(a.get("packages") or []), "error": a.get("error"),
            "fix": {"diagnosis": a["fix"].get("diagnosis"), "files": a["fix"].get("files")} if a.get("fix") else None})
    return {"final": result.get("final"), "message": result.get("message"), "attempts": attempts,
            "quick": bool(result.get("quick")),
            "changed_files": result.get("changed_files") or [], "outputs": (result.get("outputs") or [])[:300],
            "n_outputs": len(result.get("outputs") or []), "judged_dir": result.get("judged_dir")}


def _read_result(job: dict) -> dict | None:
    p = gpu_dir(job) / "result.json"
    try:
        res = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    # 이번 요청 전의 실행 결과는 쓰지 않는다
    return res if res.get("finished_at", 0) >= job["gpu"].get("started_at", 0) else None


def _llm_ok(job: dict, busy: dict, what: str) -> bool:
    """LLM을 쓰는 GPU 단계(실행 중 오류 고치기, 실행·결과 검증)를 지금 시작해도 되는가(web/usage_limit.py).
    Claude 사용량이 기준을 넘었으면 g['quota_wait']로 표시하고 False(orchestrator._llm_ok와 같은 규칙)."""
    g = job["gpu"]
    gate = busy.get("llm") or usage_limit.OPEN
    if job.get("mock") or gate["start"]:
        return True
    w = g.get("quota_wait")
    if not w or w.get("what") != what:
        store.add_event(job, f"{gate['reason']}. {what} 단계는 {usage_limit.fmt_kst(gate['until'])} 이후에 시작합니다")
    g["quota_wait"] = {"since": (w or {}).get("since") or time.time(), "until": gate["until"],
                       "reason": gate["reason"], "what": what}
    return False


def _quota_housekeeping(job: dict, busy: dict) -> bool:
    """GPU 단계의 사용 한도 대기 표시 정리(orchestrator._quota_housekeeping과 같은 규칙). 끝냈으면 True."""
    g = job["gpu"]
    w = g.get("quota_wait")
    if not w:
        return False
    if time.time() - (w.get("since") or time.time()) > QUOTA_MAX_WAIT_SEC:
        _end(job, "failed", f"Claude 사용 한도가 {QUOTA_MAX_WAIT_SEC / 86400:.0f}일 넘게 풀리지 않아 GPU 단계를 멈췄습니다.")
        return True
    if job.get("mock") or (busy.get("llm") or usage_limit.OPEN)["start"]:
        g.pop("quota_wait")
        store.add_event(job, f"Claude 사용량이 기준 아래로 내려갔습니다. 차례가 오면 {w.get('what', '다음')} 단계를 시작합니다")
    return False


def _prepare_cpu_dir(job: dict) -> None:
    """비루트(UID 1000) 격리 CPU 컨테이너가 데이터 볼륨(PVC paperagent-data)의 gpu/ 디렉터리에 결과를 쓸 수 있게 권한을 맞춘다."""
    gd = gpu_dir(job)
    gd.mkdir(parents=True, exist_ok=True)
    for stale in ("cancel", "result.json"):
        try:
            (gd / stale).unlink(missing_ok=True)
        except OSError:
            pass
    chown = getattr(os, "chown", None)
    if chown is None:
        return
    try:
        chown(gd, 1000, 1000)
        os.chmod(gd, 0o775)
        for root, dirs, files in os.walk(gd):
            for name in dirs:
                try:
                    chown(os.path.join(root, name), 1000, 1000)
                except OSError:
                    pass
            for name in files:
                try:
                    chown(os.path.join(root, name), 1000, 1000)
                except OSError:
                    pass
    except OSError:
        log.debug("failed to chown %s for cpu-run", gd, exc_info=True)


def step(job: dict, busy: dict) -> None:
    if _quota_housekeeping(job, busy):
        return
    g = job["gpu"]
    st = g["status"]
    if st == "queued":
        prof = profile_of(job)
        if prof.kind == "cpu":
            if busy.get("cpu", 0) >= MAX_CPU_RUNS:
                return
            _prepare_cpu_dir(job)
            name = k8s.job_name("cpu", f"{job['id']}-{g['n']}")
            k8s.create_job(
                prof.template,
                name,
                ["--run-id", job["id"], "--submission-dir", job["submission_dir"],
                 "--minutes", str(g["minutes"]), "--profile", prof.id],
                image=prof.image,
                run_id=job["id"],
            )
            g.update(status="running", started_at=time.time(), k8s_job=name)
            busy["cpu"] = busy.get("cpu", 0) + 1
            store.add_event(job, f"격리 CPU 실행({prof.short_label})을 시작했습니다")
        else:
            if busy["gpu"] >= MAX_GPU_RUNS or not _llm_ok(job, busy, "GPU 실행"):
                return
            name = k8s.job_name("gpu", f"{job['id']}-{g['n']}")
            k8s.create_job("gpu-run", name, ["--run-id", job["id"], "--submission-dir", job["submission_dir"],
                                             "--minutes", str(g["minutes"]), "--max-fixes", str(g["max_fixes"]),
                                             "--tier", g["tier"]])
            g.update(status="running", started_at=time.time(), k8s_job=name)
            busy["gpu"] += 1
            store.add_event(job, "GPU 실행을 시작했습니다")

    elif st == "running":
        kstate, detail = k8s.job_state(g["k8s_job"])
        result = _read_result(job)
        if result is not None and kstate in ("succeeded", "failed", "missing"):
            text = k8s.job_logs(g["k8s_job"], tail=300)
            if text:
                store.job_dir(job["id"]).mkdir(parents=True, exist_ok=True)
                (store.job_dir(job["id"]) / f"gpu-run-{g['n']}.log").write_text(text)
            g["result"] = _summary(result)
            records.after_gpu(job)
            final = result.get("final")
            store.add_event(job, f"GPU 실행이 끝났습니다: {result.get('message', final)}")
            if final in ("error", "cancelled") or not result.get("judged_dir"):
                _end(job, "cancelled" if final == "cancelled" else "failed" if final == "error" else "done",
                     result.get("message", "") if final == "error" else "")
            elif exec_leaves(job) == 0:
                _end(job, "done", "")
                store.add_event(job, "채점 기준에 실행·결과 항목이 없어 검증은 하지 않았습니다")
            else:
                g["status"] = "judge_wait"
        elif kstate in ("failed", "missing"):
            _end(job, "failed", "GPU 실행 Job이 결과를 남기지 못하고 끝났습니다. " + (detail or "")
                 + "\n" + k8s.job_logs(g["k8s_job"], tail=30))

    elif st == "judge_wait":
        multi = os.environ.get("MULTI_RUN_JUDGE", "1") == "1"
        limit = int(os.environ.get("MAX_JUDGE_JOBS", "4")) if multi else 1
        if int(busy["judge"]) >= limit or not _llm_ok(job, busy, "실행·결과 검증"):
            return
        judged = g["result"]["judged_dir"]
        args = ["--run", g["exec_run"], "--paper-dir", job["paper_dir"], "--submission-dir", judged]
        for cat in EXEC_CATEGORIES:
            args += ["--category", cat]
        if (g.get("result") or {}).get("quick"):
            args += ["--quick"]
            g["judged_quick"] = True  # 화면에 'QUICK=1 기준'은 검증기가 이 사실을 알았을 때만 쓴다
        if multi:
            args += ["--global-queue"]
            if job.get("mock"):
                args += ["--mock"]
        k8s.create_job("task-generator", k8s.job_name("gen", g["exec_run"]), args)
        g.update(status="judging", judge_step="gen", judge_started_at=time.time())
        busy["judge"] = int(busy["judge"]) + 1
        store.add_event(job, "실행 기록으로 실행·결과 항목 검증을 시작했습니다")

    elif st == "judging":
        multi = os.environ.get("MULTI_RUN_JUDGE", "1") == "1"
        r = redis()
        run = g["exec_run"]
        if g.get("judge_step") == "gen":
            kstate, detail = k8s.job_state(k8s.job_name("gen", run))
            if kstate == "succeeded" or (kstate == "missing" and r.exists(k(run, "total"))):
                if not multi:
                    k8s.assign_workers(run, bool(job.get("mock")))
                g["judge_step"] = "scoring"
            elif kstate in ("failed", "missing"):
                _end(job, "done", "실행·결과 항목을 검증하지 못했습니다(검증 항목 생성 실패).")
            return
        if r.get(k(run, "aborted")):
            _end(job, "done", "Claude 사용 한도에 걸렸거나 인증에 실패해 실행·결과 항목 검증을 멈췄습니다.")
            return
        total = r.get(k(run, "total"))
        if total is None:
            _end(job, "done", "작업 큐가 초기화되어 실행·결과 항목 검증을 이어갈 수 없습니다.")
            return
        mock = "1" if job.get("mock") else "0"
        if not multi and k8s.worker_run() != (run, mock):
            k8s.assign_workers(run, bool(job.get("mock")))
        done = r.hlen(k(run, "results"))
        if done >= int(total):
            _seen.pop(run, None)
            k8s.create_job("analyze", k8s.job_name("analyze", run),
                           ["--run", run, "--label", f"web {job['id']} gpu {g['n']}, {total} tasks"])
            g["status"] = "analyze"
            return
        if llm_paused_until(r):  # Claude 사용 한도로 워커가 쉬는 중: 멈춘 것이 아니다
            _seen[run] = (done, time.time())
            return
        seen, since = _seen.get(run, (-1, time.time()))
        if done != seen:
            _seen[run] = (done, time.time())
        elif time.time() - since > JUDGE_STALL_SEC:
            _seen.pop(run, None)
            try:
                r.set(k(run, "aborted"), "stalled")
            except Exception:
                pass
            _end(job, "done", f"실행·결과 항목 검증이 {JUDGE_STALL_SEC / 60:.0f}분 동안 진행되지 않아 멈췄습니다.")

    elif st == "analyze":
        kstate, detail = k8s.job_state(k8s.job_name("analyze", g["exec_run"]))
        path = store.RESULTS / f"{g['exec_run']}.json"
        if kstate == "succeeded" or (kstate == "missing" and path.exists()):
            leaves = json.loads(path.read_text()).get("leaves", {})
            ok = [v for v in leaves.values() if "error" not in v]
            g["exec_score"] = {"passed": sum(v["score"] for v in ok), "judged": len(ok), "errors": len(leaves) - len(ok)}
            records.after_exec_judge(job)
            _end(job, "done", "")
            s = g["exec_score"]
            store.add_event(job, f"실행·결과 항목 검증을 마쳤습니다: {s['judged']}개 중 {s['passed']}개 충족")
        elif kstate in ("failed", "missing"):
            _end(job, "done", "실행·결과 항목 검증 결과를 정리하지 못했습니다.")


_step_errors: dict[str, int] = {}
MAX_STEP_ERRORS = int(os.environ.get("MAX_STEP_ERRORS", "120"))


def _signature(job: dict) -> tuple:
    """이것이 바뀌면 DB에 저장한다(orchestrator._signature와 같은 생각: 사용 한도 대기와 그 시각도 넣는다)."""
    w = job["gpu"].get("quota_wait")
    return state(job), job["gpu"].get("judge_step"), ("wait", w.get("until")) if w else None


def tick(busy: dict) -> None:
    jobs = active_jobs()
    busy.setdefault("gpu", sum(1 for j in jobs if state(j) == "running"))
    for job in jobs:
        before = _signature(job)
        try:
            step(job, busy)
            _step_errors.pop(job["id"], None)
        except Exception as e:  # 쿠버네티스·Redis 일시 오류: 다음 차례에 다시 한다
            log.exception("gpu step failed for job %s", job["id"])
            n = _step_errors[job["id"]] = _step_errors.get(job["id"], 0) + 1
            if n < MAX_STEP_ERRORS:
                continue
            _step_errors.pop(job["id"], None)
            _end(job, "failed", f"GPU 단계 진행 중 같은 오류가 반복되었습니다: {type(e).__name__}: {e}")
        if _signature(job) != before:
            store.save(job)
            _save_run(job)
            log.info("job %s gpu → %s", job["id"], state(job))
