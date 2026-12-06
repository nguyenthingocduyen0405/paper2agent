"""agent/rubric_graph.py (RUBRIC_MODE=deep): LLM 대신 정해진 답을 돌려주는 가짜로 그래프 흐름을 확인한다."""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

PAPER = ("We train the ResNet-18 model using Adam with learning rate 1e-3 for 50 epochs. "
         "Images are resized to 224 by 224 pixels and normalized with ImageNet statistics. "
         "The loss is the cross entropy between the predicted and true labels. "
         "We report top-1 accuracy on the CIFAR-10 test set after training.")


def item(req: str, ev: str, cat: str = "Code Development") -> dict:
    return {"requirement": req, "category": cat, "evidence": ev}


DRAFT = {"title": "Test Paper", "sections": [
    {"name": "Training", "items": [item("Train ResNet-18 with Adam", "train the ResNet-18 model using Adam"),
                                   item("Use cross entropy loss", "The loss is the cross entropy")]},
    {"name": "Evaluation", "items": [item("Report top-1 accuracy on CIFAR-10", "report top-1 accuracy on the CIFAR-10",
                                          "Result Analysis")]},
    {"name": "Data", "items": [item("Normalize images with ImageNet statistics", "normalized with ImageNet statistics")]},
], "out_of_scope": [{"part": "Results with LLaMA-65B", "reason": "weights need permission"}]}
ANSWERS = {
    "draft": DRAFT,
    # 1회차: 첫 항목을 둘로 나눈다
    "split_r1_s1": {"items": [
        {"index": 1, "keep_as_is": False, "children": [
            item("Model is ResNet-18", "train the ResNet-18 model"),
            item("Optimizer is Adam with lr 1e-3 for 50 epochs", "using Adam with learning rate 1e-3 for 50 epochs")]},
        {"index": 2, "keep_as_is": True, "children": []}]},
    # 2회차: 리프 3개 중 둘째를 다시 둘로
    "split_r2_s1": {"items": [
        {"index": 1, "keep_as_is": True, "children": []},
        {"index": 2, "keep_as_is": False, "children": [
            item("Learning rate is 1e-3", "Adam with learning rate 1e-3"),
            item("Training runs 50 epochs", "learning rate 1e-3 for 50 epochs")]},
        {"index": 3, "keep_as_is": True, "children": []}]},
    # 3회차: 2회차에서 새로 생긴 리프 2개만 받는다
    "split_r3_s1": {"items": [{"index": 1, "keep_as_is": True, "children": []},
                              {"index": 2, "keep_as_is": True, "children": []}]},
    # 영역 2: 1회차 답이 형식에 맞지 않는다 → 이 영역은 초안 그대로 두고 멈춘다
    "split_r1_s2": "not json",
    # 영역 3: 형식은 맞지만 이 단계가 채울 필드(items)가 비었다 → 형식이 틀린 답과 같이 멈춘다
    "split_r1_s3": {"title": "Test Paper", "items": []},
    "review": {"edits": [
        {"action": "remove", "target": "1.4", "reason": "duplicate"},
        {"action": "add", "target": "2", "reason": "missing",
         "item": item("Resize images to 224x224", "Images are resized to 224 by 224 pixels")},
        {"action": "fix", "target": "2.1", "reason": "category",
         "item": item("Report top-1 accuracy on the CIFAR-10 test set", "report top-1 accuracy on the CIFAR-10 test set",
                      "Result Analysis")},
        {"action": "remove", "target": "9.9", "reason": "no such item"}]},
}


class FakeLLM:
    calls: list[tuple[str, list[dict]]] = []
    formats: list[str] = []
    lock = threading.Lock()

    def __init__(self, run_dir: Path):
        self.run_dir = run_dir

    def chat(self, step: str, messages: list[dict], **kwargs) -> str:
        with self.lock:
            self.calls.append((step, messages))
            self.formats.append(json.dumps(kwargs["response_format"], sort_keys=True))
        a = ANSWERS[step]
        return a if isinstance(a, str) else json.dumps(a)


