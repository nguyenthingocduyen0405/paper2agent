"""Report areas count execution/result failures; jobs whose generated rubric has nothing to run stop after prepare."""
import json
from pathlib import Path

from web import orchestrator, views


def _leaf(i, cat):
    return {"id": i, "requirements": i, "task_category": cat, "weight": 1, "sub_tasks": []}


def _paper(tmp_path: Path, leaves_by_area: list[list[tuple[str, str]]], generated=True, out_of_scope=None) -> Path:
    root = {"id": "root", "requirements": "root", "weight": 1, "out_of_scope": out_of_scope or [],
            "sub_tasks": [{"id": f"a{n}", "requirements": f"area {n}", "weight": 1,
                           "sub_tasks": [_leaf(i, c) for i, c in area]} for n, area in enumerate(leaves_by_area)]}
    (tmp_path / "rubric.json").write_text(json.dumps(root), encoding="utf-8")
    (tmp_path / "meta.json").write_text(json.dumps({"title": "t", "rubric_generated": generated}), encoding="utf-8")
    return tmp_path


def _row(i, score, cat="Code Development"):
    return {"id": i, "score": score, "verdict": "met" if score else "not_met", "error": None, "category": cat}


def test_areas_count_execution_failures(tmp_path: Path):
    p = _paper(tmp_path, [[("c1", "Code Development"), ("e1", "Code Execution")], [("c2", "Code Development")]])
    job = {"paper_dir": str(p), "title": "t"}
    areas = views._report_areas(job, [_row("c1", 1), _row("c2", 1)], [_row("e1", 0, "Code Execution")])
    assert [a["failed"] for a in areas] == [0, 0]
    assert [a["ex_failed"] for a in areas] == [1, 0]
    assert [len(a["rows"]) for a in areas] == [1, 1]  # appendix A keeps code items only


def test_gate_stops_generated_rubrics_without_execution_items(tmp_path: Path):
    survey = _paper(tmp_path, [[("c1", "Code Development"), ("r1", "Result Analysis")]],
                    out_of_scope=[{"part": "all experiments", "reason": "survey with no experiments of its own"}])
    why = orchestrator._no_experiments(survey)
    assert "실험이 없어" in why and "survey" in why


def test_gate_keeps_papers_with_execution_items_and_human_rubrics(tmp_path: Path):
    a = tmp_path / "a"
    a.mkdir()
    assert orchestrator._no_experiments(_paper(a, [[("c1", "Code Development"), ("e1", "Code Execution")]])) == ""
    b = tmp_path / "b"
    b.mkdir()
    assert orchestrator._no_experiments(_paper(b, [[("c1", "Code Development")]], generated=False)) == ""
