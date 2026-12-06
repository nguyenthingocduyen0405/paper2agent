"""화면에 보여 줄 값: 상태 이름, 단계, 에이전트 진행, 채점 진행, 결과, 보고서."""
from __future__ import annotations

import io
import json
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from judge.common import k
from judge.rubric import load_leaves
from web import gpu, k8s, orchestrator, records, scoring, store

KST = timezone(timedelta(hours=9))
AGENT_CALL_LIMIT = 50  # agent/llm.py의 MAX_CALLS
FINAL_FILES = ("requirements.txt", "reproduce.sh", "README.md")
STEP_LABELS = ("논문 준비", "코드 작성", "자동 검증", "결과")
STAGE_STEP = {"prepare_wait": 0, "prepare": 0, "queued": 1, "agent": 1, "judge_wait": 2, "judge": 2, "analyze": 2,
              "repair_wait": 2, "repair": 2, "done": 4}
STAGE_STATUS = {
    "prepare_wait": ("준비 대기", "wait"),
    "prepare": ("논문 준비 중", "run"),
    "queued": ("대기 중", "wait"),
    "agent": ("코드 작성 중", "run"),
    "judge_wait": ("검증 대기 중", "wait"),
    "judge": ("자동 검증 중", "run"),
    "analyze": ("결과 정리 중", "run"),
    "repair_wait": ("수정 대기 중", "wait"),
    "repair": ("코드 고치는 중", "run"),
}
REPAIR_DIFF_MAX = 200 * 1024


def fmt_time(t: float | None) -> str:
    return datetime.fromtimestamp(t, KST).strftime("%Y-%m-%d %H:%M") if t else ""


def fmt_bytes(n: float | None) -> str:
    if n is None:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def fmt_tokens(n: float | None) -> str:
    if not n:
        return "0"
    return f"{n / 1e6:.2f}M" if n >= 1e6 else (f"{n / 1e3:.0f}k" if n >= 1e3 else str(int(n)))


def fmt_duration(sec: float | None) -> str:
    if sec is None:
        return ""
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h >= 24:
        return f"{h // 24}일 {h % 24}시간"
    if h:
        return f"{h}시간 {m}분"
    if m:
        return f"{m}분 {s}초"
    return f"{s}초"


def elapsed(job: dict) -> float:
    return (job.get("finished_at") or time.time()) - job["created_at"]


def status_label(job: dict) -> tuple[str, str]:
    if job["status"] == "done":
        return "완료", "ok"
    if job["status"] == "failed":
        return "실패", "bad"
    if job["status"] == "cancelled":
        return "취소됨", "wait"
    if job.get("cancel_requested"):
        return "취소하는 중", "wait"
    return STAGE_STATUS.get(job["stage"], (job["stage"], "run"))


def steps(job: dict) -> list[dict]:
    cur = STAGE_STEP.get(job["stage"], 1)
    out = []
    for i, label in enumerate(STEP_LABELS):
        if i == 1 and job.get("skip_agent"):
            label = "코드 작성 (건너뜀)"
        if job["status"] == "done" or i < cur:
            state = "done"
        elif i == cur:
            state = "failed" if job["status"] in ("failed", "cancelled") else "current"
        else:
            state = "todo"
        out.append({"label": label, "state": state})
    return out


def is_shown(rel: Path) -> bool:
    """사용자에게 보여 줄 파일인가: 숨김 파일·폴더(.git, .DS_Store, ._*)와 __pycache__는 뺀다."""
    return not any(part.startswith(".") or part == "__pycache__" for part in rel.parts)


def files_in(sub: Path) -> list[dict]:
    if not sub.is_dir():
        return []
    out = []
    for p in sorted(sub.rglob("*")):
        if p.is_file() and is_shown(p.relative_to(sub)):
            size = p.stat().st_size
            out.append({"path": p.relative_to(sub).as_posix(), "size": size,
                        "size_label": f"{size / 1024:.1f} KB" if size >= 1024 else f"{size} B"})
    return out


def agent_progress(job: dict) -> dict | None:
    """run 폴더의 파일로 P1~P5 진행을 읽는다(에이전트는 단계마다 파일을 남긴다)."""
    if job.get("skip_agent"):
        return None
    run_dir = store.DATA / "agent_runs" / job["id"]
    sub = run_dir / "submission"
    plan = None
    try:
        plan = json.loads((run_dir / "plan.json").read_text())["files"]
    except (OSError, ValueError, KeyError):
        pass
    written = sum(1 for f in plan if (sub / f["path"]).exists()) if plan else 0
    final = [n for n in FINAL_FILES if (sub / n).exists()]
    finished = (store.RESULTS / f"agent_run_{job['id']}.json").exists()
    try:
        with (run_dir / "calls.jsonl").open() as f:
            calls = sum(1 for _ in f)
    except OSError:
        calls = 0
    raw = [
        ("P1", "논문 분석", (run_dir / "analysis.md").exists(), ""),
        ("P2", "코드 설계", plan is not None, f"파일 {len(plan)}개 계획" if plan else ""),
        ("P3", "코드 작성", bool(plan) and written >= len(plan), f"{written}/{len(plan)} 파일" if plan else ""),
        ("P4", "문법 점검과 수정", bool(final) or finished, ""),
        ("P5", "실행 안내 작성", finished, f"{len(final)}/{len(FINAL_FILES)} 파일" if final else ""),
    ]
    running = job["status"] == "running" and job["stage"] == "agent"
    failed = job["status"] == "failed" and job.get("failed_stage") == "agent"
    out, marked = [], False
    for code, label, done, detail in raw:
        if done:
            state = "done"
        elif not marked and (running or failed):
            state, marked = ("current" if running else "failed"), True
        else:
            state = "todo"
        out.append({"code": code, "label": label, "state": state, "detail": detail})
    return {"steps": out, "calls": calls, "call_limit": AGENT_CALL_LIMIT,
            "files": [f["path"] for f in files_in(sub)]}


def judge_progress(job: dict) -> dict | None:
    if job["stage"] not in ("judge", "analyze"):
        return None
    run = job["judge_run"]
    r = orchestrator.redis()
    total = int(r.get(k(run, "total")) or 0)
    results = [json.loads(v) for v in r.hvals(k(run, "results"))]
    ok = [x for x in results if "error" not in x]
    recent = [_with_verdict(dict(x), x) for x in sorted(ok, key=lambda x: x.get("finished_at", 0), reverse=True)[:5]]
    return {"total": total, "done": len(results), "passed": sum(x["score"] for x in ok),
            "pct": round(100 * len(results) / total) if total else 0, "recent": recent}


def leaf_evidence(job: dict) -> dict[str, dict]:
    """자동으로 설계한 채점 기준이면 리프 id → {"text": 논문 근거 문장, "found": 원문에서 찾았는가}."""
    try:
        root = json.loads((Path(job["paper_dir"]) / "rubric.json").read_text())
    except (OSError, ValueError):
        return {}
    out: dict[str, dict] = {}

    def walk(node: dict) -> None:
        if not node.get("sub_tasks"):
            if node.get("paper_evidence"):
                out[node["id"]] = {"text": node["paper_evidence"], "found": bool(node.get("evidence_found"))}
            return
        for child in node["sub_tasks"]:
            walk(child)

    walk(root)
    return out


# 3단계 판정: (화면 이름, 배지 색, 거르기 키). 3단계 판정 전의 결과(점수만 있음)는 1이면 충족, 0이면 미충족으로 본다
VERDICT = {"met": ("충족", "ok", "1"), "partial": ("부분 충족", "wait", "p"), "not_met": ("미충족", "bad", "0")}


def verdict_of(v: dict) -> str | None:
    if v.get("error"):
        return None
    if v.get("verdict") in VERDICT:
        return v["verdict"]
    return {1: "met", 0: "not_met"}.get(v.get("score"))


def _with_verdict(x: dict, v: dict) -> dict:
    """x에 판정(verdict), 화면 이름(v_label), 배지 색(v_cls), 거르기 키(v_key), 한 줄 요약(summary)을 붙인다."""
    vd = verdict_of(v)
    label, cls, key = VERDICT.get(vd, ("검증 오류", "other", "e"))
    x.update(verdict=vd, v_label=label, v_cls=cls, v_key=key, summary=(v.get("summary") or "").strip(),
             graded3=bool(v.get("verdict")))
    return x