def test_deep_rubric_graph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("langgraph")  # 에이전트 이미지에만 있다
    from agent import rubric_graph

    FakeLLM.calls, FakeLLM.formats = [], []
    monkeypatch.setattr(rubric_graph, "LLM", FakeLLM)
    rubric, title = rubric_graph.make_rubric_deep(tmp_path, PAPER, None)
    # 답 형식이 모든 호출에서 같아야 claude-bridge에서 논문(system) 캐시를 같이 쓴다
    assert len(set(FakeLLM.formats)) == 1 and len(FakeLLM.formats) == len(FakeLLM.calls)

    assert title == "Test Paper"
    steps = [s for s, _ in FakeLLM.calls]
    assert steps[0] == "draft" and steps[-1] == "review"
    assert sorted(steps[1:-1]) == ["split_r1_s1", "split_r1_s2", "split_r1_s3", "split_r2_s1", "split_r3_s1"]
    # 논문은 매번 system 메시지에 있고(캐시), user 메시지는 하나다
    for _, messages in FakeLLM.calls:
        assert [m["role"] for m in messages] == ["system", "user"]
        assert PAPER in messages[0]["content"] and PAPER not in messages[1]["content"]

    train, evaluation, data = rubric["sub_tasks"]
    leaves = [x["requirements"] for x in rubric_graph.tree_leaves(train)]
    # 리프 4개(ResNet, lr, epochs, loss) 중 4번째(loss)는 검토에서 빠졌다
    assert leaves == ["Model is ResNet-18", "Learning rate is 1e-3", "Training runs 50 epochs"]
    optimizer = train["sub_tasks"][0]["sub_tasks"][1]
    assert optimizer["task_category"] is None and "paper_evidence" not in optimizer  # 나뉜 항목은 리프가 아니다
    assert [x["requirements"] for x in evaluation["sub_tasks"]] == [
        "Report top-1 accuracy on the CIFAR-10 test set", "Resize images to 224x224"]
    assert [x["requirements"] for x in data["sub_tasks"]] == ["Normalize images with ImageNet statistics"]
    assert all(x["evidence_found"] for x in rubric_graph.tree_leaves(rubric))
    assert rubric["requirements"] == 'The core contributions of the paper "Test Paper" have been reproduced.'
    # 초안이 평가에서 뺀 부분은 기준 루트에 남는다(웹이 보여 준다)
    assert rubric["out_of_scope"] == [{"part": "Results with LLaMA-65B", "reason": "weights need permission"}]

    log = json.loads((tmp_path / "prepare" / "rubric_log.json").read_text())
    assert log["split_s1"] == {"r1": 2, "r2": 2, "r3": 0}
    assert log["split_s2"] == log["split_s3"] == {"r1": "invalid answer, stopped"}
    assert log["review"] == {"remove": 1, "add": 1, "fix": 1, "skipped": 1}
    assert log["leaves_before_review"] == 6 and log["leaves"] == 6
    assert json.loads((tmp_path / "prepare" / "status.json").read_text())["step"] == "done"
    assert (tmp_path / "prepare" / "split_r1_s2.invalid.txt").exists()
    assert (tmp_path / "prepare" / "split_r1_s3.invalid.txt").exists()

    # 다시 돌리면 남긴 답을 쓰고 LLM을 다시 부르지 않는다(형식이 틀렸던 답만 다시 묻는다)
    FakeLLM.calls = []
    rubric_graph.make_rubric_deep(tmp_path, PAPER, None)
    assert sorted(s for s, _ in FakeLLM.calls) == ["split_r1_s2", "split_r1_s3"]


def test_too_short_draft_is_asked_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """모델이 기준을 글로 먼저 쓰고 답에는 한 항목만 넣은 일이 있었다: 그런 초안은 남기지 않고 한 번 더 묻는다."""
    pytest.importorskip("langgraph")
    from agent import rubric_graph

    stub = {"title": "Test Paper", "sections": [{"name": "Only", "items": [item("Do everything", "train the ResNet-18 model")]}]}
    seq = {"draft": [stub, DRAFT]}

    class Flaky(FakeLLM):
        def chat(self, step, messages, **kwargs):
            if step in seq and seq[step]:
                with self.lock:
                    self.calls.append((step, messages))
                return json.dumps(seq[step].pop(0))
            return super().chat(step, messages, **kwargs)

    FakeLLM.calls, FakeLLM.formats = [], []
    monkeypatch.setattr(rubric_graph, "LLM", Flaky)
    rubric, _ = rubric_graph.make_rubric_deep(tmp_path, PAPER, None)
    assert [s for s, _ in FakeLLM.calls].count("draft") == 2
    assert (tmp_path / "prepare" / "draft.invalid.txt").exists()
    assert json.loads((tmp_path / "prepare" / "draft.json").read_text()) == DRAFT
    assert len(rubric["sub_tasks"]) == 3

    # 두 번 다 짧으면 실패한다(한 항목짜리 기준으로 채점하지 않는다)
    seq["draft"] = [stub, stub]
    (tmp_path / "again").mkdir()
    with pytest.raises(ValueError, match="only 1 items"):
        rubric_graph.make_rubric_deep(tmp_path / "again", PAPER, None)


