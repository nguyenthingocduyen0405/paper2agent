"""자동 수정: judge가 미충족으로 본 항목과 그 이유를 근거로 코드를 고친다(코드는 실행하지 않는다).

RePro(arXiv 2508.16671)의 한 바퀴와 같은 구조다: 검증 결과 전체를 보고 계획을 세우고, 파일은 필요한 곳만 고친다.
웹(orchestrator)이 검증이 끝난 뒤 미충족 항목이 있으면 부른다. 고친 뒤 웹이 전체 항목을 처음부터 다시 검증한다.
1. 계획(호출 1회, JSON): 미충족 항목(judge의 이유 포함)과 충족한 항목 목록을 보고, 고칠 파일마다 어느 항목을 위해
   무엇을 바꿀지 정한다. 충족한 항목은 계속 충족하도록 둔다.
   코드를 바꿔서는 충족할 수 없는 항목(실제 실행 결과가 있어야 하는 것 등)은 따로 적는다.
2. 고치기(파일마다 호출 1회): 있는 파일은 바꿀 부분만 SEARCH/REPLACE 블록으로 받아 적용한다.
   블록이 파일과 맞지 않으면 그 파일만 에이전트의 P3처럼 전체를 다시 쓴다. 새 파일은 전체를 쓴다.
   고칠 수 있는 파일: src/ 아래 .py, README.md, reproduce.sh, requirements.txt. 최대 MAX_REPAIR_FILES개.
3. 점검: py_compile. 문법 오류가 나면 오류를 알려 주고 한 번 다시 쓴다. 그래도 안 되면 원래 파일로 되돌린다.
웹은 다시 검증한 점수가 오르고 미충족 항목이 남으면 한 바퀴 더 부른다(--round 2, 3, ...).
처음 코드는 <run>/submission_before_repair/에 남긴다. 바퀴마다 기록 폴더(첫 바퀴 <run>/repair/, 그 뒤 <run>/repair/round<k>/)에
그 바퀴를 시작할 때 코드(submission_start/, 점수가 내려가면 웹이 이것으로 되돌린다)와 바뀐 내용(changes.diff)을 남긴다.
결과: <기록 폴더>/summary.json, plan.json, calls.jsonl

사용: python -m agent.repair --run-id <작업 id> --paper-dir <논문 폴더> --results results/<run>.json [--category "Code Development"] [--round 2]
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import shutil
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field

from agent.llm import LLM, MAX_CALLS
from agent.pipeline import Agent

MAX_REPAIR_FILES = 6
MAX_REASON_CHARS = 1500
MAX_KEEP_ITEMS = 150  # 계획 호출에 보여 줄 충족 항목 수 상한
EDITABLE_TOP = ("README.md", "reproduce.sh", "requirements.txt")

EDIT_FORMAT = """Change only what this needs. Respond with one or more edit blocks in exactly this format, and nothing else:
<<<<<<< SEARCH
lines copied exactly from the current `{path}` (same indentation), enough to match one place in the file
=======
the new lines that replace them
>>>>>>> REPLACE
- Each SEARCH must match exactly one place in the current file. Keep each block small: the lines that change plus a few lines around them.
- To add code, put the lines around the insertion point in SEARCH and repeat them in REPLACE with the new code added.
- To delete code, leave the REPLACE part empty."""
EDIT_RE = re.compile(r"^<<<<<<< SEARCH[ \t]*\n(.*?)^=======[ \t]*\n(.*?)^>>>>>>> REPLACE[ \t]*$", re.S | re.M)


class FileFix(BaseModel):
    path: str = Field(description="File to change or create, relative to the submission root")
    items: list[str] = Field(description="Ids of the failed items (F1, F2, ...) this change addresses")
    change: str = Field(description="What to change in this file, concretely, following the paper")


class NotFixable(BaseModel):
    item: str
    why: str


class RepairPlan(BaseModel):
    fixes: list[FileFix]
    not_fixable: list[NotFixable]


def _leaves(results_path: Path, category: str | None) -> list[tuple[str, dict]]:
    leaves = json.loads(results_path.read_text()).get("leaves", {})
    return [(lid, v) for lid, v in leaves.items()
            if not v.get("error") and (not category or v.get("category") in (None, category))]


def failed_items(results_path: Path, category: str | None) -> list[dict]:
    out = []
    for lid, v in _leaves(results_path, category):
        if v.get("score") != 0:
            continue
        out.append({"fid": f"F{len(out) + 1}", "leaf_id": lid, "requirement": v.get("requirements", ""),
                    "reason": (v.get("reason") or "")[:MAX_REASON_CHARS]})
    return out


def passed_items(results_path: Path, category: str | None) -> list[str]:
    """충족한 항목의 요구 사항. 고치다가 이것들을 깨지 않게 계획 호출에 같이 보여 준다."""
    return [v.get("requirements", "") for _, v in _leaves(results_path, category) if v.get("score") == 1]


def clean_path(path: str) -> str | None:
    """고쳐도 되는 경로면 정리해서, 아니면 None."""
    p = path.strip().replace("\\", "/").lstrip("./")
    parts = PurePosixPath(p).parts
    if not p or ".." in parts or p.startswith("/"):
        return None
    if p in EDITABLE_TOP:
        return p
    if parts[0] != "src":
        p = "src/" + p
    return p if p.endswith(".py") else None


def compile_errors(agent: Agent) -> dict[str, str]:
    """문법 오류가 있는 파일 → 오류. 경로는 '/'로 맞춘다."""
    return {PurePosixPath(Path(k).as_posix()).as_posix(): v for k, v in agent._compile_errors().items()}


def snapshot(sub: Path, before: Path) -> None:
    if not before.exists():
        shutil.copytree(sub, before, ignore=shutil.ignore_patterns("__pycache__"))


def diff(before: Path, sub: Path, paths: list[str]) -> str:
    chunks = []
    for p in paths:
        old = (before / p).read_text().splitlines(keepends=True) if (before / p).is_file() else []
        new = (sub / p).read_text().splitlines(keepends=True) if (sub / p).is_file() else []
        chunks += difflib.unified_diff(old, new, f"a/{p}", f"b/{p}")
    return "".join(chunks)


def _loose_find(text: str, old: str) -> tuple[int, int] | None:
    """줄 끝 공백만 다른 곳을 찾는다. 딱 한 곳일 때만 (시작, 끝) 글자 위치를 돌려준다."""
    want = [x.rstrip() for x in old.splitlines()]
    while want and not want[-1]:
        want.pop()
    while want and not want[0]:
        want.pop(0)
    if not want:
        return None
    lines = text.splitlines(keepends=True)
    got = [x.rstrip() for x in lines]
    hits = [i for i in range(len(got) - len(want) + 1) if got[i:i + len(want)] == want]
    if len(hits) != 1:
        return None
    start = sum(len(x) for x in lines[:hits[0]])
    return start, start + sum(len(x) for x in lines[hits[0]:hits[0] + len(want)])


def apply_edits(text: str, edits: list[tuple[str, str]]) -> tuple[str, list[str]]:
    """SEARCH/REPLACE 블록을 차례로 적용한다. 맞지 않는 블록이 있으면 그 이유를 돌려준다."""
    problems = []
    for n, (old, new) in enumerate(edits, 1):
        if not old.strip():
            problems.append(f"block {n}: empty SEARCH")
            continue
        count = text.count(old)
        if count == 1:
            text = text.replace(old, new, 1)
            continue
        if count > 1:
            problems.append(f"block {n}: SEARCH matches {count} places")
            continue
        span = _loose_find(text, old)
        if span is None:
            problems.append(f"block {n}: SEARCH not found")
            continue
        s, e = span
        if text[s:e].endswith("\n") and new and not new.endswith("\n"):
            new += "\n"
        text = text[:s] + new + text[e:]
    return text, problems


def edit_file(agent: Agent, path: str, instruction: str) -> str:
    """파일 하나를 고친다. 'patch'(블록 적용), 'rewrite'(블록이 맞지 않아 전체를 다시 씀), 'new'(새 파일)."""
    target = agent.sub / path
    if not target.is_file():
        agent._write_file("R-fix", path, instruction)
        return "new"
    old = target.read_text()
    text = agent.llm.chat("R-edit", agent._prefix() + agent._context() + [
        {"role": "user", "content": f"{instruction}\n\n{EDIT_FORMAT.format(path=path)}"}])
    edits = EDIT_RE.findall(text)
    new, problems = apply_edits(old, edits)
    if edits and not problems:
        target.write_text(new)
        return "patch"
    agent.log(f"R {path}: edit blocks did not apply ({'; '.join(problems) or 'no blocks'}), rewriting the file")
    agent._write_file("R-fix", path, instruction)
    return "rewrite"


def repair(run_dir: Path, rep_dir: Path, before: Path, paper_dir: Path, results_path: Path,
           category: str | None) -> dict:
    """한 바퀴 고친다. run_dir/submission을 고치고, 고치기 전 코드는 before에 남긴다(이미 있으면 그대로 둔다)."""
    rep_dir.mkdir(parents=True, exist_ok=True)
    addendum = (paper_dir / "addendum.md").read_text() if (paper_dir / "addendum.md").exists() else None
    agent = Agent(run_dir, (paper_dir / "paper.md").read_text(), addendum)
    agent.llm = LLM(rep_dir)  # 수정 단계 호출은 따로 센다(에이전트 기록과 섞지 않는다)
    sub = agent.sub

    items = failed_items(results_path, category)
    summary: dict = {"failed_items": len(items), "fixes": [], "not_fixable": [], "changed_files": [], "reverted": [],
                     "edit_modes": {}}
    if not items:
        (rep_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
        print("no failed items", flush=True)
        return summary
    snapshot(sub, before)
    start = rep_dir / "submission_start"  # 이 바퀴를 시작할 때 코드(바뀐 내용 diff, 되돌리기용)
    if start.exists():
        # 이 바퀴를 전에 시작했다가 멈췄다(Claude 사용 한도 등): 반쯤 고친 코드를 버리고 시작할 때 코드로 다시 한다.
        # 고치기 계획(plan.json)은 그대로 쓴다
        shutil.rmtree(sub, ignore_errors=True)
        shutil.copytree(start, sub)
    else:
        shutil.copytree(sub, start, ignore=shutil.ignore_patterns("__pycache__"))

    listing = "\n\n".join(f"{x['fid']}: {x['requirement']}\n  Judge's reason: {x['reason']}" for x in items)
    keep = passed_items(results_path, category)[:MAX_KEEP_ITEMS]
    keep_text = ("\n\nThese rubric items were judged satisfied. Keep them satisfied: do not remove or break the code they check.\n"
                 "<satisfied_items>\n" + "\n".join(f"- {r[:300]}" for r in keep) + "\n</satisfied_items>") if keep else ""
    plan_path = rep_dir / "plan.json"
    if plan_path.exists():
        plan = RepairPlan.model_validate_json(plan_path.read_text())
    else:
        text = agent.llm.chat("R-plan", agent._prefix() + agent._context() + [{"role": "user", "content": f"""An automated judge read your codebase and checked it against the grading rubric of the paper.