def _scored_rows(job: dict, path: Path) -> list[dict]:
    """검증 결과 파일의 항목을 루브릭 순서로."""
    by_id = json.loads(path.read_text()).get("leaves", {})
    try:
        rubric = load_leaves(Path(job["paper_dir"]) / "rubric.json")
    except (OSError, ValueError, KeyError):
        rubric = []
    evidence = leaf_evidence(job)
    known = {leaf["id"] for leaf in rubric}
    ordered = [(leaf["id"], leaf["requirements"], by_id[leaf["id"]]) for leaf in rubric if leaf["id"] in by_id]
    ordered += [(lid, v.get("requirements", lid), v) for lid, v in by_id.items() if lid not in known]
    return [_with_verdict({"n": i + 1, "id": lid, "requirements": req, "score": v.get("score"), "reason": v.get("reason", ""),
                           "error": v.get("error"), "category": v.get("category"), "evidence": evidence.get(lid)}, v)
            for i, (lid, req, v) in enumerate(ordered)]


def results(job: dict) -> dict | None:
    """끝난 작업의 결과: 항목별 점수(루브릭 순서), 파일 목록."""
    path = store.RESULTS / f"{job['judge_run']}.json"
    if job["status"] != "done" or not path.exists():
        return None
    items = _scored_rows(job, path)
    rep = job.get("repair") or {}
    if rep.get("after") and rep.get("first_run"):
        before = _leaves(store.RESULTS / f"{rep['first_run']}.json")
        for x in items:
            x["before"] = (before.get(x["id"]) or {}).get("score")
    ok = [x for x in items if not x["error"]]
    passed = sum(x["score"] for x in ok)
    partial = sum(1 for x in ok if x["verdict"] == "partial")
    # 점수(score_pct): 채점 기준 트리의 가중치로 계산한 점수(web/scoring.py). pct는 충족 항목 수의 비율이다
    score_pct = scoring.pct(scoring.run_score(job["paper_dir"], _leaves(path)))
    before_pct = None
    if rep.get("after") and rep.get("first_run"):
        before_pct = scoring.pct(scoring.run_score(job["paper_dir"], _leaves(store.RESULTS / f"{rep['first_run']}.json")))
    # failed = 충족하지 못한 항목 전체(부분 충족 + 미충족). graded3: 3단계 판정으로 검증한 작업인가
    return {"rows": items, "judged": len(ok), "passed": passed, "failed": len(ok) - passed,
            "partial": partial, "unmet": len(ok) - passed - partial, "graded3": any(x["graded3"] for x in ok),
            "errors": len(items) - len(ok), "pct": round(100 * passed / len(ok)) if ok else 0,
            "score_pct": score_pct, "before_score_pct": before_pct,
            "files": files_in(Path(job["submission_dir"]))}


def _leaves(path: Path) -> dict:
    try:
        return json.loads(path.read_text()).get("leaves", {})
    except (OSError, ValueError):
        return {}


def _repair_summaries(job: dict) -> list[tuple[int, dict]]:
    out = []
    for rnd in range(1, records.repair_rounds(job) + 1):
        try:
            out.append((rnd, json.loads((records.repair_dir(job, rnd) / "summary.json").read_text())))
        except (OSError, ValueError):
            out.append((rnd, {}))
    return out


def repair_diff(job: dict) -> str:
    """남긴 코드에 들어간 바퀴들의 바뀐 내용(바퀴마다 그 바퀴를 시작할 때 코드와 비교한 diff)."""
    rep = job.get("repair") or {}
    kept = rep.get("kept")
    parts = []
    for rnd, _ in _repair_summaries(job):
        if kept is not None and rnd > kept:
            break
        path = records.repair_dir(job, rnd) / "changes.diff"
        text = path.read_text(errors="replace") if path.is_file() else ""
        if text.strip():
            parts.append((f"# {rnd}번째 수정\n" if records.repair_rounds(job) > 1 else "") + text)
    return "\n".join(parts)


def repair_view(job: dict) -> dict | None:
    """검증 결과로 코드를 고친 과정: 바퀴마다 다시 검증한 점수, 고친 파일, 항목별 변화, 고칠 수 없다고 본 항목."""
    rep = job.get("repair")
    if not rep:
        return None
    sums = _repair_summaries(job)
    kept = rep.get("kept")  # 점수가 내려가거나 오류가 나서 되돌렸으면 남긴 마지막 바퀴(0이면 고치기 전 코드)
    used = [(k, s) for k, s in sums if kept is None or k <= kept]
    last = sums[-1][1] if sums else {}
    usage = {key: sum((s.get("usage") or {}).get(key, 0) for _, s in sums) for key in ("calls", "input_tokens", "output_tokens", "sec")}
    rounds = [{"round": r["round"], "passed": r["score"].get("passed"), "judged": r["score"].get("judged"),
               "pct": scoring.pct(r["score"]), "kept": kept is None or r["round"] <= kept} for r in rep.get("rounds") or []]
    out = {"before": rep.get("before") or {}, "after": rep.get("after"), "undone": rep.get("undone"),
           "error": rep.get("error"), "changed": sorted({p for _, s in used for p in s.get("changed_files") or []})
           or (rep.get("changed") if kept is None else []) or [],
           "fixes": [{**f, "round": k} for k, s in used for f in s.get("fixes") or []],
           "not_fixable": last.get("not_fixable") or [], "reverted": [p for _, s in used for p in s.get("reverted") or []],
           "usage": usage, "state": "done", "round": records.repair_rounds(job), "rounds": rounds, "kept": kept,
           "note": rep.get("note") if kept is not None else None,
           "before_pct": scoring.pct(rep.get("before"))}
    current = rep["rounds"][-1]["score"] if rep.get("rounds") else (rep.get("before") or {})
    out["failed_now"] = (current.get("judged") or 0) - (current.get("passed") or 0)
    if job["status"] == "running":
        out["state"] = "rejudging" if rep.get("rejudge") else "repairing"
    elif rep.get("undone"):
        out["state"] = "undone"
    elif not rep.get("after"):
        out["state"] = "nothing"
    b = out["before"]
    out["failed_before"] = (b.get("judged") or 0) - (b.get("passed") or 0)
    if rep.get("after") and rep.get("first_run"):
        before, after = _leaves(store.RESULTS / f"{rep['first_run']}.json"), _leaves(store.RESULTS / f"{job['judge_run']}.json")
        pairs = [((before.get(lid) or {}).get("score"), v.get("score")) for lid, v in after.items()]
        out.update(fixed=sum(1 for p in pairs if p == (0, 1)), broke=sum(1 for p in pairs if p == (1, 0)),
                   still=sum(1 for p in pairs if p == (0, 0)))
    text = "" if rep.get("undone") else repair_diff(job)
    if text:
        out["diff"] = text[:REPAIR_DIFF_MAX] + ("\n... (생략)" if len(text) > REPAIR_DIFF_MAX else "")
    return out


def summary(job: dict) -> str:
    """작업 목록에 보여 줄 한 줄 진행 상황."""
    if job["status"] == "done":
        s = job.get("score") or {}
        text = f"충족 {s.get('passed', '?')}/{s.get('judged', '?')}"
        if s.get("weighted") is not None:
            text = f"점수 {scoring.pct(s)}% · " + text
        rep = job.get("repair") or {}
        if rep.get("after"):
            b = rep["before"]
            text += f" (고치기 전 {scoring.pct(b)}%)" if b.get("weighted") is not None else f" (고치기 전 {b['passed']}/{b['judged']})"
        g = job.get("gpu") or {}
        if gpu.is_active(job):
            text += f", GPU {GPU_STATUS.get(g['status'], (g['status'], ''))[0]}"
            if g.get("quota_wait"):
                text += " (Claude 사용 한도 대기)"
        elif g.get("exec_score"):
            e = g["exec_score"]
            text += f", 실행 검증 {e['passed']}/{e['judged']}"
        return text
    if job["status"] in ("failed", "cancelled"):
        return job.get("error", "")
    w = job.get("quota_wait")
    if w:
        return "Claude 사용 한도 대기" + (f" ({fmt_time(w['until'])} 이후 다시 시작)" if w.get("until") else "")
    stage = job["stage"]
    if stage in ("prepare_wait", "prepare"):
        p = prepare_progress(job)
        cur = next((s for s in p if s["state"] == "current"), None) if p else None
        return f"{cur['label']} 중" if cur else "논문 준비 중"
    if stage == "agent":
        a = agent_progress(job)
        cur = next((s for s in a["steps"] if s["state"] == "current"), None) if a else None
        return f"{cur['code']} {cur['label']} {cur['detail']}".strip() if cur else "코드 작성 중"
    if stage in ("repair_wait", "repair"):
        rep = job.get("repair") or {}
        b = rep["rounds"][-1]["score"] if rep.get("rounds") else (rep.get("before") or {})
        rnd = records.repair_rounds(job)
        return f"미충족 {(b.get('judged') or 0) - (b.get('passed') or 0)}개 고치는 중" + (f" ({rnd}번째)" if rnd > 1 else "")
    if stage == "judge":
        j = judge_progress(job)
        again = "다시 " if (job.get("repair") or {}).get("rejudge") else ""
        return f"{again}검증 {j['done']}/{j['total'] or '?'}"
    return {"queued": "차례를 기다리는 중", "judge_wait": "검증 차례를 기다리는 중",
            "analyze": "결과 정리 중"}.get(stage, "")