def test_draft_problem_threshold():
    from agent.prepare import Item, Section, draft_problem

    one = [Section(name="s", items=[Item(requirement="r", category="Code Development", evidence="e")])]
    assert draft_problem(one, 1_000) and draft_problem(one, 50_000)
    three = [Section(name="s", items=[Item(requirement=f"r{i}", category="Code Development", evidence="e") for i in range(3)])]
    assert draft_problem(three, 1_000) is None and "expected at least 8" in draft_problem(three, 50_000)


def test_rubric_step_label(tmp_path: Path):
    from web.views import _rubric_step_label

    assert _rubric_step_label(tmp_path) == "채점 기준 설계"  # basic 모드는 status.json이 없다
    (tmp_path / "prepare").mkdir()
    status = tmp_path / "prepare" / "status.json"
    status.write_text(json.dumps({"step": "split", "sections": 6, "sections_done": 2}))
    assert _rubric_step_label(tmp_path) == "채점 기준 설계 (영역별 세분화 2/6)"
    status.write_text(json.dumps({"step": "review", "sections": 6, "sections_done": 6}))
    assert _rubric_step_label(tmp_path) == "채점 기준 설계 (전체 검토)"
    status.write_text("{broken")
    assert _rubric_step_label(tmp_path) == "채점 기준 설계"


def test_collapse_single():
    pytest.importorskip("langgraph")
    from agent.rubric_graph import collapse_single

    def n(name, *kids):
        return {"id": name, "requirements": name, "sub_tasks": list(kids)}

    section = n("S", n("a", n("a1", n("a1x"))), n("b", n("b1"), n("b2")))
    collapse_single(section)
    assert [c["id"] for c in section["sub_tasks"]] == ["a1x", "b"]  # a > a1 > a1x 사슬은 리프 하나로
    assert [c["id"] for c in section["sub_tasks"][1]["sub_tasks"]] == ["b1", "b2"]
    only = n("S", n("x"))
    collapse_single(only)
    assert [c["id"] for c in only["sub_tasks"]] == ["x"]  # 영역 노드는 그대로 둔다


GRID_ANSWER = {"grids": [
    # 같은 표가 두 덩어리로 온다 → 노드 하나로 모은다. 방법 이름의 공백·대소문자 중복은 뺀다
    {"name": "Table 1", "section": 1, "methods": ["ResNet-18", " ResNet-18 ", "resnet-18", "ViT"],
     "settings": ["CIFAR-10", "CIFAR-100"], "evidence": "report top-1 accuracy on the CIFAR-10 test set"},
    {"name": "Table 1", "section": 1, "methods": ["MLP"], "settings": ["CIFAR-10"],
     "evidence": "report top-1 accuracy on the CIFAR-10 test set"},
    # 영역 번호가 틀림 → 따로 모은 영역으로
    {"name": "Figure 2", "section": 9, "methods": ["ResNet-18"], "settings": ["ImageNet"], "evidence": "not in the paper"},
    # 칸이 상한(4)을 넘는다 → 방법마다 한 항목
    {"name": "Table 3", "section": 2, "methods": ["A", "B", "C"], "settings": ["s1", "s2"],
     "evidence": "report top-1 accuracy on the CIFAR-10 test set"},
    # 논문 전체 상한(10)을 넘는다 → 넣지 않는다
    {"name": "Table 4", "section": 2, "methods": ["A", "B"], "settings": ["s1", "s2"], "evidence": "x"},
    {"name": "Table 5", "section": 2, "methods": [], "settings": ["s1"], "evidence": "x"},
]}


