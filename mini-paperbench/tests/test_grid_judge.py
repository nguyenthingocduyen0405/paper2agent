"""실험 격자 칸을 한 번에 채점하기: 리프 묶기(judge/rubric.py, generate_tasks.py), 워커가 칸마다 결과를 남기기,
judge_group이 답에서 빠진 칸을 다시 묻고 혼자 채점하기."""
from __future__ import annotations

import collections
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

fakeredis = pytest.importorskip("fakeredis")

from judge import common, generate_tasks, judge, rubric, worker  # noqa: E402


def _leaf(i: str, cat: str = "Code Development") -> dict:
    return {"id": i, "requirements": f"req {i}", "task_category": cat, "sub_tasks": []}


def _tree() -> dict:
    return {"id": "root", "requirements": "Root", "sub_tasks": [
        {"id": "s1", "requirements": "Section 1", "sub_tasks": [
            _leaf("a"),
            {"id": "g1", "requirements": "Table 1 grid", "grid": True,
             "sub_tasks": [_leaf("c1"), _leaf("c2"), _leaf("c3"), _leaf("x", "Result Analysis")]},
            {"id": "n1", "requirements": "plain node", "sub_tasks": [_leaf("p1"), _leaf("p2")]},
            _leaf("b"),
        ]}]}


def _ids(batches: list[list[dict]]) -> list[list[str]]:
    return [[x["id"] for x in b] for b in batches]


def _paper(tmp_path: Path) -> tuple[Path, Path, list[dict]]:
    paper, sub = tmp_path / "paper", tmp_path / "sub"
    paper.mkdir()
    sub.mkdir()
    (paper / "paper.md").write_text("# Paper\n", encoding="utf-8")
    p = paper / "rubric.json"
    p.write_text(json.dumps(_tree()), encoding="utf-8")
    return paper, sub, rubric.load_leaves(p)


def test_load_leaves_marks_grid_cells_only(tmp_path: Path):
    _, _, leaves = _paper(tmp_path)
    assert {x["id"]: x.get("group") for x in leaves} == {
        "a": None, "c1": "g1", "c2": "g1", "c3": "g1", "x": None, "p1": None, "p2": None, "b": None}
    assert "group" not in leaves[0]  # 격자가 없는 곳의 리프는 예전과 같다


def test_batch_leaves_groups_consecutive_cells_up_to_the_limit(tmp_path: Path):
    _, _, leaves = _paper(tmp_path)
    assert _ids(generate_tasks.batch_leaves(leaves, 12)) == [["a"], ["c1", "c2", "c3"], ["x"], ["p1"], ["p2"], ["b"]]
    assert _ids(generate_tasks.batch_leaves(leaves, 2)) == [["a"], ["c1", "c2"], ["c3"], ["x"], ["p1"], ["p2"], ["b"]]
    assert _ids(generate_tasks.batch_leaves(leaves, 1)) == [[x["id"]] for x in leaves]  # 1이면 묶지 않는다


@pytest.fixture()
def r(monkeypatch):
    monkeypatch.setenv("MOCK_DELAY_SEC", "0")
    return fakeredis.FakeRedis(decode_responses=True)


class Limiter:
    def __init__(self):
        self.tokens: list[int] = []

    def acquire(self, tokens):
        self.tokens.append(tokens)
        return 0.0


def _run_all(r, limiter) -> int:
    cache, state, steps = collections.OrderedDict(), {}, 0
    while worker.multi_step(r, "w1", limiter, cache, state, block_ms=None):
        steps += 1
        assert steps <= 50
    return steps


def test_worker_judges_a_grid_in_one_call_and_saves_each_cell(r, tmp_path: Path, monkeypatch):
    paper, sub, leaves = _paper(tmp_path)
    generate_tasks.enqueue_run(r, "runA", paper, sub, leaves, global_queue=True)
    assert r.xlen(common.k("runA", "tasks")) == 6 and r.get(common.k("runA", "total")) == "8"

    single, groups = [], []

    def fake_leaf(paper_md, addendum, submission_dir, leaf, **kw):
        single.append(leaf["id"])
        return {"score": 1, "verdict": "met", "summary": "s", "reason": "ok",
                "usage": {"calls": 1, "input_tokens": 10, "output_tokens": 5, "cached_tokens": 0}, "parse_retries": 0}

    def fake_group(paper_md, addendum, submission_dir, batch, **kw):
        groups.append([x["id"] for x in batch])
        outs = []
        for i, _ in enumerate(batch):
            v = "not_met" if i == 1 else "met"
            outs.append({"score": int(v == "met"), "verdict": v, "summary": f"칸 {i}", "reason": f"cell {i}",
                         "usage": {"calls": 1 if i == 0 else 0, "input_tokens": 100 if i == 0 else 0,
                                   "output_tokens": 50 if i == 0 else 0, "cached_tokens": 0},
                         "parse_retries": 0, "group_size": len(batch)})
        return outs

    monkeypatch.setattr(worker, "judge_leaf", fake_leaf)
    monkeypatch.setattr(worker, "judge_group", fake_group)
    limiter = Limiter()
    assert _run_all(r, limiter) == 6  # 메시지 6개(격자 3칸이 하나), 리프 8개
    assert groups == [["c1", "c2", "c3"]] and sorted(single) == ["a", "b", "p1", "p2", "x"]
    res = {lid: json.loads(v) for lid, v in r.hgetall(common.k("runA", "results")).items()}
    assert len(res) == 8  # 결과는 칸마다 하나: 진행률(결과 수 / total)이 그대로 맞는다
    assert [res[c]["verdict"] for c in ("c1", "c2", "c3")] == ["met", "not_met", "met"]
    assert [res[c]["requirements"] for c in ("c1", "c2", "c3")] == ["req c1", "req c2", "req c3"]
    assert all(res[c]["group_size"] == 3 for c in ("c1", "c2", "c3")) and "group_size" not in res["a"]
    assert res["c1"]["usage"]["calls"] == 1 and res["c2"]["usage"]["calls"] == 0
    events = [json.loads(e) for e in r.lrange(common.k("runA", "events"), 0, -1)]
    assert sorted(e["leaf_id"] for e in events if e["event"] == "done") == sorted(res)
    assert len(limiter.tokens) == 6
    assert r.llen(common.ACTIVE_RUNS) == 0  # 다 끝난 run으로 본다