def _rubric_step_label(paper_dir: Path) -> str:
    """deep 모드(agent/rubric_graph.py)가 남기는 prepare/status.json으로 채점 기준 설계의 세부 단계를 보여 준다."""
    try:
        st = json.loads((paper_dir / "prepare" / "status.json").read_text())
    except (OSError, ValueError):
        return "채점 기준 설계"
    detail = {"draft": "초안 작성", "review": "전체 검토"}.get(st.get("step"))
    if st.get("step") == "split" and st.get("sections"):
        detail = f"영역별 세분화 {st.get('sections_done', 0)}/{st['sections']}"
    return f"채점 기준 설계 ({detail})" if detail else "채점 기준 설계"


def prepare_progress(job: dict) -> list[dict] | None:
    """논문 준비 단계(PDF 변환, 채점 기준 만들기)의 진행. 준비가 필요 없는 작업이면 None."""
    if not (job.get("prepare_pdf") or job.get("rubric_auto")):
        return None
    paper_dir = Path(job["paper_dir"])
    raw = []
    if job.get("prepare_pdf"):
        raw.append(("PDF에서 본문 뽑기", (paper_dir / "paper.md").exists()))
    if job.get("rubric_auto"):
        raw.append((_rubric_step_label(paper_dir), (paper_dir / "rubric.json").exists()))
    out, current_given = [], False
    for label, done in raw:
        if done or job["stage"] not in ("prepare_wait", "prepare") and job["status"] != "failed":
            state = "done"
        elif not current_given:
            state = "failed" if job["status"] == "failed" else ("current" if job["stage"] == "prepare" else "todo")
            current_given = True
        else:
            state = "todo"
        out.append({"label": label, "state": state})
    return out


CATEGORY_LABEL = {"Code Development": ("코드 구현", "cd"), "Code Execution": ("실행", "other"),
                  "Result Analysis": ("결과 확인", "other")}


def rubric_view(job: dict) -> dict | None:
    """채점 기준 전체: 최상위 영역마다 리프 항목. 아직 없으면 None."""
    path = Path(job["paper_dir"]) / "rubric.json"
    if not path.is_file():
        return None
    try:
        root = json.loads(path.read_text())
    except ValueError:
        return None

    def leaves(node: dict) -> list[dict]:
        if not node.get("sub_tasks"):
            return [node]
        return [leaf for child in node["sub_tasks"] for leaf in leaves(child)]

    sections = []
    for group in root.get("sub_tasks") or [root]:
        items = [{"requirement": leaf["requirements"],
                  "cat": CATEGORY_LABEL.get(leaf.get("task_category"), (leaf.get("task_category") or "기타", "other")),
                  "evidence": ({"text": leaf["paper_evidence"], "found": bool(leaf.get("evidence_found"))}
                               if leaf.get("paper_evidence") else None)}
                 for leaf in leaves(group)]
        sections.append({"name": group["requirements"] if group is not root else "", "items": items})
    items = [i for s in sections for i in s["items"]]
    # 근거 문장은 같은 문장을 한 번만 센다(격자의 칸들은 표 caption 하나를 같이 단다). agent/prepare.py의 evidence_counts와 같다
    sentences: dict[str, bool] = {}
    for i in items:
        if i["evidence"]:
            t = " ".join(i["evidence"]["text"].split())
            sentences[t] = sentences.get(t, False) or i["evidence"]["found"]
    return {"sections": sections, "total": len(items), "code_dev": sum(1 for i in items if i["cat"][1] == "cd"),
            "evidence": {"total": len(sentences), "found": sum(sentences.values())} if sentences else None,
            "auto": bool(job.get("rubric_auto")) or job.get("rubric_origin") == "auto",
            "reused_from": job.get("rubric_from") if not job.get("rubric_auto") else None,
            # 채점 기준을 만들 때 평가에서 뺀 부분(공개 자원으로 할 수 없는 실험)과 사용자가 적은 재현 범위
            "out_of_scope": [x for x in root.get("out_of_scope") or [] if isinstance(x, dict) and x.get("part")],
            "scope_text": job.get("scope_text")}


def safety_view(job: dict) -> dict | None:
    """안전 점검: 만든 코드의 위험한 명령(orchestrator._scan_code)과 논문에서 AI에게 하는 지시처럼 보이는 곳(agent/prepare.py)."""
    code = job.get("safety")
    try:
        paper = json.loads((Path(job["paper_dir"]) / "meta.json").read_text()).get("untrusted") or {}
    except (OSError, ValueError, KeyError):
        paper = {}
    suspicious, hidden = paper.get("suspicious") or [], paper.get("hidden_removed") or []
    if not code and not suspicious and not hidden and not paper.get("invisible_chars"):
        return None
    return {"code": code, "suspicious": suspicious, "hidden": hidden, "invisible": paper.get("invisible_chars") or 0,
            "warn": bool((code or {}).get("high") or suspicious or hidden)}


def live_context(job: dict) -> dict:
    ctx = {"job": job, "steps": steps(job), "prep": prepare_progress(job), "rubric": rubric_view(job),
           "agent": agent_progress(job),
           "judge": judge_progress(job), "res": results(job), "elapsed": fmt_duration(elapsed(job)), "log": "",
           "gpu": gpu_view(job), "gpu_can_run": not gpu.runnable(job), "gpu_enabled": gpu.ENABLED, "gpu_minutes": gpu.GPU_MINUTES,
           "repair": repair_view(job), "safety": safety_view(job),
           "gpu_fixes": gpu.GPU_MAX_FIXES}
    if job["status"] == "running" and job["stage"] in ("agent", "prepare", "repair"):
        name = {"agent": orchestrator.agent_job, "prepare": orchestrator.prepare_job,
                "repair": orchestrator.repair_job}[job["stage"]](job)
        try:
            ctx["log"] = k8s.job_logs(name, tail=12)
        except Exception:  # 로그는 없어도 화면은 보여 준다
            pass
    return ctx


GPU_STATUS = {
    "queued": ("실행 대기", "wait"), "running": ("실행 중", "run"), "judge_wait": ("검증 대기", "wait"),
    "judging": ("실행 결과 검증 중", "run"), "analyze": ("결과 정리 중", "run"), "done": ("끝남", "ok"),
    "failed": ("실행 못 함", "bad"), "cancelled": ("취소됨", "wait"), "self": ("직접 실행", "wait"),
}
GPU_PHASE = {  # agent/gpu_run.py가 status.json에 적는 단계
    "preparing": "실행 준비 중 (필요한 패키지를 받고 코드를 묶는 중)", "queued": "GPU 대기열에서 차례를 기다리는 중",
    "running": "GPU에서 실행 중", "checking": "실행 기록과 결과 파일을 받는 중", "fixing": "오류를 고치는 중",
    "cancelling": "취소하는 중", "done": "실행을 마쳤습니다",
}
FINAL_LABEL = {"succeeded": ("끝까지 실행됨", "ok"), "failed": ("오류로 멈춤", "bad"), "time_limit": ("시간 제한에 걸림", "wait"),
               "cancelled": ("취소됨", "wait"), "error": ("실행 못 함", "bad")}