def test_deep_rubric_graph_with_grid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("langgraph")
    from agent import rubric_graph

    monkeypatch.setattr(rubric_graph, "GRID", True)
    monkeypatch.setattr(rubric_graph, "GRID_MAX_CELLS", 4)
    monkeypatch.setattr(rubric_graph, "GRID_MAX_TOTAL", 10)
    monkeypatch.setitem(ANSWERS, "grid", GRID_ANSWER)
    FakeLLM.calls, FakeLLM.formats = [], []
    monkeypatch.setattr(rubric_graph, "LLM", FakeLLM)
    rubric, _ = rubric_graph.make_rubric_deep(tmp_path, PAPER, None)

    steps = [s for s, _ in FakeLLM.calls]
    assert steps[0] == "draft" and sorted(steps[-2:]) == ["grid", "review"]  # 검토와 격자는 마지막에 동시에
    # 모든 단계가 같은 형식이고(캐시), 그 형식에 격자 필드가 있다
    assert len(set(FakeLLM.formats)) == 1 and "grids" in FakeLLM.formats[0]
    prompts = {s: m[1]["content"] for s, m in FakeLLM.calls}
    assert "Equation 7" in prompts["review"]
    assert "1. Training" in prompts["grid"] and "- Results with LLaMA-65B" in prompts["grid"]

    train, evaluation, data, extra = rubric["sub_tasks"]
    table1 = train["sub_tasks"][-1]
    assert table1["requirements"] == "Code has been written to run every configuration reported in Table 1."
    assert [x["requirements"] for x in table1["sub_tasks"]] == [
        "Code has been written to run ResNet-18 on CIFAR-10, as reported in Table 1.",
        "Code has been written to run ResNet-18 on CIFAR-100, as reported in Table 1.",
        "Code has been written to run ViT on CIFAR-10, as reported in Table 1.",
        "Code has been written to run ViT on CIFAR-100, as reported in Table 1.",
        "Code has been written to run MLP on CIFAR-10, as reported in Table 1."]
    assert all(x["task_category"] == "Code Development" and x["evidence_found"] for x in table1["sub_tasks"])
    assert table1["weight"] == 1  # 격자 노드는 영역 안의 다른 항목과 같은 무게 하나
    assert table1["grid"] is True  # judge가 이 노드의 칸을 한 번에 채점한다(judge/rubric.py)
    table3 = evaluation["sub_tasks"][-1]
    assert [x["requirements"] for x in table3["sub_tasks"]] == [
        f"Code has been written to run {m} on every setting reported in Table 3 (s1, s2)." for m in "ABC"]
    # 영역 번호가 틀린 격자는 따로 모은 영역에 들어가고, 하위 항목이 하나뿐이라 리프로 접힌다
    assert extra["requirements"] == rubric_graph.GRID_SECTION
    assert [x["requirements"] for x in extra["sub_tasks"]] == [
        "Code has been written to run ResNet-18 on ImageNet, as reported in Figure 2."]
    assert extra["sub_tasks"][0]["evidence_found"] is False
    assert all("Table 4" not in x["requirements"] for x in rubric_graph.tree_leaves(rubric))

    log = json.loads((tmp_path / "prepare" / "rubric_log.json").read_text())
    assert log["grid_enabled"] is True
    assert log["grid"] == {"entries": 6, "nodes": 3, "items": 9, "per_method": 1,
                           "skipped": ["Table 4: 4 items over the limit", "Table 5: empty"],
                           "captions_from_paper": 0, "appendix_tables": []}  # 이 논문에는 caption도 References도 없다


LAYOUT_PAPER = "\n".join([
    "We report top-1 accuracy on the CIFAR-10 test set after training (Table 1); Table 8 has the step sizes.",
    "Table 1. Top-1 accuracy $(\\uparrow)$ of each model on CIFAR.",
    "\\section*{References}",
    "He, K. et al. Deep residual learning. 2016.",
    "Table 6. Accuracy with $\\lambda$ from 0.1 to 1 on CIFAR-10.",
    "Table 8. Step sizes for every model.",
])


