"""작업 진행: 몇 초마다 실행 중인 작업을 한 단계씩 앞으로 보낸다.

[prepare_wait → prepare(논문 준비 Job)] → queued → agent(P1~P5 Job) → judge_wait
  → judge(작업 생성 Job, 워커 배정, 채점) → analyze(집계 Job)
  → [repair_wait → repair(자동 수정 Job) → judge_wait → judge → analyze(고친 코드 전체 재검증)] × 최대 MAX_REPAIR_ROUNDS → done
- 자동 수정은 RePro(arXiv 2508.16671)처럼 '검증 → 고치기 → 다시 검증'을 되풀이한다. 첫 검증에서 미충족 항목이 있으면
  시작하고, 다시 검증한 점수가 올랐고 미충족 항목이 남았으면 한 바퀴 더 돈다(최대 MAX_REPAIR_ROUNDS바퀴).
  점수가 내려간 바퀴는 코드를 그 바퀴 전으로 되돌리고 그 전 결과로 마친다.
  수정이나 재검증이 실패하면 작업을 실패로 두지 않고 마지막으로 검증을 마친 코드와 그 결과로 마친다.
- 논문 준비는 PDF를 올렸거나 채점 기준 없이 올렸을 때만 한다(PDF → markdown, 채점 기준 자동 생성).
  PDF이고 내용으로 맞춰 볼 논문이 있으면(prepare_match) 먼저 글로만 바꾸고, 내용이 같은 논문의 채점 기준이 있으면
  그것을 쓰고, 없으면 두 번째 Job(이름 끝 r2)에서 설계한다(web/paper_match.py, records.find_same_content).
- 에이전트 Job은 동시에 MAX_AGENT_JOBS개까지 돌린다.
- 검증은 MAX_JUDGE_JOBS개 작업까지 동시에 한다. judge 워커가 작업들을 돌아가며 한 항목씩 채점하므로
  (judge/worker.py 라운드 로빈) 뒤에 들어온 작업도 바로 진행되고, 아래 '멈춤' 판정에 걸리지 않는다.
- Claude 구독 사용량(web/usage_limit.py): 시작 기준을 넘으면 LLM을 쓰는 단계를 시작하지 않고 '사용 한도 대기'로 둔다.
  진행 중인 단계가 한도에 걸리면 실패로 두지 않는다. 논문 준비·코드 작성·코드 고치기 Job은 그 단계를 처음부터 다시
  하도록 대기로 돌려놓고(끝낸 부분은 각 단계가 건너뛴다), 검증은 워커가 쉬었다가 남은 항목을 이어서 채점한다.
상태는 DB(jobs 테이블)에 있다. 웹 Pod가 다시 떠도 이어서 진행한다.
단계가 끝나면 records가 LLM 호출, 채점 기준, 검증 결과를 DB에 적고, 끝난 작업은 S3에 올린다.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from judge.common import connect, expire_run, k, llm_paused_until, pause_llm
from safety.untrusted import scan_code
from web import blob, gpu, k8s, records, scoring, store, usage_limit

log = logging.getLogger("orchestrator")
MAX_AGENT_JOBS = int(os.environ.get("MAX_AGENT_JOBS", "3"))
MAX_PREPARE_JOBS = int(os.environ.get("MAX_PREPARE_JOBS", "3"))
MAX_JUDGE_JOBS = int(os.environ.get("MAX_JUDGE_JOBS", "4"))
MULTI_RUN_JUDGE = os.environ.get("MULTI_RUN_JUDGE", "1") == "1"
# 미충족 항목이 있으면 judge의 이유를 근거로 코드를 고치고 다시 검증한다. 최대 바퀴 수(0이면 끈다)
MAX_REPAIR_ROUNDS = int(os.environ.get("MAX_REPAIR_ROUNDS", "3"))
# 채점 결과가 이 시간 동안 하나도 늘지 않으면 멈춘 것으로 본다(워커 Pod가 없거나 이미지 문제 등).
# 한 항목은 claude-bridge 제한 시간(600초)과 재시도를 합쳐도 이보다 짧다.
JUDGE_STALL_SEC = float(os.environ.get("JUDGE_STALL_SEC", "1800"))
# 같은 작업에서 예외가 이 횟수만큼 연달아 나면(약 10분) 실패로 끝낸다. 일시적인 쿠버네티스·Redis 오류는 그 전에 풀린다.
MAX_STEP_ERRORS = int(os.environ.get("MAX_STEP_ERRORS", "120"))
_redis = None
_judge_seen: dict[str, tuple[int, float]] = {}  # job id → (마지막으로 본 결과 수, 그때 시각). 웹 Pod가 다시 뜨면 새로 잰다
_step_errors: dict[str, int] = {}
RATE_LIMIT_HINTS = ("rate limit", "ratelimit", "429")
# agent/llm.py가 Claude 구독 사용 한도에 걸렸을 때 로그에 남기는 표시(agent/llm.py의 QUOTA_MARK와 같은 값)
QUOTA_MARK = "LLM_QUOTA_EXCEEDED"
# 한 작업이 사용 한도 때문에 단계를 다시 시작하는 최대 횟수. 넘으면 예전처럼 실패로 끝낸다(잘못 판단해 끝없이 도는 일을 막는다)
MAX_QUOTA_RESUMES = int(os.environ.get("MAX_QUOTA_RESUMES", "20"))
# 사용 한도 때문에 한 번에 기다리는 최대 시간. 7일 창보다 길게 둔다. 넘으면 실패로 끝낸다(풀리지 않는 거절을 끝없이 기다리지 않게)
QUOTA_MAX_WAIT_SEC = float(os.environ.get("QUOTA_MAX_WAIT_SEC", str(8 * 24 * 3600)))


def redis():
    global _redis
    if _redis is None:
        _redis = connect()
    return _redis


def _sfx(job: dict) -> str:
    """관리자가 다시 시도하거나 사용 한도가 풀려 단계를 다시 시작하면 쿠버네티스 Job 이름을 바꾼다
    (실패한 예전 Job과 이름이 겹치지 않게)."""
    return (f"t{job['retries']}" if job.get("retries") else "") + (f"q{job['quota_resumes']}" if job.get("quota_resumes") else "")


def prepare_job(job: dict) -> str:
    # PDF를 글로 바꾼 뒤 채점 기준을 따로 설계하면(내용이 같은 논문을 못 찾았을 때) 두 번째 Job은 이름 끝에 r2를 붙인다
    return k8s.job_name("prepare", job["id"] + _sfx(job) + ("r2" if job.get("prepare_round") == 2 else ""))


def agent_job(job: dict) -> str:
    return k8s.job_name("agent", job["id"] + _sfx(job))


def _round(job: dict) -> int:
    """지금 몇 번째 수정 바퀴인가(1부터)."""
    return int((job.get("repair") or {}).get("round") or 1)


def repair_job(job: dict) -> str:
    rnd = _round(job)
    return k8s.job_name("repair", job["id"] + _sfx(job) + (f"n{rnd}" if rnd > 1 else ""))


def gen_job(job: dict) -> str:
    return k8s.job_name("gen", job["judge_run"])


def analyze_job(job: dict) -> str:
    return k8s.job_name("analyze", job["judge_run"])


def _save_log(job: dict, name: str, filename: str) -> None:
    text = k8s.job_logs(name, tail=300)
    if text:
        d = store.job_dir(job["id"])  # 예제 논문으로 만든 작업은 폴더가 아직 없을 수 있다
        d.mkdir(parents=True, exist_ok=True)
        (d / filename).write_text(text)


def _expire_run(run: str | None) -> None:
    if not run:
        return
    try:
        expire_run(redis(), run)
    except Exception:
        log.debug("failed to set TTL on Redis keys for run %s", run, exc_info=True)


def _stop_run(run: str | None, why: str) -> None:
    """워커가 이 run의 남은 항목을 채점하지 않게 표시한다. 이미 적힌 이유(stalled, 한도 초과 등)는 그대로 둔다."""
    if not run or not MULTI_RUN_JUDGE:
        return
    try:
        redis().set(k(run, "aborted"), why, nx=True)
    except Exception:
        log.debug("failed to mark run %s aborted", run, exc_info=True)


def _llm_ok(job: dict, busy: dict, what: str) -> bool:
    """LLM을 쓰는 단계(what)를 지금 시작해도 되는가. Claude 사용량이 기준을 넘었으면 '사용 한도 대기'로 표시하고 False.
    표시를 지우는 일은 _quota_housekeeping이 한다(빈 자리를 기다리느라 이 함수가 불리지 않아도 지워지게)."""
    g = busy.get("llm") or usage_limit.OPEN
    if g["start"]:
        return True
    w = job.get("quota_wait")
    job["quota_wait"] = {"kind": "start", "since": (w or {}).get("since") or time.time(), "until": g["until"],
                         "reason": g["reason"], "what": what}
    if not w or w.get("what") != what:
        store.add_event(job, f"{g['reason']}. {what} 단계는 {usage_limit.fmt_kst(g['until'])} 이후에 시작합니다")
    return False


def _quota_housekeeping(job: dict, busy: dict) -> bool:
    """사용 한도 대기 표시를 정리한다. 한도가 풀렸으면 지우고, 너무 오래 기다렸으면 실패로 끝낸다(그러면 True).
    kind start: 단계를 시작하려고 기다림(사용량 기준이 풀리면 지운다). kind pause: 검증 중에 워커가 쉼(쉼이 끝나면 지운다)."""
    w = job.get("quota_wait")
    if not w:
        return False
    if time.time() - (w.get("since") or time.time()) > QUOTA_MAX_WAIT_SEC:
        _fail(job, f"Claude 사용 한도가 {QUOTA_MAX_WAIT_SEC / 86400:.0f}일 넘게 풀리지 않아 작업을 멈췄습니다",
              w.get("reason") or "")
        return True
    g = busy.get("llm") or usage_limit.OPEN
    if w.get("kind") == "pause":
        try:
            paused = llm_paused_until(redis())
        except Exception:  # Redis를 잠시 못 읽으면 표시를 그대로 둔다
            return False
        if not paused:
            job.pop("quota_wait")
            store.add_event(job, "Claude 사용 한도 쉼이 끝나 검증을 이어서 합니다")
    elif g["start"]:
        job.pop("quota_wait")
        store.add_event(job, f"Claude 사용량이 기준 아래로 내려갔습니다. 차례가 오면 {w.get('what', '다음')} 단계를 시작합니다")
    return False


def _quota_stop(job: dict, busy: dict, job_name: str, stage: str, what: str) -> bool:
    """Job이 Claude 사용 한도에 걸려 멈췄으면 실패로 두지 않고 stage(대기)로 돌려놓는다. 그렇게 했으면 True.
    다시 시작하면 그 단계가 끝낸 부분(분석, 쓴 파일, 채점 기준 단계별 답, 고치기 계획)은 건너뛴다."""
    logs = k8s.job_logs(job_name, tail=80)
    n = int(job.get("quota_resumes") or 0)
    if QUOTA_MARK not in logs or n >= MAX_QUOTA_RESUMES:
        return False
    m = re.search(QUOTA_MARK + r" resets_at=(\d+)", logs)
    # 시각을 모르거나 이미 지났으면(낡은 값) 조금 기다렸다가 다시 본다. 바로 다시 시작해 재시작 횟수를 써 버리지 않게
    until = usage_limit.future_or_none(float(m.group(1)) if m else None) or time.time() + usage_limit.UNKNOWN_RESET_SEC
    try:  # 브리지가 다시 떠서 사용량을 잊어도 그 시각까지는 아무 단계도 시작하지 않게 한다
        pause_llm(redis(), until, f"{what} 단계가 Claude 사용 한도에 걸림")
    except Exception:
        log.warning("job %s: could not set the LLM pause key", job["id"], exc_info=True)
    reason = "Claude 사용 한도에 걸렸습니다"
    # 이번 차례에 뒤에 오는 작업도 바로 막는다(다음 차례의 판단을 기다리지 않게)
    busy["llm"] = {**(busy.get("llm") or usage_limit.OPEN), "start": False, "until": until, "reason": reason}
    job.update(stage=stage, quota_resumes=n + 1,
               quota_wait={"kind": "start", "since": time.time(), "until": until, "reason": reason, "what": what})
    store.add_event(job, f"{what} 중 Claude 사용 한도에 걸렸습니다. 한도가 다시 채워지면({usage_limit.fmt_kst(until)}) "
                         "끝낸 부분은 건너뛰고 이 단계를 이어서 합니다")
    return True


def _scan_code(job: dict) -> None:
    """만든 코드의 안전 점검(safety/untrusted.py, LLM을 부르지 않는다). 결과는 작업 화면·보고서에 보이고, 위험한 명령이
    있으면 GPU 실행을 막는다. 사용자는 이 코드를 내려받아 자기 컴퓨터에서 실행하기 때문이다."""
    try:
        job["safety"] = scan_code(Path(job["submission_dir"]))
    except Exception:
        log.warning("job %s: code scan failed", job["id"], exc_info=True)
        return
    s = job["safety"]
    if s["high"]:
        store.add_event(job, f"안전 점검: 만든 코드에서 위험해 보이는 명령 {s['high']}개를 찾았습니다. 실행하기 전에 확인해 주세요")


def _fail(job: dict, message: str, detail: str = "") -> None:
    if job["stage"] in ("judge", "analyze"):
        _stop_run(job.get("judge_run"), "failed: " + message)  # 실패한 작업의 남은 항목에 LLM을 더 쓰지 않는다
    if any(h in detail.lower() for h in RATE_LIMIT_HINTS):
        message += " (Claude 사용 한도에 걸린 것으로 보입니다. 한도가 풀린 뒤 새 작업으로 다시 시작해 주세요.)"
    job.pop("quota_wait", None)
    job.update(status="failed", failed_stage=job["stage"], error=message,
               error_detail=detail.strip()[-4000:], finished_at=time.time())
    _expire_run(job.get("judge_run"))
    store.add_event(job, message)


def _rejudging(job: dict) -> bool:
    return bool((job.get("repair") or {}).get("rejudge"))


def _wants_repair(job: dict, score: dict) -> bool:
    return (MAX_REPAIR_ROUNDS > 0 and not job.get("repair") and not job.get("mock") and not job.get("skip_agent")
            and score["judged"] > score["passed"])


def _finish(job: dict, score: dict, text: str = "검증을 마쳤습니다") -> None:
    job.pop("quota_wait", None)
    job.update(stage="done", status="done", finished_at=time.time(), score=score)
    _expire_run(job.get("judge_run"))
    rep = job.get("repair") or {}
    if rep.get("first_run") and rep.get("first_run") != job.get("judge_run"):
        _expire_run(rep["first_run"])
    store.add_event(job, text)


def _value(score: dict) -> float:
    """바퀴끼리 비교할 점수: 가중치 점수, 없으면 충족 비율."""
    if score.get("weighted") is not None:
        return float(score["weighted"])
    return score["passed"] / score["judged"] if score.get("judged") else 0.0


def _keep_round(job: dict, keep: int, message: str, detail: str = "", undone: bool = False) -> None:
    """keep번째 바퀴까지 검증을 마친 코드와 그 결과로 마친다(0이면 고치기 전 코드와 첫 검증 결과).
    그 뒤 바퀴에서 바뀐 코드는 그 바퀴를 시작할 때 남긴 사본으로 되돌린다."""
    rep = job["repair"]
    src = (records.agent_dir(job) / "submission_before_repair" if keep == 0
           else records.repair_dir(job, keep + 1) / "submission_start")
    sub = Path(job["submission_dir"])
    if src.is_dir():
        shutil.rmtree(sub, ignore_errors=True)
        shutil.copytree(src, sub)
    rounds = [r for r in rep.get("rounds") or [] if r["round"] <= keep]
    run, score = (rounds[-1]["run"], rounds[-1]["score"]) if rounds else (rep["first_run"], rep["before"])
    for r in [*(rep.get("rounds") or []), {"run": rep.get("run")}]:
        if r.get("run") and r["run"] != run:
            _expire_run(r["run"])
    rep.update(rejudge=False, kept=keep, after=score if keep else None, note=message)
    if undone or keep == 0:
        rep.update(undone=keep == 0, error=message, error_detail=detail.strip()[-2000:])
    job["judge_run"] = run
    _finish(job, score, message)
    if keep == 0:
        records.after_judge(job)
    records.after_rejudge(job)


def _undo_repair(job: dict, message: str, detail: str = "") -> None:
    """자동 수정이나 재검증이 실패했다: 이번 바퀴 전 코드(마지막으로 검증을 마친 코드)와 그 결과로 마친다."""
    _keep_round(job, _round(job) - 1, message, detail, undone=True)


def _undo_text(job: dict) -> str:
    rnd = _round(job)
    return "고치기 전 코드와 첫 검증 결과로 마칩니다" if rnd == 1 else f"{rnd - 1}번째 수정 결과로 마칩니다"


def _after_rejudge(job: dict, score: dict) -> None:
    """k번째 바퀴의 재검증이 끝났다: 점수가 내려갔으면 되돌리고, 올랐고 미충족이 남았으면 한 바퀴 더 고친다."""
    rep = job["repair"]
    rnd = _round(job)
    prev = rep["rounds"][-1]["score"] if rep.get("rounds") else rep["before"]
    rep.setdefault("rounds", []).append({"round": rnd, "run": job["judge_run"], "score": score,
                                         "changed": rep.get("changed") or []})
    rep["rejudge"] = False
    text = f"{rnd}번째 수정 뒤 다시 검증을 마쳤습니다: 충족 {prev['passed']}/{prev['judged']} → {score['passed']}/{score['judged']}"
    if _value(score) < _value(prev):
        store.add_event(job, text)
        _keep_round(job, rnd - 1, f"{rnd}번째 수정 뒤 점수가 내려가서 코드를 되돌리고 "
                    + ("첫 검증 결과로 마칩니다" if rnd == 1 else f"{rnd - 1}번째 수정 결과로 마칩니다"))
        return
    records.after_rejudge(job)
    if rnd < MAX_REPAIR_ROUNDS and score["judged"] > score["passed"] and _value(score) > _value(prev):
        rep["round"] = rnd + 1
        job.update(stage="repair_wait", score=score)
        store.add_event(job, f"{text}. 남은 미충족 {score['judged'] - score['passed']}개로 한 번 더 고칩니다")
        return
    rep["after"] = score
    _finish(job, score, text)


def _judge_fail(job: dict, message: str, detail: str = "") -> None:
    """검증 단계의 실패. 고친 코드를 다시 검증하던 중이면 작업 전체를 실패로 두지 않는다."""
    if _rejudging(job):
        _judge_seen.pop(job["id"], None)
        _stop_run(job.get("judge_run"), "failed: " + message)
        _undo_repair(job, f"{message}. {_undo_text(job)}", detail)
    else:
        _fail(job, message, detail)


def _score(job: dict) -> dict:
    """충족·검증 항목 수와 채점 기준 트리의 가중치로 계산한 점수(web/scoring.py)."""
    data = json.loads((store.RESULTS / f"{job['judge_run']}.json").read_text())
    return scoring.run_score(job["paper_dir"], data["leaves"])


def _same_content_rubric(job: dict) -> bool:
    """PDF를 글로 바꿨다: 파일은 다르지만 내용이 같은 논문의 채점 기준이 있으면 그것을 쓴다(records.find_same_content)."""
    paper_dir = Path(job["paper_dir"])
    try:
        add = paper_dir / "addendum.md"
        match = records.find_same_content(job.get("file_paper_id") or job["paper_id"], (paper_dir / "paper.md").read_text(),
                                          scope=records.scope_sha(add.read_text() if add.is_file() else None))
    except Exception:  # 찾다가 난 오류로 작업을 멈추지 않는다: 기준을 새로 설계한다
        log.exception("job %s: same-content lookup failed", job["id"])
        return False
    if match is None:
        return False
    records.use_rubric(job, match.rubric, paper_dir)
    job.update(paper_id=match.paper_id, rubric_auto=False)
    first = records.get_paper(match.paper_id)
    if first is not None and first.title:
        # 글로만 바꾼 PDF의 제목은 첫 제목줄이라 'Abstract' 같은 것이 되기 쉽다. 같은 논문의 제목(설계할 때 LLM이 읽은 것)을 쓴다
        meta_path = paper_dir / "meta.json"
        meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
        meta_path.write_text(json.dumps({**meta, "title": first.title}, ensure_ascii=False))
    store.add_event(job, records.same_content_note(match))
    return True


def _finish_prepare(job: dict) -> None:
    """논문 준비가 끝났다: 제목과 검증할 항목 수를 정한다."""
    paper_dir = Path(job["paper_dir"])
    meta_path = paper_dir / "meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    if meta.get("title"):
        job["title"] = meta["title"]
    elif (paper_dir / "paper.md").exists():
        job["title"] = store.paper_title(paper_dir / "paper.md")
    total, code_dev = store.count_leaves(paper_dir / "rubric.json")
    store.plan_judging(job, total, code_dev)
    if job.get("rubric_auto"):
        sections = len(json.loads((paper_dir / "rubric.json").read_text()).get("sub_tasks", []))
        text = f"채점 기준을 설계했습니다: {sections}개 영역, {total}개 항목 (코드 구현 {code_dev}개)"
        if meta.get("evidence_total"):
            job["evidence"] = {"found": meta["evidence_found"], "total": meta["evidence_total"]}
            text += (f". 항목마다 단 논문 근거 문장(서로 다른 문장 {meta['evidence_total']}개) 중 "
                     f"{meta['evidence_found']}개를 원문에서 그대로 찾았습니다")
        store.add_event(job, text)
    store.add_event(job, "논문 준비를 마쳤습니다")


def _no_experiments(paper_dir: Path) -> str:
    """자동 설계한 채점 기준에 실행(Code Execution) 항목이 하나도 없으면(서베이, 이론, 입장 논문) 그 이유. 아니면 빈 문자열.
    실행할 것이 없는데 결과 확인 항목만 있는 기준(서베이: 문헌의 수치를 옮겨 적는 항목)도 같은 경우로 본다.
    이런 논문은 재현할 실험이 없어서 코드를 쓰고 검증해도 의미가 없다. 2026-12 측정에서 서베이 논문 하나가 코드 구현 항목
    149개를 만들고 약 2,900만 토큰을 썼다. 논문 준비 단계의 LLM이 이미 판단한 결과(채점 기준)를 그대로 쓰므로 추가 비용이 없다.
    사람이 준 채점 기준(PaperBench 예제 등)은 건드리지 않는다."""
    try:
        meta = json.loads((paper_dir / "meta.json").read_text())
        root = json.loads((paper_dir / "rubric.json").read_text())
    except (OSError, ValueError):
        return ""
    if not meta.get("rubric_generated"):
        return ""
    cats: dict[str, int] = {}

    def walk(n: dict) -> None:
        kids = n.get("sub_tasks") or []
        if not kids:
            cats[n.get("task_category") or ""] = cats.get(n.get("task_category") or "", 0) + 1
        for c in kids:
            walk(c)
    walk(root)
    if cats.get("Code Execution", 0) > 0:
        return ""
    reasons = "; ".join(f"{x.get('part', '')}: {x.get('reason', '')}" for x in root.get("out_of_scope") or [])[:600]
    return ("이 논문에는 코드로 다시 해 볼 실험이 없어 재현 작업을 멈췄습니다(채점 기준에 코드를 실행해 확인할 항목이 0개). "
            "서베이, 이론, 입장 논문은 재현 대상이 아닙니다." + (f" 채점 기준을 설계할 때 뺀 부분: {reasons}" if reasons else ""))


def _cancel(job: dict) -> None:
    """웹에서 취소를 요청했다: 이 작업의 쿠버네티스 Job을 지우고 judge 워커를 놓아준다.
    코드를 고치던 중이면 고치기 전 코드와 첫 검증 결과로 마친다(그 Pod가 완전히 멈춘 뒤에 되돌린다)."""
    by = job["cancel_requested"]
    names = [prepare_job(job), agent_job(job), repair_job(job), gen_job(job), analyze_job(job)]
    for name in names:
        k8s.delete_job(name)
    if job["stage"] == "repair" and k8s.pods_alive(repair_job(job)):
        return  # 다음 차례에 다시 본다
    if job["stage"] in ("judge", "analyze"):
        if MULTI_RUN_JUDGE:
            try:
                redis().set(k(job["judge_run"], "aborted"), f"cancelled by {by}")
            except Exception:
                log.debug("failed to mark aborted on cancel for %s", job["judge_run"], exc_info=True)
        elif k8s.worker_run()[0] == job["judge_run"]:
            k8s.assign_workers("idle", False)
    _judge_seen.pop(job["id"], None)
    job.pop("cancel_requested", None)
    job["cancel_requested_done"] = by
    if job["stage"] in ("repair_wait", "repair") or _rejudging(job):
        _undo_repair(job, f"{by}님이 코드 수정을 취소해 {_undo_text(job)}")
        return
    job.pop("quota_wait", None)
    job.update(status="cancelled", failed_stage=job["stage"], error=f"{by}님이 작업을 취소했습니다",
               finished_at=time.time())
    _expire_run(job.get("judge_run"))
    store.add_event(job, job["error"])


def step(job: dict, busy: dict) -> None:
    if job.get("cancel_requested"):
        _cancel(job)
        return
    if _quota_housekeeping(job, busy):
        return
    stage = job["stage"]

    if stage == "prepare_wait":
        if busy["prepare"] >= MAX_PREPARE_JOBS:
            return
        # prepare_match: PDF를 글로만 바꾸고, 내용이 같은 논문의 채점 기준이 없을 때 다음 Job에서 설계한다
        make_rubric = job.get("rubric_auto") and not job.get("prepare_match")
        if make_rubric and not _llm_ok(job, busy, "채점 기준 설계"):
            return
        args = (["--paper-dir", job["paper_dir"]] + (["--make-rubric"] if make_rubric else [])
                + (["--markdown-only"] if job.get("prepare_match") else []))
        k8s.create_job("prepare", prepare_job(job), args)
        busy["prepare"] += 1
        job.update(stage="prepare", prepare_started_at=time.time())
        what = [x for x, on in (("PDF 읽기", job.get("prepare_pdf")), ("채점 기준 설계", make_rubric)) if on]
        store.add_event(job, f"논문 준비를 시작했습니다 ({', '.join(what)})")

    elif stage == "prepare":
        state, detail = k8s.job_state(prepare_job(job))
        paper_dir = Path(job["paper_dir"])
        ready = (paper_dir / "paper.md").exists() and (paper_dir / "meta.json").exists() \
            and ((paper_dir / "rubric.json").exists() or bool(job.get("prepare_match")))
        if state == "succeeded" or (state == "missing" and ready):
            _save_log(job, prepare_job(job), "prepare.log")
            if job.pop("prepare_match", False) and not _same_content_rubric(job):
                job.update(stage="prepare_wait", prepare_pdf=False, prepare_round=2)
                store.add_event(job, "전에 받은 논문 가운데 내용이 같은 논문이 없어 채점 기준을 새로 설계합니다")
                return
            _finish_prepare(job)
            job.update(stage="queued", prepare_finished_at=time.time())
            records.after_prepare(job)
            why = _no_experiments(paper_dir)
            if why:
                _fail(job, why)
        elif state == "failed":
            _save_log(job, prepare_job(job), "prepare.log")
            if _quota_stop(job, busy, prepare_job(job), "prepare_wait", "채점 기준 설계"):
                return
            reason_file = paper_dir / "prepare_error.txt"  # agent.prepare가 남긴 사용자용 실패 이유
            reason = reason_file.read_text().strip() if reason_file.exists() else ""
            _fail(job, reason or "논문을 준비하지 못했습니다", detail + "\n" + k8s.job_logs(prepare_job(job), tail=30))
        elif state == "missing":
            _fail(job, "논문 준비 Job을 찾을 수 없습니다")

    elif stage == "queued":
        if job.get("skip_agent"):
            job["stage"] = "judge_wait"
            store.add_event(job, "기존 제출물을 쓰므로 코드 작성 단계를 건너뜁니다")
        elif busy["agent"] < MAX_AGENT_JOBS and _llm_ok(job, busy, "코드 작성"):
            args = ["--run-id", job["id"], "--paper-dir", job["paper_dir"]]
            prof = job.get("runtime_profile")
            if prof and prof != "pytorch-gpu":
                args += ["--profile", prof]
            k8s.create_job("agent-run", agent_job(job), args)
            job.update(stage="agent", agent_started_at=time.time())
            busy["agent"] += 1
            store.add_event(job, "코드 작성을 시작했습니다")

    elif stage == "agent":
        state, detail = k8s.job_state(agent_job(job))
        done_file = store.RESULTS / f"agent_run_{job['id']}.json"
        if state == "succeeded" or (state == "missing" and done_file.exists()):
            _save_log(job, agent_job(job), "agent.log")
            job.update(stage="judge_wait", agent_finished_at=time.time())
            store.add_event(job, "코드 작성을 마쳤습니다")
            _scan_code(job)
            records.after_agent(job)
        elif state == "failed":
            _save_log(job, agent_job(job), "agent.log")
            if _quota_stop(job, busy, agent_job(job), "queued", "코드 작성"):
                return
            _fail(job, "코드 작성 단계에서 오류가 났습니다", detail + "\n" + k8s.job_logs(agent_job(job), tail=30))
        elif state == "missing":
            _fail(job, "코드 작성 Job을 찾을 수 없습니다")

    elif stage == "judge_wait":
        limit = MAX_JUDGE_JOBS if MULTI_RUN_JUDGE else 1
        if int(busy["judge"]) < limit and (job.get("mock") or _llm_ok(job, busy, "검증")):
            args = ["--run", job["judge_run"], "--paper-dir", job["paper_dir"], "--submission-dir", job["submission_dir"]]
            if job.get("judge_category"):
                args += ["--category", job["judge_category"]]
            if job.get("limit"):
                args += ["--limit", str(job["limit"])]
            if MULTI_RUN_JUDGE:
                args += ["--global-queue"]
                if job.get("mock"):
                    args += ["--mock"]
            k8s.create_job("task-generator", gen_job(job), args)
            busy["judge"] = int(busy["judge"]) + 1
            if _rejudging(job):
                job.update(stage="judge", judge_step="gen", rejudge_started_at=time.time())
                store.add_event(job, "고친 코드를 처음부터 다시 검증합니다")
            else:
                job.update(stage="judge", judge_step="gen", judge_started_at=time.time())
                store.add_event(job, "자동 검증을 시작했습니다")

    elif stage == "judge":
        r = redis()
        run = job["judge_run"]
        if job.get("judge_step") == "gen":
            state, detail = k8s.job_state(gen_job(job))
            if state == "succeeded" or (state == "missing" and r.exists(k(run, "total"))):
                _save_log(job, gen_job(job), "judge-tasks.log")
                if not MULTI_RUN_JUDGE:
                    k8s.assign_workers(run, bool(job.get("mock")))
                job["judge_step"] = "scoring"
            elif state in ("failed", "missing"):
                _judge_fail(job, "검증 항목을 만들지 못했습니다", detail + "\n" + k8s.job_logs(gen_job(job), tail=30))
            return
        aborted = r.get(k(run, "aborted"))
        if aborted and aborted.startswith("cancelled"):
            return  # 웹에서 방금 취소했다. 취소 처리(_cancel)는 DB의 취소 요청을 읽는 다음 차례에 한다
        if aborted:
            _judge_seen.pop(job["id"], None)
            _judge_fail(job, "Claude 사용 한도에 걸렸거나 인증에 실패해 검증을 멈췄습니다", aborted)
            return
        total = r.get(k(run, "total"))
        if total is None:
            _judge_seen.pop(job["id"], None)
            _judge_fail(job, "작업 큐가 초기화되어 검증을 이어갈 수 없습니다", "Redis의 채점 기록(AOF)이 지워졌습니다. 새 작업으로 다시 시작해 주세요.")
            return
        mock = "1" if job.get("mock") else "0"
        if not MULTI_RUN_JUDGE and k8s.worker_run() != (run, mock):
            # bootstrap.sh를 다시 돌리거나 k8s_run.sh를 쓰면 워커의 RUN_ID가 바뀐다. 다시 맡긴다.
            log.warning("job %s: workers were reassigned elsewhere, assigning back", job["id"])
            k8s.assign_workers(run, bool(job.get("mock")))
        done = r.hlen(k(run, "results"))
        if done >= int(total):
            _judge_seen.pop(job["id"], None)
            job.pop("quota_wait", None)  # 다 채점했다: 집계는 LLM을 쓰지 않는다
            label = f"web {job['id']}, {total} tasks" + (", mock" if job.get("mock") else "")
            k8s.create_job("analyze", analyze_job(job), ["--run", run, "--label", label])
            job["stage"] = "analyze"
            return
        # Claude 사용 한도로 워커가 쉬는 중: 멈춘 것이 아니다. 풀리면 남은 항목을 이어서 채점한다
        paused = llm_paused_until(r)
        if paused:
            _judge_seen[job["id"]] = (done, time.time())
            w = job.get("quota_wait")
            if not w or w.get("kind") != "pause":
                job["quota_wait"] = {"kind": "pause", "since": time.time(), "until": paused, "what": "검증",
                                     "reason": "Claude 사용 한도 때문에 검증을 잠시 쉽니다"}
                store.add_event(job, f"Claude 사용 한도 때문에 검증을 잠시 쉽니다. {usage_limit.fmt_kst(paused)}에 이어서 합니다"
                                     f" ({done}/{total} 항목 검증함)")
            else:
                w["until"] = paused
            return
        # 진행이 멈췄는지: 결과 수가 JUDGE_STALL_SEC 동안 그대로면 실패로 끝내 다음 작업이 기다리지 않게 한다
        seen, since = _judge_seen.get(job["id"], (-1, time.time()))
        if done != seen:
            _judge_seen[job["id"]] = (done, time.time())
        elif time.time() - since > JUDGE_STALL_SEC:
            _judge_seen.pop(job["id"], None)
            try:
                r.set(k(run, "aborted"), "stalled")
            except Exception:
                pass
            _judge_fail(job, f"자동 검증이 {JUDGE_STALL_SEC / 60:.0f}분 동안 진행되지 않아 멈췄습니다",
                  f"{done}/{total} 항목 검증 후 멈춤. judge-worker Pod 상태를 확인해 주세요 (kubectl -n paperbench get pods).")

    elif stage == "repair_wait":
        if busy["agent"] < MAX_AGENT_JOBS and _llm_ok(job, busy, "코드 고치기"):
            args = ["--run-id", job["id"], "--paper-dir", job["paper_dir"], "--results", f"results/{job['judge_run']}.json",
                    "--round", str(_round(job))]
            if job.get("judge_category"):
                args += ["--category", job["judge_category"]]
            k8s.create_job("agent-repair", repair_job(job), args)
            busy["agent"] += 1
            job["stage"] = "repair"
            job["repair"]["started_at"] = time.time()

    elif stage == "repair":
        state, detail = k8s.job_state(repair_job(job))
        summary_path = records.repair_dir(job, _round(job)) / "summary.json"
        rep = job["repair"]
        if state == "succeeded" or (state == "missing" and summary_path.exists()):
            _save_log(job, repair_job(job), "repair.log")
            s = json.loads(summary_path.read_text())
            rep.update(finished_at=time.time(), changed=s["changed_files"], reverted=s.get("reverted", []),
                       not_fixable=len(s.get("not_fixable", [])))
            records.after_repair(job)
            rnd = _round(job)
            if s["changed_files"]:
                run = f"{job['id']}r{rnd}"
                rep.update(rejudge=True, run=run)
                job.update(judge_run=run, stage="judge_wait")
                store.add_event(job, f"{rnd}번째 수정: 코드를 고쳤습니다(파일 {len(s['changed_files'])}개: {', '.join(s['changed_files'])})")
                _scan_code(job)
            elif rnd == 1:
                _finish(job, rep["before"], "코드를 고쳐서 충족할 수 있는 미충족 항목이 없어 첫 검증 결과로 마칩니다")
            else:
                _keep_round(job, rnd - 1, f"더 고칠 수 있는 미충족 항목이 없어 {rnd - 1}번째 수정 결과로 마칩니다")
        elif state in ("failed", "missing"):
            _save_log(job, repair_job(job), "repair.log")
            records.after_repair(job)
            # 한도에 걸렸으면 이 바퀴를 다시 한다(agent/repair.py가 바퀴를 시작할 때 코드로 되돌리고 시작한다)
            if state == "failed" and _quota_stop(job, busy, repair_job(job), "repair_wait", "코드 고치기"):
                return
            _undo_repair(job, "검증 결과로 코드를 고치다 오류가 나서 " + _undo_text(job),
                         detail + "\n" + k8s.job_logs(repair_job(job), tail=30))

    elif stage == "analyze":
        state, detail = k8s.job_state(analyze_job(job))
        done_file = store.RESULTS / f"{job['judge_run']}.json"
        if state == "succeeded" or (state == "missing" and done_file.exists()):
            score = _score(job)
            if score["judged"] == 0 and score["errors"]:
                errors = [v.get("error", "") for v in json.loads(done_file.read_text())["leaves"].values()][:5]
                _judge_fail(job, "모든 항목의 검증이 실패했습니다", "\n".join(errors))
                return
            if _rejudging(job):
                _after_rejudge(job, score)
            elif _wants_repair(job, score):
                job.update(stage="repair_wait", judge_finished_at=time.time(), score=score,
                           repair={"before": score, "first_run": job["judge_run"]})
                store.add_event(job, f"첫 검증을 마쳤습니다: {score['judged']}개 중 {score['passed']}개 충족. "
                                     f"미충족 {score['judged'] - score['passed']}개 항목과 그 이유를 근거로 코드를 고칩니다")
                records.after_judge(job)
            else:
                job["judge_finished_at"] = time.time()
                _finish(job, score)
                records.after_judge(job)
        elif state in ("failed", "missing"):
            _judge_fail(job, "검증 결과를 정리하지 못했습니다", detail + "\n" + k8s.job_logs(analyze_job(job), tail=30))


def _signature(job: dict) -> tuple:
    """이것이 바뀌면 DB에 저장한다. 사용 한도 대기와 다시 시작할 시각도 화면에 보이므로 넣는다."""
    w = job.get("quota_wait")
    return job["stage"], job["status"], job.get("judge_step"), ("wait", w.get("until")) if w else None


def tick() -> None:
    jobs = store.running_jobs()
    gpu_jobs = gpu.active_jobs()
    busy = {"prepare": sum(1 for j in jobs if j["stage"] == "prepare"),
            "agent": sum(1 for j in jobs if j["stage"] in ("agent", "repair")),
            # multi-run 모드에서는 MAX_JUDGE_JOBS개까지 동시에 검증한다
            "judge": sum(1 for j in jobs if j["stage"] in ("judge", "analyze")) + gpu.judge_count(gpu_jobs),
            "gpu": sum(1 for j in gpu_jobs if gpu.state(j) == "running" and gpu.profile_of(j).kind == "gpu"),
            "cpu": sum(1 for j in gpu_jobs if gpu.state(j) == "running" and gpu.profile_of(j).kind == "cpu")}
    try:  # Claude 사용량: 이번 차례에 LLM을 쓰는 단계를 시작해도 되는지 한 번 정한다(못 읽으면 막지 않는다)
        busy["llm"] = usage_limit.gate(redis())
    except Exception:
        log.warning("usage limit check failed; not holding work back", exc_info=True)
        busy["llm"] = usage_limit.OPEN
    for job in jobs:
        before = _signature(job)
        try:
            step(job, busy)
            _step_errors.pop(job["id"], None)
        except Exception as e:  # 쿠버네티스·Redis 일시 오류: 다음 차례에 다시 시도한다
            log.exception("job %s (stage %s)", job["id"], job["stage"])
            n = _step_errors[job["id"]] = _step_errors.get(job["id"], 0) + 1
            if n < MAX_STEP_ERRORS:
                continue
            # 계속 같은 예외가 나면(깨진 파일 등) 영원히 '진행 중'으로 두지 않고 실패로 끝낸다
            _step_errors.pop(job["id"], None)
            _fail(job, "작업을 진행하다 같은 오류가 계속 났습니다", f"{type(e).__name__}: {e}")
        if job["status"] in ("failed", "cancelled") and before[1] == "running":
            records.after_failure(job)
        if _signature(job) != before:
            if store.save_running(job):
                step_note = f" ({job['judge_step']})" if job["stage"] == "judge" and job.get("judge_step") else ""
                log.info("job %s → %s/%s%s", job["id"], job["status"], job["stage"], step_note)
            else:
                log.info("job %s was changed elsewhere (no longer running); this step is not saved", job["id"])
    gpu.tick(busy)
    if blob.enabled():
        for job in store.unarchived_jobs():
            if records.archive(job):
                store.patch(job["id"], archived_at=job["archived_at"])
                log.info("job %s archived to S3", job["id"])