JPU_STATE = {"SUCCEEDED": "성공", "FAILED_RUNTIME": "실행 오류", "FAILED_ENV": "환경 오류", "FAILED_OOM_CONFIRMED": "메모리 부족",
             "FAILED_OOM_SUSPECT": "메모리 부족 의심", "TIMED_OUT": "시간 초과", "CANCELLED": "취소", "KILLED_BY_ADMIN": "관리자가 중지",
             "FAILED_SUBMISSION": "제출 실패", "UPLOAD_FAILED": "업로드 실패", "RUNNING": "실행 중", "ASSIGNED": "배정됨",
             "GLOBAL_QUEUE_WAIT": "대기열", "USER_QUEUE_WAIT": "대기열", "ESCALATION_WAIT": "대기열", "SUBMITTED": "제출함",
             "CANCEL_REQUESTED": "취소 중"}
IMAGE_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif"}


def _tail_lines(path: Path, n: int) -> str:
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-n:])


def gpu_final_dir(job: dict) -> Path | None:
    """마지막 시도의 결과 폴더(gpu/attempts/<n>)."""
    res = (job.get("gpu") or {}).get("result") or {}
    attempts = res.get("attempts") or []
    if not attempts:
        return None
    d = gpu.gpu_dir(job) / "attempts" / str(attempts[-1]["n"])
    return d if d.is_dir() else None


def gpu_view(job: dict) -> dict | None:
    g = job.get("gpu")
    if not g:
        return None
    prof = gpu.profile_of(job)
    label, cls = GPU_STATUS.get(g["status"], (g["status"], "wait"))
    view = {"status": g["status"], "label": label, "cls": cls, "n": g.get("n"), "error": g.get("error"),
            "minutes": g.get("minutes"), "tier": g.get("tier"), "active": gpu.is_active(job),
            "profile": prof.id, "profile_kind": prof.kind, "profile_label": prof.label, "profile_short": prof.short_label,
            "can_cancel": g["status"] in ("queued", "running") and not g.get("cancel_requested"),
            "can_rerun": not gpu.runnable(job), "requested_by": g.get("requested_by"), "quota_wait": g.get("quota_wait"),
            "elapsed": fmt_duration((g.get("finished_at") or time.time()) - g["requested_at"]) if g.get("requested_at") else ""}
    if g["status"] == "running":
        try:
            st = json.loads((gpu.gpu_dir(job) / "status.json").read_text())
        except (OSError, ValueError):
            st = {}
        if st.get("started_at", 0) >= g.get("started_at", 0) - 5:
            view["phase"] = GPU_PHASE.get(st.get("state"), "실행 준비 중")
            view["attempt"] = st.get("attempt")
            view["live_attempts"] = [{"n": a.get("n"), "state": JPU_STATE.get(a.get("state"), a.get("state")),
                                      "fix": (a.get("fix") or {}).get("diagnosis")} for a in st.get("attempts") or []]
        else:
            view["phase"] = "실행 준비 중"
        if g.get("cancel_requested"):
            view["phase"] = "취소하는 중"
    res = g.get("result")
    if res:
        view["final"], view["final_cls"] = FINAL_LABEL.get(res.get("final"), (res.get("final"), "wait"))
        view["message"] = res.get("message")
        view["quick"] = res.get("quick")
        view["judged_quick"] = bool(g.get("judged_quick"))
        view["datasets_missing"] = res.get("datasets_missing") or []
        view["attempts"] = [{**a, "state_label": JPU_STATE.get(a.get("state"), a.get("state")),
                             "run": fmt_duration(a.get("run_sec")), "queue": fmt_duration(a.get("queue_sec"))}
                            for a in res.get("attempts") or []]
        view["changed_files"] = res.get("changed_files") or []
        final_dir = gpu_final_dir(job)
        view["log_tail"] = _tail_lines(final_dir / "reproduce.log", 60) if final_dir else ""
        if final_dir and not view["log_tail"]:
            view["log_tail"] = _tail_lines(final_dir / "logs" / "stdout.log", 60)
        view["outputs"] = [{"path": o, "image": Path(o).suffix.lower() in IMAGE_EXT} for o in res.get("outputs") or []][:100]
        view["n_outputs"] = res.get("n_outputs", len(view["outputs"]))
    score = g.get("exec_score")
    path = store.RESULTS / f"{g.get('exec_run')}.json"
    if score and path.exists():
        rows = _scored_rows(job, path)
        part = sum(1 for x in rows if x["verdict"] == "partial")
        ce = [x for x in rows if not x["error"] and x.get("category") == "Code Execution"]
        ra = [x for x in rows if not x["error"] and x.get("category") == "Result Analysis"]
        view["exec"] = {"rows": rows, **score, "failed": score["judged"] - score["passed"],
                        "partial": part, "unmet": score["judged"] - score["passed"] - part,
                        "pct": round(100 * score["passed"] / score["judged"]) if score["judged"] else 0,
                        "exec_passed": sum(x["score"] for x in ce), "exec_judged": len(ce),
                        "res_passed": sum(x["score"] for x in ra), "res_judged": len(ra)}
    return view


def gpu_output_path(job: dict, rel: str) -> Path | None:
    """실행 결과 파일 하나(마지막 시도의 files/ 아래). 밖으로 나가는 경로는 None."""
    d = gpu_final_dir(job)
    if d is None:
        return None
    root = (d / "files").resolve()
    target = (root / rel).resolve()
    return target if target.is_relative_to(root) and target.is_file() else None


def gpu_log_path(job: dict) -> Path | None:
    d = gpu_final_dir(job)
    if d is None:
        return None
    for p in (d / "reproduce.log", d / "logs" / "stdout.log"):
        if p.is_file():
            return p
    return None


def bundle_zip(job: dict) -> bytes | None:
    """내려받기 묶음: 만든 코드(숨김 파일 제외) + 보고서 + 채점 기준. 코드가 아직 없으면 None."""
    sub = Path(job["submission_dir"]).resolve()
    if not sub.is_dir():
        return None
    root = Path(f"paperagent-{job['id']}")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(sub.rglob("*")):
            if p.is_file() and is_shown(p.relative_to(sub)):
                z.write(p, root / p.relative_to(sub))
        report = report_md(job)
        if report:
            z.writestr(str(root / "PAPERAGENT_REPORT.md"), report)
        rubric = Path(job["paper_dir"]) / "rubric.json"
        if rubric.is_file():
            z.write(rubric, root / "PAPERAGENT_RUBRIC.json")
        diff = repair_diff(job) if (job.get("repair") or {}).get("after") else ""
        if diff:
            z.writestr(str(root / "PAPERAGENT_REPAIR.diff"), diff)
        g = job.get("gpu") or {}
        if g.get("result"):
            run_root = root / "PAPERAGENT_GPU_RUN"
            log_path = gpu_log_path(job)
            if log_path:
                z.write(log_path, run_root / "reproduce.log")
            code = gpu.gpu_dir(job) / "code"
            for rel in g["result"].get("changed_files") or []:
                if (code / rel).is_file():
                    z.write(code / rel, run_root / "fixed_files" / rel)
            final_dir = gpu_final_dir(job)
            if final_dir and (final_dir / "files").is_dir():
                for p in sorted((final_dir / "files").rglob("*")):
                    if p.is_file() and p.stat().st_size <= 5 * 1024 * 1024:
                        z.write(p, run_root / "outputs" / p.relative_to(final_dir / "files"))
    return buf.getvalue()


REPORT_FORMAT = "ML Reproducibility Challenge 재현 보고서 형식(재현 요약, 재현 범위, 방법, 결과, 논의)"
KIND_ORDER = ("코드 구현", "실행", "결과 확인")


def _cell(text) -> str:
    """마크다운 표의 한 칸: 줄바꿈과 |를 없앤다."""
    return " ".join(str(text).split()).replace("|", "\\|")


def _short(text: str, n: int = 90) -> str:
    t = " ".join(str(text).split())
    return t if len(t) <= n else t[: n - 1] + "…"


def _tree_leaves(node: dict) -> list[dict]:
    if not node.get("sub_tasks"):
        return [node]
    return [leaf for child in node["sub_tasks"] for leaf in _tree_leaves(child)]