def test_grid_nodes_use_paper_captions_and_fold_appendix_tables(monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("langgraph")
    from agent import rubric_graph
    from agent.paper_layout import PaperLayout
    from agent.prepare import _norm

    G = rubric_graph.Grid
    grids = [
        # 본문 표: LLM은 caption을 유니코드로 적었다 → 원문 caption을 그대로 쓴다
        G(name="Table 1", section=1, methods=["ResNet-18", "ViT"], settings=["CIFAR-10"],
          evidence="Top-1 accuracy (↑) of each model on CIFAR."),
        # 본문이 가리키지 않는 부록 표: 칸 대신 항목 하나. 두 덩어리로 와도 하나
        G(name="Table 6", section=2, methods=["ResNet-18"], settings=["lambda=0.1", "lambda=1"], evidence="x"),
        G(name="Table 6", section=2, methods=["ViT"], settings=["lambda=0.1"], evidence="x"),
        # 부록이지만 본문이 가리킨다 → 칸을 만든다
        G(name="Table 8", section=2, methods=["A", "B"], settings=["s1"], evidence="Step sizes for every model."),
        # caption을 못 찾는다 → LLM이 적은 문장, 부록으로 보지 않는다
        G(name="Figure 3", section=1, methods=["A"], settings=["s1"], evidence="not in the paper at all"),
    ]
    layout = PaperLayout(LAYOUT_PAPER)
    out, log = rubric_graph.grid_nodes(grids, 2, [_norm(LAYOUT_PAPER)], layout)
    by_req = {node["requirements"]: (sec, node) for sec, node in out}

    sec, t1 = by_req["Code has been written to run every configuration reported in Table 1."]
    assert sec == 1 and t1["grid"] is True and len(t1["sub_tasks"]) == 2
    assert all(c["paper_evidence"] == "Table 1. Top-1 accuracy $(\\uparrow)$ of each model on CIFAR." and c["evidence_found"]
               for c in t1["sub_tasks"])
    sec, t8 = by_req["Code has been written to run every configuration reported in Table 8."]
    assert t8["grid"] is True and [c["requirements"] for c in t8["sub_tasks"]] == [
        "Code has been written to run A on s1, as reported in Table 8.",
        "Code has been written to run B on s1, as reported in Table 8."]
    folded = [(s, n) for s, n in out if "appendix result" in n["requirements"]]
    assert len(folded) == 1
    sec, t6 = folded[0]
    assert sec == 2 and not t6["sub_tasks"] and "grid" not in t6 and t6["task_category"] == "Code Development"
    assert t6["requirements"] == ("Code has been written to run every configuration reported in Table 6, an appendix result: "
                                  "ResNet-18, ViT on lambda=0.1, lambda=1.")
    assert t6["paper_evidence"].startswith("Table 6. Accuracy with $\\lambda$") and t6["evidence_found"]
    _, f3 = by_req["Code has been written to run every configuration reported in Figure 3."]
    assert f3["sub_tasks"][0]["paper_evidence"] == "not in the paper at all" and not f3["sub_tasks"][0]["evidence_found"]
    assert log["captions_from_paper"] == 4 and log["appendix_tables"] == ["Table 6"] and log["items"] == 6

    # GRID_APPENDIX=cells: 부록 표도 다른 표처럼 칸을 만든다(예전 동작)
    monkeypatch.setattr(rubric_graph, "GRID_APPENDIX", "cells")
    out2, log2 = rubric_graph.grid_nodes(grids, 2, [_norm(LAYOUT_PAPER)], layout)
    t6_cells = [n for _, n in out2 if n["requirements"].endswith("reported in Table 6.")]
    assert len(t6_cells) == 1 and len(t6_cells[0]["sub_tasks"]) == 3 and log2["appendix_tables"] == []


def test_folded_item_lists_at_most_twelve_names():
    pytest.importorskip("langgraph")
    from agent import rubric_graph

    assert rubric_graph._listing([f"m{i}" for i in range(15)]) == ", ".join(f"m{i}" for i in range(12)) + " and 3 more"
    assert rubric_graph._listing(["a", "b"]) == "a, b"


def test_grid_off_keeps_the_old_calls():
    """RUBRIC_GRID를 끄면(기본) 답 형식과 검토 지시가 격자 단계가 없던 때와 같다."""
    pytest.importorskip("langgraph")
    from agent import rubric_graph

    rg = rubric_graph.RubricGraph(None, "", [])
    assert rg.grid_on is False and rg.answer_fmt == rubric_graph.ANSWER_FORMAT
    assert "grids" not in json.dumps(rg.answer_fmt)
    assert "grid" not in rg.graph.get_graph().nodes
    text = rubric_graph.REVIEW.format(rubric="X", equations="")
    assert "it does not count.\n  target = the number of the section" in text and "Equation" not in text


def test_match_cap_default():
    from agent import rubric_compare

    assert rubric_compare.MATCH_MAX_NODES == 3 and "deeper ids), at most 3. A node" in rubric_compare.INSTRUCTION