def test_mock_grid_run_finishes(r, tmp_path: Path):
    paper, sub, leaves = _paper(tmp_path)
    generate_tasks.enqueue_run(r, "runM", paper, sub, leaves, global_queue=True, mock=True)
    _run_all(r, Limiter())
    res = {lid: json.loads(v) for lid, v in r.hgetall(common.k("runM", "results")).items()}
    assert len(res) == 8 and all(v["verdict"] in judge.VERDICTS for v in res.values())


def _resp(payload, prompt=1000, cached=900, completion=200):
    usage = SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=cached))
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return SimpleNamespace(usage=usage, choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


def _cell(i: int, v: str = "met") -> dict:
    return {"index": i, "reason": f"r{i}", "verdict": v, "summary": f"요약 {i}"}


def test_judge_group_asks_again_then_judges_missing_cells_alone(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://x/v1")
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "m")
    batch = [{"id": f"c{i}", "requirements": f"Code has been written to run M{i} on S, as reported in Table 1.",
              "task_category": "Code Development", "preceding": ["Root", "Table 1 grid"], "group": "g1"}
             for i in (1, 2, 3)]
    answers = [
        "not json",  # 형식이 틀림 → 다시 묻는다
        {"reason": "grid", "verdict": "partial", "summary": "s", "cells": [_cell(1), _cell(2, "not_met")]},  # 3번 칸이 없다
        {"reason": "grid", "verdict": "partial", "summary": "s", "cells": [_cell(2, "met"), _cell(9)]},  # 받은 칸, 없는 번호
        {"reason": "grid", "verdict": "partial", "summary": "s", "cells": []},
    ]
    sent = []

    def fake_call(client, messages, max_tokens=judge.MAX_OUTPUT_TOKENS):
        sent.append((messages, max_tokens))
        return _resp(answers[len(sent) - 1])

    alone = []

    def fake_leaf(paper_md, addendum, submission_dir, leaf, **kw):
        alone.append(leaf["id"])
        return {"score": 0, "verdict": "partial", "summary": "혼자", "reason": "alone",
                "usage": {"calls": 1, "input_tokens": 7, "output_tokens": 3, "cached_tokens": 5}, "parse_retries": 0}

    monkeypatch.setattr(judge, "_call", fake_call)
    monkeypatch.setattr(judge, "judge_leaf", fake_leaf)
    out = judge.judge_group("# Paper", "", tmp_path, batch, mock=False)

    assert len(sent) == 1 + judge.MAX_PARSE_RETRIES and alone == ["c3"]
    assert [o["verdict"] for o in out] == ["met", "not_met", "partial"]  # 처음 받은 판정을 지킨다
    assert out[2]["group_fallback"] is True and all(o["group_size"] == 3 for o in out)
    # 사용량: 격자 호출 4번은 첫 칸에, 혼자 채점한 칸은 자기 것
    assert out[0]["usage"] == {"calls": 4, "input_tokens": 4000, "output_tokens": 800, "cached_tokens": 3600}
    assert out[1]["usage"]["calls"] == 0 and out[2]["usage"]["calls"] == 1
    # system은 리프 하나를 채점할 때와 같고(캐시), 칸은 번호를 달아 user에 있다. 출력 상한은 칸 수만큼 늘어난다
    messages, max_tokens = sent[0]
    assert messages[0] == judge.build_messages("# Paper", "", tmp_path, batch[0])[0]
    assert "1. Code has been written to run M1" in messages[1]["content"]
    assert "3. Code has been written to run M3" in messages[1]["content"]
    assert max_tokens == judge.MAX_OUTPUT_TOKENS + 3 * judge.GROUP_TOKENS_PER_CELL


def test_judge_group_stops_asking_once_every_cell_is_answered(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://x/v1")
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "m")
    batch = [{"id": f"c{i}", "requirements": f"req {i}", "task_category": "Code Development", "preceding": []}
             for i in (1, 2)]
    sent = []
    monkeypatch.setattr(judge, "_call", lambda client, messages, max_tokens=0: sent.append(1) or _resp(
        {"reason": "g", "verdict": "met", "summary": "s", "cells": [_cell(2, "not_met"), _cell(1)]}))
    out = judge.judge_group("# Paper", "", tmp_path, batch, mock=False)
    assert len(sent) == 1
    assert [(o["verdict"], o["score"], o["parse_retries"]) for o in out] == [("met", 1, 0), ("not_met", 0, 0)]


def test_one_answer_format_for_single_and_grid_calls():
    """claude-bridge는 답 형식이 바뀌면 캐시를 못 읽는다: 리프 호출과 격자 호출이 같은 스키마(JudgeOutput)를 쓴다."""
    single = judge.JudgeOutput.model_validate({"reason": "r", "verdict": "met", "summary": "s"})
    assert single.cells == [] and single.score == 1
    assert "cells" in judge.JudgeOutput.model_json_schema()["properties"]