def _report_areas(job: dict, rows: list[dict], ex_rows: list[dict] | None = None) -> list[dict]:
    """채점 기준의 최상위 영역마다 이름, 종류별 항목 수, 검증한 항목의 충족과 미충족.
    ex_rows(실행과 결과 확인 항목의 판정)를 주면 영역마다 그 미충족 수(ex_failed)도 센다. 영역의 rows는 코드 구현 항목만 둔다
    (부록 A의 표). 요약에서 '모든 항목을 충족한 영역'을 고를 때 두 종류를 함께 봐야 실행에서 실패한 영역이 빠지지 않는다."""
    try:
        root = json.loads((Path(job["paper_dir"]) / "rubric.json").read_text())
    except (OSError, ValueError):
        root = None
    areas: list[dict] = []
    where: dict[str, int] = {}
    if root:
        groups = root.get("sub_tasks") or [root]
        for i, g in enumerate(groups):
            kinds: dict[str, int] = {}
            leaves = _tree_leaves(g)
            for leaf in leaves:
                where[leaf["id"]] = i
                label = CATEGORY_LABEL.get(leaf.get("task_category"), (leaf.get("task_category") or "기타", "other"))[0]
                kinds[label] = kinds.get(label, 0) + 1
            areas.append({"name": g["requirements"] if g is not root else job["title"], "total": len(leaves),
                          "kinds": kinds, "rows": []})
    other = None
    for x in rows:
        i = where.get(x["id"])
        if i is None:  # 채점 기준 파일에 없는 항목(기준을 못 읽었거나 바뀐 경우)
            if other is None:
                areas.append({"name": "기타", "total": 0, "kinds": {}, "rows": []})
                other = len(areas) - 1
            i = other
            areas[i]["total"] += 1
        areas[i]["rows"].append(x)
    for a in areas:
        a["ex_failed"] = 0
    for x in ex_rows or []:
        i = where.get(x["id"])
        if i is not None and not x["error"] and not x["score"]:
            areas[i]["ex_failed"] += 1
    for n, a in enumerate(areas, 1):
        ok = [x for x in a["rows"] if not x["error"]]
        a.update(n=n, judged=len(ok), passed=sum(x["score"] for x in ok), errors=len(a["rows"]) - len(ok),
                 partial=sum(1 for x in ok if x["verdict"] == "partial"))
        a["failed"] = a["judged"] - a["passed"]
        a["unmet"] = a["failed"] - a["partial"]
    return areas


def _mark(x: dict) -> str:
    mark = x["v_label"]
    if x.get("before") == 0 and x["score"] == 1:
        mark += " (고쳐서 충족)"
    elif x.get("before") == 1 and x["score"] == 0:
        mark += " (고치기 전에는 충족)"
    return mark


def _gap(partial: int, unmet: int, graded3: bool) -> str:
    """충족하지 못한 항목 수: 3단계 판정이면 부분 충족과 미충족을 나눠 적는다."""
    if not graded3:
        return f"미충족 {partial + unmet}개"
    return ", ".join(s for s in (f"부분 충족 {partial}개" if partial else "", f"미충족 {unmet}개" if unmet else "") if s)


def _repair_note(x: dict) -> str:
    if x.get("before") == 0 and x["score"] == 1:
        return "(고쳐서 충족) "
    if x.get("before") == 1 and x["score"] == 0:
        return "(고치기 전에는 충족) "
    return ""


def _kind(x: dict) -> str:
    return CATEGORY_LABEL.get(x.get("category"), (x.get("category") or "-", ""))[0]


def _evidence_cell(ev: dict | None) -> str:
    if not ev:
        return "-"
    note = "" if ev["found"] else " (논문 원문에서 같은 문장을 찾지 못했습니다. 직접 확인해 주세요)"
    return f"“{ev['text']}”{note}"


def _table(head: list[str], rows: list[list], align: list[str] | None = None) -> list[str]:
    """마크다운 표. 칸 안의 줄바꿈과 |는 _cell이 정리한다."""
    return (["| " + " | ".join(head) + " |", "|" + "|".join(align or ["---"] * len(head)) + "|"]
            + ["| " + " | ".join(_cell(c) for c in r) + " |" for r in rows])


def _verdict_table(items: list[dict], area_no: dict | None = None, kind_col: bool = False) -> list[str]:
    """판정표: 기준마다 충족, 부분, 미충족 칸 가운데 하나에 ✓, 판단 근거는 한 줄 요약."""
    head = ["#"] + (["영역"] if area_no is not None else []) + (["종류"] if kind_col else []) + \
        ["평가 기준", "충족", "부분", "미충족", "판단 근거"]
    align = ["---"] * (len(head) - 4) + [":-:", ":-:", ":-:", "---"]
    rows = []
    for x in items:
        why = f"검증 오류: {_short(x['error'], 100)}" if x["error"] else (x["summary"] or _short(x["reason"], 120))
        rows.append([x["n"]] + ([area_no.get(x["id"], "")] if area_no is not None else []) + ([_kind(x)] if kind_col else [])
                    + [_short(x["requirements"], 110)] + ["✓" if x["verdict"] == v else "" for v in ("met", "partial", "not_met")]
                    + [_repair_note(x) + why])
    return _table(head, rows, align)


def _detail_table(items: list[dict], kind_col: bool = False, has_ev: bool | None = None) -> list[str]:
    """부록의 항목별 자세한 결과: 판정, 평가 기준 전문, (논문 근거), 판단 이유 전문.
    has_ev: 논문 근거 칸을 둘지. 영역마다 표가 나뉘어도 칸이 같도록 부르는 쪽이 작업 전체로 정한다."""
    has_ev = any(x.get("evidence") for x in items) if has_ev is None else has_ev
    head = ["#"] + (["종류"] if kind_col else []) + ["판정", "평가 기준"] + (["논문 근거"] if has_ev else []) + ["판단 이유"]
    rows = [[x["n"]] + ([_kind(x)] if kind_col else []) + [_mark(x), x["requirements"]]
            + ([_evidence_cell(x.get("evidence"))] if has_ev else []) + [x["reason"] or x["error"] or ""] for x in items]
    return _table(head, rows)


def _safety_md(sv: dict | None, num: str) -> list[str]:
    """보고서의 안전 점검 절(num: 절 번호)."""
    L = [f"### {num} 안전 점검", ""]
    code = (sv or {}).get("code")
    if code is None:
        L += ["만든 코드의 안전 점검 기록이 없습니다(이 기능 전에 만든 작업).", ""]
    elif not code["findings"]:
        L += ["만든 코드에서 위험해 보이는 명령(원격 스크립트 실행, 비밀 파일 읽기, 시스템 파일 삭제 등)을 찾지 못했습니다. "
              "규칙으로 찾는 점검이라 모든 위험을 잡지는 못합니다.", ""]
    else:
        L += [f"만든 코드에서 위험할 수 있는 곳 {len(code['findings'])}개를 찾았습니다(높음 {code['high']}, 보통 {code['medium']}). "
              "실행하기 전에 확인해 주세요.", ""]
        L += _table(["정도", "파일", "줄", "내용", "코드"],
                    [["높음" if f["severity"] == "high" else "보통", f"`{f['path']}`", f["line"], f["label"], f"`{f['text']}`"]
                     for f in code["findings"]]) + [""]
    if sv and (sv["suspicious"] or sv["hidden"] or sv["invisible"]):
        L += ["논문에서 AI에게 하는 지시처럼 보이는 곳입니다. PaperAgent는 이런 글을 지시로 따르지 않도록 했지만, "
              "결과가 영향을 받았을 수 있으니 함께 확인해 주세요. 논문 부록의 프롬프트 예시일 수도 있습니다.", ""]
        if sv["invisible"]:
            L.append(f"- 보이지 않는 문자 {sv['invisible']}개를 지웠습니다.")
        for h in sv["hidden"]:
            L.append(f"- 사람에게 안 보이게 넣은 글을 지웠습니다: “{_short(h, 160)}”")
        for x in sv["suspicious"]:
            L.append(f"- {x['label']}: “{_short(x['snippet'], 200)}”")
        L.append("")
    return L


