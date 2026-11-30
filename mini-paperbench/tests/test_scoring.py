"""채점 기준 트리 가중치 점수(web/scoring.py)."""
from __future__ import annotations

import json
from pathlib import Path

from web import scoring


def node(nid, *kids, weight=1, cat=None):
    return {"id": nid, "requirements": nid, "weight": weight, "sub_tasks": list(kids), "task_category": cat}


def test_sections_count_equally_however_finely_they_are_split():
    # A: 1 leaf, met. B: 3 leaves (settings split one by one), 1 met.
    root = node("root", node("A", node("a1")), node("B", node("b1"), node("b2"), node("b3")))
    scores = {"a1": 1, "b1": 1, "b2": 0, "b3": 0}
    assert abs(scoring.tree_score(root, scores) - (1 + 1 / 3) / 2) < 1e-9  # 0.667, while the item ratio is 2/4
    # weights of the rubric are respected
    root["sub_tasks"][0]["weight"] = 3
    assert abs(scoring.tree_score(root, scores) - (3 * 1 + 1 / 3) / 4) < 1e-9


def test_unjudged_and_error_leaves_and_empty_branches_are_left_out():
    root = node("root", node("A", node("a1", cat="Code Development"), node("a2", cat="Result Analysis")),
                node("B", node("b1", cat="Result Analysis")))
    # only Code Development judged: B has no judged leaf, a2 not judged
    assert scoring.tree_score(root, {"a1": 0}) == 0.0
    assert scoring.tree_score(root, {}) is None
    leaves = {"a1": {"score": 1}, "a2": {"error": "timeout"}}
    assert scoring.leaf_scores(leaves) == {"a1": 1}


def test_run_score_reads_the_job_rubric(tmp_path: Path):
    root = node("root", node("A", node("a1")), node("B", node("b1"), node("b2")))
    (tmp_path / "rubric.json").write_text(json.dumps(root))
    s = scoring.run_score(tmp_path, {"a1": {"score": 0}, "b1": {"score": 1}, "b2": {"score": 1}, "x": {"error": "e"}})
    assert s == {"passed": 2, "judged": 3, "errors": 1, "weighted": 0.5}
    assert scoring.pct(s) == 50
    assert scoring.pct({"passed": 2, "judged": 3, "errors": 0}) == 67  # 예전 작업: 항목 수 비율
    assert scoring.run_score(tmp_path / "missing", {"a1": {"score": 1}})["weighted"] is None