These rubric items were judged NOT satisfied. Each comes with the judge's reasoning:
<failed_items>
{listing}
</failed_items>{keep_text}

Plan how to change the code so that it satisfies the failed items, following the paper exactly.
- Group the changes by file. For each file to change (or create), list the item ids it addresses and describe the change concretely.
- Change at most {MAX_REPAIR_FILES} files: Python files under src/, README.md, reproduce.sh or requirements.txt.
- Only change what the items need, and keep everything that already works.
- Implement the requirement for real. Do not just add comments or docstrings that claim it is done, and never hard-code the paper's reported numbers as results.
- If you are sure the code already does what an item asks, do not change code only to convince the judge:
  list the item under not_fixable and say where it is implemented.
- If an item cannot be satisfied by changing code (for example it needs results from actually running the experiments),
  list it under not_fixable with the reason, and do not plan a change for it."""}],
            response_format={"type": "json_schema", "json_schema": {"name": "repair_plan", "schema": RepairPlan.model_json_schema()}})
        plan = RepairPlan.model_validate_json(text)
        plan_path.write_text(plan.model_dump_json(indent=1))

    by_fid = {x["fid"]: x for x in items}
    fixes: list[tuple[str, FileFix]] = []
    for f in plan.fixes:
        p = clean_path(f.path)
        if p and p not in [x[0] for x in fixes] and any(i in by_fid for i in f.items):
            fixes.append((p, f))
    fixes = fixes[:MAX_REPAIR_FILES]
    summary["not_fixable"] = [{"leaf_id": by_fid[n.item]["leaf_id"], "requirement": by_fid[n.item]["requirement"], "why": n.why}
                              for n in plan.not_fixable if n.item in by_fid]

    for path, f in fixes:
        if agent.llm.calls_so_far() >= MAX_CALLS - 2:
            break
        old = (sub / path).read_text() if (sub / path).is_file() else None
        targets = "\n".join(f"- {by_fid[i]['requirement']}\n  Judge's reason: {by_fid[i]['reason']}" for i in f.items if i in by_fid)
        verb = "Change" if old is not None else "Create"
        instruction = (f"{verb} `{path}` so that the codebase satisfies these rubric items:\n{targets}\n\n"
                       f"Planned change for this file: {f.change}\n\n"
                       "Implement it for real; do not only add comments. Keep everything else in the file as it is, "
                       "and keep it consistent with the other files (names, imports, command-line options).")
        summary["edit_modes"][path] = edit_file(agent, path, instruction)
        if path.endswith(".py"):
            errors = compile_errors(agent)
            if path in errors:
                agent._write_file("R-fix", path, f"The new version of `{path}` fails `python -m py_compile` with:\n"
                                                 f"{errors[path]}\nFix it. Keep the planned change: {f.change}")
                if path in compile_errors(agent):  # 그래도 안 되면 원래대로
                    if old is None:
                        (sub / path).unlink()
                    else:
                        (sub / path).write_text(old)
                    summary["reverted"].append(path)
                    agent.log(f"R reverted {path} (syntax error)")
                    continue
        new = (sub / path).read_text()
        if new != old:
            summary["changed_files"].append(path)
            summary["fixes"].append({"path": path, "change": f.change, "new_file": old is None,
                                     "items": [by_fid[i]["leaf_id"] for i in f.items if i in by_fid]})
            agent.log(f"R changed {path} ({summary['edit_modes'][path]})")
    if (sub / "reproduce.sh").exists():
        (sub / "reproduce.sh").chmod(0o755)

    (rep_dir / "changes.diff").write_text(diff(start, sub, summary["changed_files"]))
    calls = [json.loads(line) for line in (rep_dir / "calls.jsonl").read_text().splitlines() if line.strip()] \
        if (rep_dir / "calls.jsonl").exists() else []
    summary["usage"] = {"calls": len(calls), "input_tokens": sum(c["input_tokens"] for c in calls),
                        "cached_tokens": sum(c.get("cached_tokens", 0) for c in calls),
                        "output_tokens": sum(c["output_tokens"] for c in calls), "sec": round(sum(c["sec"] for c in calls), 1)}
    (rep_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    print(json.dumps({k: summary[k] for k in ("failed_items", "changed_files", "reverted", "edit_modes", "usage")},
                     ensure_ascii=False), flush=True)
    print(f"not fixable: {len(summary['not_fixable'])}", flush=True)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--paper-dir", required=True)
    ap.add_argument("--results", required=True, help="첫 검증 결과 results/<run>.json")
    ap.add_argument("--category", default=None, help="검증한 항목 종류(예: Code Development). 이 종류의 미충족 항목만 고친다")
    ap.add_argument("--round", type=int, default=1, help="몇 번째 수정 바퀴인가(기록 폴더가 바퀴마다 다르다)")
    args = ap.parse_args()
    run_dir = Path("data/agent_runs") / args.run_id
    rep_dir = run_dir / "repair" if args.round <= 1 else run_dir / "repair" / f"round{args.round}"
    repair(run_dir, rep_dir, run_dir / "submission_before_repair", Path(args.paper_dir), Path(args.results), args.category)


if __name__ == "__main__":
    main()