def report_md(job: dict) -> str | None:
    """결과 보고서. ML Reproducibility Challenge의 재현 보고서 형식(맨 앞의 재현 요약, 재현 범위, 방법, 결과, 논의)을
    따르고, 어디까지 확인했는지는 ACM 아티팩트 배지의 구분(코드, 실행, 결과 재현)으로 적는다.
    결과는 시험 보고서처럼 미충족 항목을 먼저 보이고, 항목별 자세한 내용은 부록에 둔다."""
    res = results(job)
    if res is None:
        return None
    rows = res["rows"]
    rub = rubric_view(job)
    rv = repair_view(job)
    gv = gpu_view(job)
    ran = bool(gv and gv.get("attempts"))
    ex = gv.get("exec") if ran else None
    # 실행과 결과 확인 항목도 요약, 확인 수준, 영역 판단에 함께 센다. 코드 구현 항목만 세면 실행에서 실패한 작업의 요약이
    # '충족하지 못한 항목이 없습니다'가 된다(2026-12-03 점검: GPU를 실행한 보고서 6개 모두).
    ex_rows = ex["rows"] if ex else []
    ex_failed = [x for x in ex_rows if not x["error"] and not x["score"]]
    areas = _report_areas(job, rows, ex_rows)
    judged_all = not job.get("judge_category")  # 코드 구현 항목이 없는 기준이면 전체를 검증했다
    target = "항목" if judged_all else "코드 구현 항목"
    limited = f"(실험용 설정에 따라 앞에서부터 {job['limit']}개만)" if job.get("limit") else ""
    total = rub["total"] if rub else len(rows)
    repaired = bool(rv and rv["state"] == "done")
    failed_rows = [x for x in rows if not x["error"] and not x["score"]]
    error_rows = [x for x in rows if x["error"]]

    L = [f"# 논문 재현 보고서: {job['title']}", "",
         "| 구분 | 내용 |", "|---|---|",
         f"| 논문 | {_cell(job['title'])} |",
         f"| 작업 ID | {job['id']} |",
         f"| 작업 시각 | {fmt_time(job['created_at'])} ~ {fmt_time(job.get('finished_at'))} (한국 시간) |",
         "| 작성 | PaperAgent가 자동으로 작성 |",
         f"| 형식 | {REPORT_FORMAT} |", ""]
    if job.get("mock"):
        L += ["> 주의: 모의 채점 결과입니다. LLM을 부르지 않고 무작위 점수를 매겼으므로 점수에 의미가 없습니다.", ""]
    if job.get("skip_agent"):
        L += ["> 이 작업은 코드를 새로 작성하지 않고 기존 제출물을 검증했습니다.", ""]

    # 1. 재현 요약: 한 쪽 안에 범위, 방법, 결과, 잘 된 점과 부족한 점
    how = "기존 제출물을" if job.get("skip_agent") else "PaperAgent가 논문만 읽고 작성한 코드를"
    method = f"{how} LLM 검증기가 항목마다 읽고 충족 여부를 판단했습니다."
    if repaired:
        n_kept = len([r for r in rv["rounds"] if r["kept"]]) or 1
        method += (" 첫 검증에서 미충족인 항목과 그 이유를 근거로 코드를 고친 뒤 전체를 다시 검증했습니다"
                   + (f"(고치고 다시 검증하기를 {n_kept}번)." if n_kept > 1 else "."))
    elif rv and rv["state"] == "undone":
        method += " 첫 검증 뒤 코드를 고치려 했지만 되돌리고 첫 검증 결과를 썼습니다."
    method += " 공용 GPU에서 코드를 실행해 실행 기록으로도 검증했습니다." if ran else " 코드는 실행하지 않았습니다."
    result = (f"점수 {res['score_pct']}%(채점 기준 트리의 가중치 반영, PaperBench 방식), " if res["score_pct"] is not None else "")
    result += f"{res['judged']}개 항목 중 {res['passed']}개 충족({res['pct']}%)"
    result += f", {_gap(res['partial'], res['unmet'], res['graded3'])}." if res["failed"] else "."
    if repaired:
        b = rv["before"]
        result += (f" 첫 검증: 점수 {res['before_score_pct']}%, " if res["before_score_pct"] is not None else " 첫 검증: ")
        result += f"{b['judged']}개 항목 중 {b['passed']}개 충족."
    if res["errors"]:
        result += f" 검증하지 못한 항목 {res['errors']}개."
    if ex:
        result += (f" GPU 실행으로 검증한 항목은 실행 {ex['exec_judged']}개 중 {ex['exec_passed']}개, "
                   f"결과 확인 {ex['res_judged']}개 중 {ex['res_passed']}개 충족.")
    full = [a for a in areas if a["judged"] and not a["failed"] and not a["errors"] and not a["ex_failed"]]
    weak = [a for a in areas if a["failed"] or a["ex_failed"]]
    L += ["## 1. 재현 요약", "",
          f"- 재현 범위: 논문의 핵심 기여를 {len(areas)}개 영역, {total}개 항목으로 나눴습니다. "
          f"그중 {target} {len(rows)}개를 자동 검증했습니다{limited}.",
          f"- 방법: {method}",
          f"- 결과: {result}"]
    L.append(f"- 잘 된 부분: 모든 항목을 충족한 영역 {len(full)}개" if full else "- 잘 된 부분: 모든 항목을 충족한 영역은 없습니다.")
    L += [f"  - 영역 {a['n']}. {_short(a['name'])}" for a in full]
    if failed_rows or ex_failed:
        kinds = []
        if failed_rows:
            kinds.append(f"코드 구현 {len(failed_rows)}개({_gap(res['partial'], res['unmet'], res['graded3'])})")
        if ex_failed:
            n_exec = sum(1 for x in ex_failed if x.get("category") == "Code Execution")
            kinds += [s for s in (f"실행 {n_exec}개" if n_exec else "",
                                  f"결과 확인 {len(ex_failed) - n_exec}개" if len(ex_failed) > n_exec else "") if s]
        where_ = ("코드 구현은 4.2와 4.3" if failed_rows else "") + (", " if failed_rows and ex_failed else "") + \
                 ("실행과 결과 확인은 4장의 GPU 실행 판정표" if ex_failed else "")
        L.append(f"- 부족한 부분: 충족하지 못한 항목 {len(failed_rows) + len(ex_failed)}개({', '.join(kinds)}). {where_}에 있습니다.")
        for a in weak:
            parts = ([_gap(a["partial"], a["unmet"], res["graded3"])] if a["failed"] else []) + \
                    ([f"실행과 결과 확인 {a['ex_failed']}개"] if a["ex_failed"] else [])
            L.append(f"  - 영역 {a['n']}. {_short(a['name'])} ({', '.join(parts)})")
    else:
        L.append("- 부족한 부분: 충족하지 못한 항목이 없습니다.")

    L += ["", "### 확인 수준", "",
          "ACM 아티팩트 배지의 구분을 본떠, 코드가 갖춰졌는지, 실행되는지, 논문 결과가 다시 나오는지를 나눠 적었습니다. "
          "ACM 배지를 받은 것은 아닙니다. 논문만 읽고 새로 쓴 코드이므로 ACM의 용어로는 재현(Reproduced)이 아니라 "
          "독립 재현(Replicated)에 해당합니다.", "",
          "| 수준 | 결과 | 확인한 방법 |", "|---|---|---|",
          f"| 코드 구현 | {res['passed']}/{res['judged']} 충족"
          + (f" (부분 충족 {res['partial']})" if res["partial"] else "") + " | LLM 검증기가 코드를 읽고 항목별로 판단 |"]
    if ran:
        # 실행 수준은 프로그램의 종료 상태가 아니라 실행 항목의 판정으로 정한다. 종료 코드 0이어도 실험이 실패할 수 있다.
        exit_note = f"프로그램 종료: {gv['final']}"
        if ex and ex["exec_judged"]:
            L.append(f"| 실행 | 실행 항목 {ex['exec_passed']}/{ex['exec_judged']} 충족 ({exit_note}) | "
                     f"공용 GPU에서 최대 {gv['minutes']}분 실행한 기록을 LLM 검증기가 항목별로 판단 |")
        else:
            L.append(f"| 실행 | 판정 전 ({exit_note}) | 공용 GPU에서 최대 {gv['minutes']}분 실행 |")
        L.append("| 논문 결과 재현 | " + (f"결과 확인 항목 {ex['res_passed']}/{ex['res_judged']} 충족" if ex and ex["res_judged"]
                                         else "확인 안 함")
                 + " | 실행 기록과 결과 파일로 판단. 논문 수치와의 자세한 비교는 직접 확인 |")
    else:
        L += ["| 실행 | 확인 안 함 | 코드를 실행하지 않음 |",
              "| 논문 결과 재현 | 확인 안 함 | 실행 결과를 논문의 표와 그림에 직접 비교해야 함 |"]

    # 2. 재현 범위: 채점 기준이 어디서 왔고, 영역마다 무엇을 보는가
    L += ["", "## 2. 재현 범위", ""]
    if rub and rub["auto"]:
        L.append("PaperAgent가 논문을 읽고 설계한 채점 기준입니다. 논문의 핵심 기여마다 영역을 나누고, "
                 "영역마다 확인할 수 있는 세부 항목을 정했습니다.")
        if rub.get("evidence"):
            ev = rub["evidence"]
            L.append(f"항목마다 그 기준이 나온 논문 문장을 함께 적었고, 서로 다른 문장 {ev['total']}개 중 {ev['found']}개는 "
                     "논문 원문에서 같은 문장을 찾아 확인했습니다. 찾지 못한 문장은 부록에 표시해 두었습니다.")
    elif rub:
        L.append("서버에 준비된 채점 기준을 썼습니다(PaperBench 예제는 논문 저자가 만든 기준).")
    kinds = list(KIND_ORDER) + sorted({k for a in areas for k in a["kinds"]} - set(KIND_ORDER))
    L += ["", "| 영역 | 전체 항목 | " + " | ".join(kinds) + " |", "|---|---|" + "---|" * len(kinds)]
    L += [f"| {a['n']}. {_cell(_short(a['name']))} | {a['total']} | " + " | ".join(str(a["kinds"].get(k, 0)) for k in kinds) + " |"
          for a in areas]
    L += ["", f"이 가운데 {target} {len(rows)}개를 자동 검증했습니다{limited}. 전체 기준은 PAPERAGENT_RUBRIC.json에 있습니다.", ""]
    if rub and rub.get("scope_text"):
        L += ["작업을 만들 때 적은 재현 범위를 따랐습니다:", "", "> " + rub["scope_text"].replace("\n", "\n> "), ""]
    if rub and rub.get("out_of_scope"):
        L += ["공개 자원으로 재현할 수 없다고 보고 평가에서 뺀 부분입니다. 점수는 이 부분을 빼고 계산했습니다.", "",
              "| 뺀 부분 | 이유 |", "|---|---|"]
        L += [f"| {_cell(x['part'])} | {_cell(x.get('reason', ''))} |" for x in rub["out_of_scope"]]
        L.append("")

    # 3. 방법
    L += ["## 3. 방법", "", "### 3.1 코드 작성", ""]
    if job.get("skip_agent"):
        L.append("코드를 새로 작성하지 않고 기존 제출물을 그대로 검증했습니다.")
    else:
        L.append("PaperAgent가 논문 원문만 읽고 코드를 작성했습니다. 사람은 코드를 고치지 않았습니다.")
    L += ["", f"만든 파일 {len(res['files'])}개:", ""] + [f"- `{f['path']}`" for f in res["files"]]
    L += ["", "### 3.2 자동 검증", "",
          f"LLM 검증기가 {target}마다 제출된 코드를 읽고 충족, 부분 충족, 미충족 가운데 하나로 판정했습니다. "
          "충족률에는 충족만 셉니다(부분 충족은 충족으로 세지 않음). "
          "항목마다 판단 이유를 남겼습니다. 이 단계에서는 코드를 실행하지 않습니다."]
    if rv and rv["state"] != "nothing":
        L.append("첫 검증에서 미충족 항목이 있으면, 그 항목과 판단 이유를 근거로 코드를 고친 뒤 모든 항목을 처음부터 "
                 f"다시 검증합니다. 점수가 올랐고 미충족 항목이 남았으면 최대 {orchestrator.MAX_REPAIR_ROUNDS}번까지 되풀이하고, "
                 "점수가 내려간 수정은 되돌립니다. 다시 검증할 때도 같은 검증기를 씁니다.")
    L += ["", "### 3.3 실행 환경과 사용법", "",
          "1. 압축을 풀고 README.md를 읽습니다.",
          "2. 터미널에서 `bash reproduce.sh`를 실행합니다. 필요한 패키지는 requirements.txt에 있습니다.",
          "3. 출력된 결과를 논문의 표와 그림에 나온 수치와 비교합니다."]
    if ran:
        L += ["", f"PaperAgent는 학교 공용 GPU(JPUShare, {gv['tier']})에서 `reproduce.sh`를 최대 {gv['minutes']}분 동안 실행했습니다"
              + (". 빠른 모드(QUICK=1)라 논문보다 단계와 시드를 줄였습니다." if gv.get("quick") else ".")]
    L.append("")

    # 4. 결과: 영역별 표, 미충족 항목 먼저
    L += ["## 4. 결과", "", "### 4.1 영역별 결과", "",
          "| 영역 | 검증한 항목 | 충족 | 부분 충족 | 미충족 | 검증 오류 |", "|---|---|---|---|---|---|"]
    L += [f"| {a['n']}. {_cell(_short(a['name']))} | {a['judged'] + a['errors']} | {a['passed']} | {a['partial']} | "
          f"{a['unmet']} | {a['errors']} |" for a in areas]
    L += [f"| 합계 | {len(rows)} | {res['passed']} | {res['partial']} | {res['unmet']} | {res['errors']} |", ""]
    # 4.2 판정표: 기준마다 충족, 부분, 미충족 칸 가운데 하나에 표시
    area_no = {x["id"]: a["n"] for a in areas for x in a["rows"]}
    L += ["### 4.2 항목별 판정표", "",
          "평가 기준마다 판정한 칸에 ✓를 표시했습니다. 부분은 기준의 일부만 구현했거나, 논문과 달라 결과가 바뀔 수 있거나, "
          "코드만으로는 충족 여부를 확정하기 어려운 경우입니다. 부분은 충족으로 세지 않습니다. 판단 이유 전체는 부록 A에 있습니다."]
    if not res["graded3"]:
        L.append("이 작업은 3단계 판정을 쓰기 전에 검증해서 충족과 미충족으로만 판정했습니다(부분 칸이 비어 있음).")
    L += [""] + _verdict_table(rows, area_no)
    L += ["", "### 4.3 충족하지 못한 항목", ""]
    if failed_rows:
        L += ["부분 충족과 미충족 항목입니다. 번호는 4.2 표와 부록 A의 번호와 같습니다.", ""]
        L += _table(["#", "판정", "평가 기준", "판단 이유"],
                    [[x["n"], x["v_label"], _short(x["requirements"], 200), _short(x["reason"], 400)] for x in failed_rows])
    else:
        L.append("코드 구현 항목은 모두 충족했습니다."
                 + (f" 실행과 결과 확인에서 충족하지 못한 항목 {len(ex_failed)}개는 GPU 실행 판정표에 있습니다." if ex_failed else ""))
    if error_rows:
        L += ["", "검증하지 못한 항목입니다.", ""]
        L += _table(["#", "평가 기준", "오류"], [[x["n"], _short(x["requirements"], 200), _short(x["error"], 200)] for x in error_rows])
    L.append("")
    sub = 4
    if rv and rv["state"] != "nothing":
        L += [f"### 4.{sub} 검증 결과로 코드 고치기", ""]
        sub += 1
        if rv["state"] == "done":
            b = rv["before"]
            L += [f"첫 검증에서 미충족이던 {rv['failed_before']}개 항목과 검증기가 적은 이유를 근거로 코드를 고치고, "
                  "모든 항목을 처음부터 다시 검증했습니다.", ""]
            if len(rv["rounds"]) > 1 or rv["kept"] is not None:
                L += _table(["수정", "다시 검증한 결과", "남김"],
                            [[f"{r['round']}번째", f"충족 {r['passed']}/{r['judged']}" + (f", 점수 {r['pct']}%" if r["pct"] is not None else ""),
                              "예" if r["kept"] else "아니요(점수가 내려가 되돌림)"] for r in rv["rounds"]]) + [""]
            L += _table(["구분", "결과"], [
                ["충족", f"고치기 전 {b['passed']}/{b['judged']}, 고친 뒤 {rv['after']['passed']}/{rv['after']['judged']}"],
                ["고쳐서 충족", f"{rv.get('fixed', 0)}개"],
                ["고친 뒤에도 충족하지 못함", f"{rv.get('still', 0)}개"],
                ["고치기 전에는 충족", f"{rv.get('broke', 0)}개"]])
            if rv["fixes"]:
                L += ["", "고친 파일입니다. 바뀐 내용 전체는 PAPERAGENT_REPAIR.diff에 있습니다.", ""]
                L += _table(["수정", "파일", "바뀐 내용"], [[f"{f['round']}번째", f"`{f['path']}`", f["change"]] for f in rv["fixes"]])
        elif rv["state"] == "undone":
            L.append(rv["error"])
        if rv["not_fixable"]:
            L += ["", "코드를 고쳐서는 충족할 수 없다고 본 항목입니다.", ""]
            L += _table(["평가 기준", "이유"], [[x["requirement"], x["why"]] for x in rv["not_fixable"]])
        L.append("")
    if ran:
        L += [f"### 4.{sub} GPU 실행", "",
              f"프로그램 종료: {gv['final']}. {gv.get('message') or ''}".rstrip()
              + (f" 실행이 실제로 되었는지는 아래 판정표의 실행 항목({ex['exec_passed']}/{ex['exec_judged']} 충족)으로 판단합니다."
                 if ex and ex["exec_judged"] else ""), ""]
        earlier = [e for e in job.get("events") or [] if e.get("text", "").startswith("GPU 실행이 끝났습니다")][:-1]
        if earlier:
            L += [f"GPU 실행은 이번이 {len(earlier) + 1}번째입니다. 이 보고서는 마지막 실행을 다룹니다. 앞선 실행의 결과는 다음과 같습니다.", ""]
            L += _table(["실행", "끝난 시각", "결과"], [
                [f"{n}번째", fmt_time(e["t"]),
                 e["text"].split(":", 1)[1].strip() if ":" in e["text"] else e["text"]]
                for n, e in enumerate(earlier, 1)]) + [""]
        L += ["오류가 나면 PaperAgent가 실행 기록을 읽고 코드를 고쳐 다시 실행합니다. 시도마다 결과는 다음과 같습니다.", ""]
        L += _table(["시도", "결과", "실행 시간", "고친 내용"], [
            [f"{a['n']}번째", a["state_label"] + (" (시간 제한)" if a.get("time_limit") else ""), a.get("run") or "-",
             (f"{a['fix']['diagnosis']} (파일: {', '.join(a['fix']['files']) or '없음'})" if a.get("fix") else "-")]
            for a in gv["attempts"]])
        L.append("")
        if gv.get("changed_files"):
            L.append(f"실행하면서 고친 파일은 PAPERAGENT_GPU_RUN/fixed_files/에 있습니다: {', '.join(gv['changed_files'])}. ")
        L += ["실행 기록은 PAPERAGENT_GPU_RUN/reproduce.log, 실행 중 생긴 파일은 PAPERAGENT_GPU_RUN/outputs/에 있습니다.", ""]
        if ex:
            L += ["#### 실행과 결과 확인 항목 판정표", "",
                  f"실행 기록과 결과 파일을 보고 실행(Code Execution)과 결과 확인(Result Analysis) 항목 {ex['judged']}개를 검증했습니다. "
                  f"{ex['passed']}개 충족({ex['pct']}%)"
                  + (f", {_gap(ex['partial'], ex['unmet'], True)}." if ex["failed"] else ".")
                  + f" 실행 항목은 {ex['exec_judged']}개 중 {ex['exec_passed']}개, 결과 확인 항목은 {ex['res_judged']}개 중 "
                  f"{ex['res_passed']}개 충족입니다."
                  + (" 빠른 모드(QUICK=1)로 실행했다는 것을 알고 검증했습니다. 결과 확인 항목은 논문 수치가 아니라 "
                     "결과의 방향(예: 제안 방법이 비교 대상보다 나은지)을 봤습니다." if gv.get("judged_quick") else "")
                  + " 판단 이유 전체는 부록 B에 있습니다.", ""]
            L += _verdict_table(ex["rows"], kind_col=True) + [""]

    # 5. 논의: 남은 확인 거리와 한계
    L += ["## 5. 논의", ""]
    later = [i for s in (rub["sections"] if rub else []) for i in s["items"] if i["cat"][1] != "cd"]
    if later and not judged_all:
        L += ["### 5.1 직접 실행해서 확인할 항목", "",
              "코드를 실행한 뒤 확인할 항목입니다. 코드만 읽는 자동 검증에는 넣지 않았습니다."
              + (" GPU 실행 기록으로 검증한 결과는 4장에 있지만, 논문 수치와의 비교는 직접 확인해 주세요." if ex else ""), ""]
        if ex:
            # GPU 실행으로 이미 검증한 항목은 그 판정을 같이 보여 준다(같은 목록을 두 번 읽지 않게)
            by_req = {x["requirements"]: x for x in ex["rows"]}
            L += _table(["#", "종류", "확인할 내용", "GPU 실행 판정"],
                        [[n, i["cat"][0], i["requirement"],
                          (by_req[i["requirement"]]["v_label"] if i["requirement"] in by_req else "-")]
                         for n, i in enumerate(later[:100], 1)])
        else:
            L += _table(["#", "종류", "확인할 내용"], [[n, i["cat"][0], i["requirement"]] for n, i in enumerate(later[:100], 1)])
        if len(later) > 100:
            L += ["", f"이 밖에 {len(later) - 100}개 항목이 PAPERAGENT_RUBRIC.json에 있습니다."]
        L += ["", "### 5.2 한계", ""]
    else:
        L += ["### 5.1 한계", ""]
    if ran:
        L += [f"- 공용 GPU에서 {gv['minutes']}분까지만 실행했습니다. 논문 전체 실험이 더 오래 걸리면 결과가 일부만 나옵니다.",
              "- 실행 환경에는 인터넷이 없습니다. torchvision의 MNIST, FashionMNIST, CIFAR-10, CIFAR-100은 PaperAgent가 "
              "미리 넣어 주지만, 다른 데이터셋이나 사전 학습 모델을 내려받는 코드는 실패합니다."]
        if gv.get("datasets_missing"):
            L.append(f"- 이번 코드가 쓰는 데이터셋 중 미리 넣지 못한 것: {', '.join(gv['datasets_missing'])}. "
                     "이 데이터를 쓰는 실험은 직접 실행해서 확인해야 합니다.")
    else:
        L += ["- 코드는 실행하지 않았습니다. 검증은 코드 내용이 기준을 구현했는지만 봅니다.",
              "- 실제 실행 결과와 논문 수치의 비교는 직접 해야 합니다."]
    if rub and rub["auto"]:
        L.append("- 채점 기준도 LLM이 설계했으므로 논문의 모든 실험과 세부 설정을 담지 못했을 수 있습니다.")
    L += ["- 검증도 LLM이 하므로 틀릴 수 있습니다. 그래서 항목마다 판단 이유를 함께 적었습니다.",
          "- 코드는 LLM이 썼습니다. 실행하기 전에 내용을 확인하고, 가상환경이나 컨테이너처럼 다른 파일에 닿지 않는 곳에서 "
          "실행해 주세요.", ""]
    L += _safety_md(safety_view(job), "5.3" if later and not judged_all else "5.2")

    # 부록 A: 모든 항목의 기준, 논문 근거, 판단 이유. 영역마다 표를 나누되 칸은 모두 같다
    any_ev = any(x.get("evidence") for x in rows)
    L += ["## 부록 A. 항목별 검증 결과", "", "채점 기준 순서대로 모든 검증 항목의 결과입니다.", ""]
    for a in areas:
        if not a["rows"]:
            continue
        L += [f"### 영역 {a['n']}. {a['name']}", ""] + _detail_table(a["rows"], has_ev=any_ev) + [""]
    if ex:
        L += ["## 부록 B. 실행과 결과 확인 항목 검증 결과", "",
              "GPU 실행 기록과 결과 파일로 검증한 항목의 결과입니다. 번호는 4장의 실행과 결과 확인 항목 판정표와 같습니다.", ""]
        L += _detail_table(ex["rows"], kind_col=True) + [""]
    return "\n".join(L)

