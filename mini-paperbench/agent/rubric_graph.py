"""채점 기준 자세히 만들기 (RUBRIC_MODE=deep). 단계 연결은 LangGraph가 맡는다.

본 그래프
  draft           초안: 논문 전체를 읽고 영역 > 항목을 쓴다 (호출 1회, 항목 수 상한 없음)
  deepen_section  영역마다 따로 세분화 그래프를 돌린다. 영역끼리는 병렬(RUBRIC_PARALLEL개씩)
  review          전체 검토 (호출 1회): 빠진 요구사항은 더하고, 틀린 항목은 고치고, 겹치거나 사소한 항목은 뺀다
  grid            실험 격자 (호출 1회, RUBRIC_GRID=1일 때만, review와 동시에 돈다): 결과를 보고하는 표와 그림마다
                  방법 × 설정 목록을 받아, 칸마다 "그 설정으로 그 방법을 돌리는 코드" 항목을 코드로 만든다.
                  사람 기준(PaperBench)은 이 칸들을 하나하나 적는데 우리 기준은 방법마다 한 항목만 적어서 많이 놓쳤다
                  (2026-12-05: bridging-data-gaps에서 놓친 리프 26개 중 25개, fre 223개 중 201개).
                  같은 설정에서 review에는 "논문 번호가 붙은 식마다 항목 하나" 규칙을 더한다(sapg의 식 2, 7, 8을 놓쳤다).
                  격자 노드는 영역 안에서 가중치 1인 하위 노드 하나라서 칸이 많아도 점수를 독차지하지 않는다.
                  칸의 근거 문장은 표 번호로 원문에서 찾은 caption을 그대로 쓰고, 본문이 가리키지 않는 부록 표는
                  칸을 만들지 않고 항목 하나로 묶는다(agent/paper_layout.py, GRID_APPENDIX)
  finish          빈 노드를 정리하고 (격자 노드를 붙이고) PaperBench 형식 루트로 묶는다
세분화 그래프 (영역 하나)
  split           1회차: 초안의 모든 항목을 본다. 한 번에 확인할 수 없는 항목은 하위 항목으로 나눈다
                  2회차: 그 영역의 모든 리프를 다시 본다 (하위 항목이 2개 이상 나올 때만 나눈다)
                  3회차: 2회차에서 새로 생긴 리프만 본다. 2회차에서 새로 생긴 리프가 없으면 거기서 멈춘다

논문(과 addendum)은 모든 호출의 system 메시지에 둔다. claude-bridge는 user 메시지를 하나로 합쳐 보내므로
user 쪽 글은 프롬프트 캐시에 걸리지 않는다. system에 두면 첫 호출 뒤로는 캐시에서 읽는다.
모든 단계는 같은 답 형식(Answer)을 쓴다. claude-bridge는 답 형식을 StructuredOutput 도구로 바꾸고, 도구 정의는 프롬프트에서
system보다 앞에 온다. 그래서 단계마다 형식이 다르면 논문이 같아도 캐시를 못 읽는다(같은 형식 95% 읽음, 다른 형식 0%).
LLM 호출은 agent/llm.py 그대로다 (호출 수 상한, prepare/calls.jsonl 기록, 재시도).
받은 답은 prepare/<단계>.json에 남긴다. 같은 폴더로 다시 돌리면 이미 받은 답은 다시 묻지 않는다.
세분화나 검토 답이 형식에 맞지 않으면 그 단계만 건너뛰고 나머지는 계속한다 (초안이 틀리면 실패).
기록: prepare/rubric_log.json (회차별로 나눈 수, 검토 결과, 걸린 시간). 진행 상황: prepare/status.json (웹이 읽는다)

그래프 그림(mermaid): python -m agent.rubric_graph --mermaid
"""
from __future__ import annotations

import argparse
import json
import operator
import os
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Annotated, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from pydantic import BaseModel, Field

from agent.llm import LLM
from agent.paper_layout import PaperLayout
from agent.prepare import (COUNT_RULE_FREE, INSTRUCTION_TEMPLATE, SYSTEM, Item, OutOfScope, Section, _norm,
                           draft_problem, rubric_leaf, rubric_node, rubric_root, tree_leaves, write_atomic)

MAX_ROUNDS = 3
# 동시에 세분화하는 영역 수. claude-bridge는 동시 8개 중 judge 워커 6개 몫 말고 2개를 남겨 둔다(k8s/25-claude-bridge.yaml)
PARALLEL = int(os.environ.get("RUBRIC_PARALLEL", "2"))
# 실험 격자 단계(맨 위 설명). 끄면(기본) 호출도, 답 형식도, 검토 지시도 이 단계가 없던 때와 글자 하나까지 같다
GRID = os.environ.get("RUBRIC_GRID", "0") == "1"
# 칸 수 상한. 칸 하나가 judge 호출 하나다. 표 하나가 상한을 넘으면 방법마다 한 항목(모든 설정)으로 줄이고,
# 논문 전체가 상한을 넘으면 그 뒤의 표는 넣지 않는다(rubric_log.json에 남는다)
GRID_MAX_CELLS = int(os.environ.get("RUBRIC_GRID_MAX_CELLS", "40"))
GRID_MAX_TOTAL = int(os.environ.get("RUBRIC_GRID_MAX_TOTAL", "120"))
# 본문이 가리키지 않는 부록 표(agent/paper_layout.py): collapse = 표마다 항목 하나(기본), cells = 다른 표처럼 칸마다 항목.
# 2026-12-06, 8편: 사람 기준과 맞지 않은 칸 112개 중 98개가 부록 표였다. 묶으면(저장한 LLM 답으로 다시 만들어 잼)
# 항목 196 -> 187개, 사람 기준에 있는 항목 비율 77.6 -> 81.0%(맞음만 51.7 -> 53.8%), 사람 기준 리프 덮은 비율은 그대로.
# 빼지 않고 하나로 묶는 까닭: 다른 15편에서는 사람 기준이 부록의 결과 표를 적은 논문이 2편 있었다(lbcs, stay-on-topic)
GRID_APPENDIX = os.environ.get("RUBRIC_GRID_APPENDIX", "collapse")
GRID_LIST_MAX = 12  # 묶은 항목 문장에 이름을 적는 방법/설정 수

DRAFT = (INSTRUCTION_TEMPLATE.format(count_rule=COUNT_RULE_FREE)
         + '\nPut the answer in "title", "sections" and "out_of_scope"; leave "items" and "edits" empty.')

SPLIT = """Below is one section of the grading rubric for reproducing this paper. Its items are numbered.

<section>
{section}
</section>

Make this section as detailed as a careful expert grader would need. For every item decide:
- If the item already states one specific requirement that a grader can check pass or fail in a few minutes,
  keep it as it is: keep_as_is = true and no children.
- Otherwise split it into smaller requirements (children). Each child states one requirement that can be judged
  pass or fail on its own: one method step, formula, architectural detail, data-processing step, the configuration of one
  component (an optimizer with its learning rate, momentum and weight decay is one child, not three), evaluation setting,
  metric, or result claim.

Rules for children:
- Split deeper where the paper describes the core method or an experiment in detail. Do not split routine work into
  trivial programming steps (importing libraries, defining functions, saving files).
- Do not split an item whose parts a grader would check by reading the same few lines of code, such as the settings of
  one optimizer, one model or one data loader. Split settings only when the paper uses different values in different
  experiments.
- Only write requirements that the paper (including its appendix) states. Do not invent values.
- Together, the children of an item must cover everything the item asks for.
- Each child keeps a category: "Code Development", "Code Execution" or "Result Analysis".
- Each child needs its own "evidence": the passage of the paper it comes from, copied word for word, about 5 to 40 words.
  Do not paraphrase, translate, or join passages from different places.
Return exactly one entry per item, in order, with the item's number as "index".
Put the answer in "items"; leave "title", "sections", "out_of_scope" and "edits" empty."""

REVIEW = """Below is the complete grading rubric written for reproducing this paper. Items are numbered section.item.

<rubric>
{rubric}
</rubric>

Check this rubric against the paper as a careful expert grader would, and list the edits it needs:
- "add": a requirement that the paper states and a grader would need, but that no item covers (a method step, formula,
  architectural detail, data-processing step, configuration, evaluation setting, metric, or result claim). Check in particular
  what the experiments need even though it is not the paper's own contribution: loading each dataset and its splits, setting up
  each environment, loading each pretrained model or encoder, implementing each evaluation metric, and implementing every
  baseline the paper compares against. Each of these needs its own "Code Development" item about implementing or loading it;
  an item about running an experiment that uses it does not count.
{equations}  target = the number of the section it belongs to. Give the new item.
- "fix": an item that misstates the paper (a wrong value, formula, setting or claim) or has the wrong category.
  target = the item's number. Give the corrected item.
- "remove": an item that the paper does not state, that repeats another item of the same section, or that is a trivial
  programming step (importing libraries, defining functions, saving files). target = the item's number. A setting that
  several experiments use is not a repeat: each experiment is checked in its own code.
- Items that list the settings of one component one by one (for example the optimizer, its learning rate and its weight
  decay as separate items): "fix" the first of them so that it states all those settings together, and "remove" the others.
Do not rewrite items that are already correct, and do not split items. Every new or corrected item needs its own
"evidence": the passage of the paper it comes from, copied word for word, about 5 to 40 words.
Give a short reason for every edit. Return an empty list if nothing needs changing.
Put the answer in "edits"; leave "title", "sections", "out_of_scope" and "items" empty."""

# RUBRIC_GRID=1일 때 REVIEW의 {equations} 자리에 들어간다. 끄면 빈 글이라 검토 지시가 예전과 같다
REVIEW_EQUATIONS = """  Check also that every numbered equation the code must implement (a loss, objective, update rule, estimator or metric)
  has an item of its own that names the equation number, for example "The critic loss is implemented as in Equation 7".
"""

GRID_PROMPT = """Below are the sections of the grading rubric written for reproducing this paper, numbered.

<sections>
{sections}
</sections>

Parts of the paper that were left out of the rubric (do not list their experiments):
<out_of_scope>
{out_of_scope}
</out_of_scope>

A careful grader checks that the reproduction has code to run every configuration whose results the paper reports, not only
the method in general. List the experiment grids of the paper: every table or figure that reports results of runs the
reproduction must make (main results, comparisons with baselines, ablations, sensitivity studies). For each give:
- "name": its label as written in the paper, for example "Table 1" or "Figure 3".
- "section": the number of the rubric section above that it belongs to.
- "methods": every method, baseline or variant whose results it reports, named as in the paper.
- "settings": every setting it reports them on (a dataset, environment, task, few-shot setting, model size or
  hyperparameter value), named as in the paper. When the table crosses two factors, name each combination once
  (for example "LSUN Church to Landscape drawings, 10-shot").
- "evidence": its caption or the sentence of the paper that introduces it, copied word for word, about 5 to 40 words.
Every method of an entry must be reported on every setting of that entry. When some methods are reported only on some
settings, write one entry for each block in which they all are. Leave out tables and figures that only describe data or
illustrate the method without reporting results, and anything outside the scope of the reproduction (listed above, or in
the addendum if given). Return an empty list if the paper reports no such results.
Put the answer in "grids"; leave "title", "sections", "items", "edits" and "out_of_scope" empty."""


class Split(BaseModel):
    index: int
    keep_as_is: bool
    children: list[Item]


class Edit(BaseModel):
    action: Literal["add", "fix", "remove"]
    target: str
    item: Item | None = None
    reason: str


class Answer(BaseModel):
    """모든 단계가 같이 쓰는 답 형식. 단계마다 한 필드만 채운다(맨 위 설명: 형식이 같아야 캐시를 읽는다)."""
    title: str = Field("", description="Draft only: the paper's title")
    sections: list[Section] = Field([], description="Draft only: the rubric sections")
    items: list[Split] = Field([], description="Split only: one entry per numbered item")
    edits: list[Edit] = Field([], description="Review only: the edits")
    out_of_scope: list[OutOfScope] = Field([], description="Draft only: parts of the paper left out of the rubric")


class Grid(BaseModel):
    name: str = Field(description='The table or figure, for example "Table 1"')
    section: int = Field(description="The number of the rubric section it belongs to")
    methods: list[str] = Field(description="Every method, baseline or variant whose results it reports")
    settings: list[str] = Field(description="Every setting (dataset, environment, task...) it reports them on")
    evidence: str = Field(description="Its caption or the sentence introducing it, copied word for word")


class GridAnswer(Answer):
    """RUBRIC_GRID=1일 때 모든 단계가 같이 쓰는 답 형식(격자 필드가 더 있다). 끄면 Answer 그대로다."""
    grids: list[Grid] = Field([], description="Grid only: the tables and figures that report results")


def answer_format(model: type[BaseModel]) -> dict:
    return {"type": "json_schema", "json_schema": {"name": "answer", "schema": model.model_json_schema()}}


ANSWER_FORMAT = answer_format(Answer)


def _merge(a: dict, b: dict) -> dict:
    return {**a, **b}


class RubricState(TypedDict, total=False):
    title: str
    drafts: list[dict]                                         # 초안의 영역 노드 (나누기 전)
    sections: Annotated[list[tuple[int, dict]], operator.add]  # 세분화를 마친 영역 (순번, 노드). 병렬 가지가 각자 더한다
    reviewed: list[dict]                                       # 검토를 마친 영역 노드
    out_of_scope: list[dict]                                   # 초안이 평가에서 뺀 부분 {part, reason}
    grids: list[tuple[int | None, dict]]                       # 실험 격자 노드 (붙일 영역 순번 또는 None, 노드)
    log: Annotated[dict, _merge]
    rubric: dict


class SectionState(TypedDict, total=False):
    index: int          # 영역 순번 (1부터)
    section: dict       # 영역 노드. 나눈 항목은 sub_tasks가 생긴다
    round: int          # 다음에 돌 회차
    new_ids: list[str]  # 직전 회차에서 새로 생긴 리프
    log: Annotated[dict, _merge]


class RubricGraph:
    """논문 하나의 채점 기준을 만드는 그래프. run_dir은 <paper>/prepare."""

    def __init__(self, run_dir: Path | None, system: str, normed: list[str], paper_md: str = ""):
        self.run_dir, self.system, self.normed = run_dir, system, normed
        self.layout = PaperLayout(paper_md) if paper_md else None  # 격자: caption과 부록 표 찾기
        self.grid_on = GRID
        self.answer_model = GridAnswer if GRID else Answer
        self.answer_fmt = answer_format(self.answer_model)
        self._lock = threading.Lock()
        self._status = {"step": "draft", "sections": 0, "sections_done": 0}
        self.section_graph = self._section_graph()
        self.graph = self._main_graph()

    # ------------------------------------------------------------------ graphs

    def _section_graph(self):
        g = StateGraph(SectionState)
        g.add_node("split", self.split)
        g.add_edge(START, "split")
        g.add_conditional_edges("split", self.more_rounds, ["split", END])
        return g.compile()

    def _main_graph(self):
        g = StateGraph(RubricState)
        g.add_node("draft", self.draft)
        g.add_node("deepen_section", self.deepen_section)
        g.add_node("review", self.review)
        g.add_node("finish", self.finish)
        g.add_edge(START, "draft")
        g.add_conditional_edges("draft", self.fan_out, ["deepen_section"])
        g.add_edge("deepen_section", "review")  # 모든 영역 가지가 끝난 뒤 한 번 돈다
        if self.grid_on:  # 격자는 검토와 같은 단계에서 동시에 돌고, finish는 둘 다 끝나기를 기다린다
            g.add_node("grid", self.grid)
            g.add_edge("deepen_section", "grid")
            g.add_edge(["review", "grid"], "finish")
        else:
            g.add_edge("review", "finish")
        g.add_edge("finish", END)
        return g.compile()

    # ------------------------------------------------------------------ helpers

    def ask(self, step: str, user: str, need: str | None = None, check=None) -> Answer:
        """need: 이 단계 답에 꼭 있어야 하는 필드. 비어 있으면 형식에 맞지 않는 답으로 보고 ValueError를 낸다.
        check: 답을 받아 문제가 있으면 그 이유(문자열)를 돌려주는 함수. 문제가 있으면 남기지 않고 ValueError를 낸다."""
        cache = self.run_dir / f"{step}.json"
        if cache.exists():
            return self.answer_model.model_validate_json(cache.read_text())
        text = LLM(self.run_dir).chat(
            step, [{"role": "system", "content": self.system}, {"role": "user", "content": user}],
            response_format=self.answer_fmt)
        try:
            ans = self.answer_model.model_validate_json(text)  # 형식이 틀리면 ValidationError(ValueError의 하위 클래스)
            if need and not getattr(ans, need):
                raise ValueError(f"the answer has no {need}")
            if check and (problem := check(ans)):
                raise ValueError(problem)
        except ValueError:
            (self.run_dir / f"{step}.invalid.txt").write_text(text)
            raise
        write_atomic(cache, text)
        return ans

    def status(self, **kw) -> None:
        with self._lock:
            self._status.update(kw)
            if self.run_dir:
                write_atomic(self.run_dir / "status.json", json.dumps(self._status))

    def section_done(self) -> None:
        with self._lock:
            self._status["sections_done"] += 1
            write_atomic(self.run_dir / "status.json", json.dumps(self._status))

    # ------------------------------------------------------------------ main graph nodes

    def draft(self, state: RubricState) -> dict:
        self.status(step="draft")
        for attempt in (1, 2):  # 너무 짧은 초안(prepare.draft_problem)은 한 번 더 묻는다. 두 번 다 짧으면 실패
            try:
                d = self.ask("draft", DRAFT, "sections", check=lambda a: draft_problem(a.sections, len(self.system)))
                break
            except ValueError:
                if attempt == 2:
                    raise
        secs = [rubric_node(s.name, [rubric_leaf(i, self.normed) for i in s.items if i.requirement.strip()])
                for s in d.sections]
        secs = [s for s in secs if s["sub_tasks"]]
        if not secs:
            raise ValueError("the rubric draft has no items")
        self.status(step="split", sections=len(secs), sections_done=0)
        return {"title": d.title, "drafts": secs, "out_of_scope": [x.model_dump() for x in d.out_of_scope],
                "log": {"draft_items": sum(len(s["sub_tasks"]) for s in secs), "sections": len(secs),
                        "out_of_scope": len(d.out_of_scope)}}

    def fan_out(self, state: RubricState) -> list[Send]:
        return [Send("deepen_section", {"index": i, "section": s}) for i, s in enumerate(state["drafts"], 1)]

    def deepen_section(self, state: SectionState) -> dict:
        out = self.section_graph.invoke({"index": state["index"], "section": state["section"], "round": 1,
                                         "new_ids": [], "log": {}})
        self.section_done()
        return {"sections": [(state["index"], out["section"])], "log": {f"split_s{state['index']}": out["log"]}}

    def review(self, state: RubricState) -> dict:
        self.status(step="review")
        secs = [s for _, s in sorted(state["sections"], key=lambda x: x[0])]
        before = sum(len(tree_leaves(s)) for s in secs)
        ids, lines = {}, []
        for si, s in enumerate(secs, 1):
            lines.append(f"{si}. {s['requirements']}")
            for k, x in enumerate(tree_leaves(s), 1):
                ids[f"{si}.{k}"] = x
                lines.append(f"  {si}.{k} [{x['task_category']}] {x['requirements']}")
        try:
            rv = self.ask("review", REVIEW.format(rubric="\n".join(lines),
                                                  equations=REVIEW_EQUATIONS if self.grid_on else ""))
        except ValueError:
            return {"reviewed": secs, "log": {"review": "invalid answer, skipped", "leaves_before_review": before}}
        removed, counts = set(), Counter()
        for e in rv.edits:
            t = e.target.strip().rstrip(".")
            head = t.split(".")[0]
            if e.action == "add" and e.item and head.isdigit() and 1 <= int(head) <= len(secs):
                secs[int(head) - 1]["sub_tasks"].append(rubric_leaf(e.item, self.normed))
                counts["add"] += 1
            elif e.action == "fix" and e.item and t in ids:
                new = rubric_leaf(e.item, self.normed)
                ids[t].update({k: new[k] for k in ("requirements", "task_category", "paper_evidence", "evidence_found")})
                counts["fix"] += 1
            elif e.action == "remove" and t in ids:
                removed.add(ids[t]["id"])
                counts["remove"] += 1
            else:
                counts["skipped"] += 1

        def prune(n: dict) -> None:
            kept = []
            for c in n["sub_tasks"]:
                if c["id"] in removed:
                    continue
                if c["sub_tasks"]:
                    prune(c)
                    if not c["sub_tasks"]:
                        continue
                kept.append(c)
            n["sub_tasks"] = kept

        for s in secs:
            prune(s)
        return {"reviewed": secs, "log": {"review": dict(counts), "leaves_before_review": before}}

    def grid(self, state: RubricState) -> dict:
        """실험 격자 (RUBRIC_GRID=1). review와 동시에 돌므로 영역 노드는 읽기만 한다(이름만 쓴다).
        답이 형식에 맞지 않으면 격자 없이 끝낸다(기준은 격자 없던 때와 같다)."""
        secs = [s for _, s in sorted(state["sections"], key=lambda x: x[0])]
        listing = "\n".join(f"{i}. {s['requirements']}" for i, s in enumerate(secs, 1))
        oos = "\n".join(f"- {x['part']}" for x in state.get("out_of_scope") or []) or "(none)"
        try:
            ans = self.ask("grid", GRID_PROMPT.format(sections=listing, out_of_scope=oos))
        except ValueError:
            return {"grids": [], "log": {"grid": "invalid answer, skipped"}}
        nodes, log = grid_nodes(ans.grids, len(secs), self.normed, self.layout)
        return {"grids": nodes, "log": {"grid": log}}

    def finish(self, state: RubricState) -> dict:
        reviewed = state["reviewed"]
        extra = []
        for sec, node in state.get("grids") or []:
            if sec is None:
                extra.append(node)
            else:  # review는 영역을 빼거나 순서를 바꾸지 않으므로 순번이 grid가 본 것과 같다
                reviewed[sec - 1]["sub_tasks"].append(node)
        if extra:
            reviewed.append(rubric_node(GRID_SECTION, extra))
        for s in reviewed:
            collapse_single(s)
        root = rubric_root(state["title"], reviewed)
        root["out_of_scope"] = state.get("out_of_scope") or []
        self.status(step="done")
        return {"rubric": root, "log": {"leaves": len(tree_leaves(root))}}

    # ------------------------------------------------------------------ section graph nodes

    def split(self, state: SectionState) -> dict:
        r, sec = state["round"], state["section"]
        only = set(state["new_ids"]) if r > 2 else None
        lv = [x for x in tree_leaves(sec) if only is None or x["id"] in only]
        if not lv:
            return {"round": r + 1, "new_ids": [], "log": {f"r{r}": 0}}
        listing = sec["requirements"] + "\n" + "\n".join(
            f"{k}. [{x['task_category']}] {x['requirements']}" for k, x in enumerate(lv, 1))
        try:
            ans = self.ask(f"split_r{r}_s{state['index']}", SPLIT.format(section=listing), "items")
        except ValueError:
            return {"round": MAX_ROUNDS + 1, "new_ids": [], "log": {f"r{r}": "invalid answer, stopped"}}
        by_idx = {s.index: s for s in ans.items}
        new: list[str] = []
        for k, x in enumerate(lv, 1):
            s = by_idx.get(k)
            kids = [c for c in (s.children if s else []) if c.requirement.strip()]
            if s is None or s.keep_as_is or not kids:
                continue
            if len(kids) == 1:
                if r == 1:  # 1회차는 하위 항목 하나로 다시 쓴 것도 받는다(그 자리에서 바꾼다)
                    nl = rubric_leaf(kids[0], self.normed)
                    x.update({k2: nl[k2] for k2 in ("requirements", "task_category", "paper_evidence", "evidence_found")})
                continue
            x["sub_tasks"] = [rubric_leaf(c, self.normed) for c in kids]
            x["task_category"] = None
            x.pop("paper_evidence", None)
            x.pop("evidence_found", None)
            new += [c["id"] for c in x["sub_tasks"]]
        return {"round": r + 1, "new_ids": new, "log": {f"r{r}": len(new)}}

    @staticmethod
    def more_rounds(state: SectionState) -> str:
        r = state["round"]  # 다음 회차
        if r > MAX_ROUNDS:
            return END
        if r == 2:  # 2회차는 1회차 결과와 상관없이 모든 리프를 다시 본다
            return "split"
        return "split" if state["new_ids"] else END


def collapse_single(node: dict) -> None:
    """하위 항목이 하나만 남은 항목(검토에서 형제가 빠진 경우)은 그 하위 항목으로 바꾼다. 리프는 그대로다.
    영역 노드 자체는 바꾸지 않는다."""
    for i, c in enumerate(node["sub_tasks"]):
        collapse_single(c)
        if len(c["sub_tasks"]) == 1:
            node["sub_tasks"][i] = c["sub_tasks"][0]


GRID_SECTION = "Code has been written to run the configurations reported in the paper's tables and figures."


def _uniq(names: list[str]) -> list[str]:
    """공백을 정리하고, 빈 이름과 대소문자만 다른 중복을 뺀다. 순서는 그대로."""
    out, seen = [], set()
    for n in names:
        n = " ".join(n.split())
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def _listing(names: list[str]) -> str:
    shown = ", ".join(names[:GRID_LIST_MAX])
    return shown + (f" and {len(names) - GRID_LIST_MAX} more" if len(names) > GRID_LIST_MAX else "")


def grid_nodes(grids: list[Grid], n_sections: int, normed: list[str],
               layout: PaperLayout | None = None) -> tuple[list[tuple[int | None, dict]], dict]:
    """LLM이 준 격자(표/그림마다 방법 × 설정)를 채점 기준 노드로 만든다. 칸 문장은 코드가 쓴다(LLM이 칸을 빼먹지 않게).
    같은 표/그림이 여러 덩어리로 오면(일부 방법만 일부 설정에서 돌린 경우) 노드 하나에 모은다.
    layout(논문 원문)이 있으면 근거 문장은 원문의 caption을 그대로 쓰고(못 찾으면 LLM이 적은 문장), 본문이 가리키지 않는
    부록 표는 GRID_APPENDIX=collapse일 때 칸 대신 항목 하나로 묶는다. 묶은 항목은 다른 표의 칸을 다 넣은 뒤에 넣는다.
    돌려주는 값: [(붙일 영역 순번 1.. 또는 None(영역 번호가 틀림), 노드 또는 리프)], 기록"""
    nodes: dict[tuple[str, int | None], dict] = {}
    appendix: dict[tuple[str, int | None], dict] = {}
    seen_reqs: set[str] = set()
    total, per_method, skipped, captions = 0, 0, [], 0
    for g in grids:
        name, methods, settings = " ".join(g.name.split()), _uniq(g.methods), _uniq(g.settings)
        if not name or not methods or not settings:
            skipped.append(f"{name or '?'}: empty")
            continue
        ref = layout.locate(name) if layout else None
        evidence = ref.caption if ref and ref.caption else g.evidence
        captions += bool(ref and ref.caption)
        sec = g.section if 1 <= g.section <= n_sections else None
        if ref and ref.appendix_only and GRID_APPENDIX == "collapse":
            a = appendix.setdefault((name, sec), {"methods": [], "settings": [], "evidence": evidence})
            a["methods"], a["settings"] = _uniq(a["methods"] + methods), _uniq(a["settings"] + settings)
            continue
        if len(methods) * len(settings) <= GRID_MAX_CELLS:
            reqs = [f"Code has been written to run {m} on {s}, as reported in {name}." for m in methods for s in settings]
        else:  # 칸이 너무 많은 표는 방법마다 한 항목으로 줄인다
            reqs = [f"Code has been written to run {m} on every setting reported in {name} ({', '.join(settings)})."
                    for m in methods]
            per_method += 1
        reqs = [r for r in reqs if r not in seen_reqs]
        if not reqs:
            continue
        if len(reqs) > GRID_MAX_CELLS or total + len(reqs) > GRID_MAX_TOTAL:
            skipped.append(f"{name}: {len(reqs)} items over the limit")
            continue
        seen_reqs.update(reqs)
        total += len(reqs)
        node = nodes.get((name, sec))
        if node is None:
            node = nodes[(name, sec)] = rubric_node(f"Code has been written to run every configuration reported in {name}.", [])
            node["grid"] = True  # judge가 이 노드의 칸들을 한 번에 채점한다(judge/rubric.py의 group)
        node["sub_tasks"] += [rubric_leaf(Item(requirement=r, category="Code Development", evidence=evidence), normed)
                              for r in reqs]
    out: list[tuple[int | None, dict]] = [(sec, node) for (_, sec), node in nodes.items()]
    for (name, sec), a in appendix.items():  # 부록 표: 표마다 항목 하나(격자 노드가 아니라 리프)
        req = (f"Code has been written to run every configuration reported in {name}, an appendix result: "
               f"{_listing(a['methods'])} on {_listing(a['settings'])}.")
        if req in seen_reqs:
            continue
        if total + 1 > GRID_MAX_TOTAL:
            skipped.append(f"{name}: over the limit")
            continue
        seen_reqs.add(req)
        total += 1
        out.append((sec, rubric_leaf(Item(requirement=req, category="Code Development", evidence=a["evidence"]), normed)))
    log = {"entries": len(grids), "nodes": len(nodes), "items": total, "per_method": per_method, "skipped": skipped,
           "captions_from_paper": captions, "appendix_tables": [name for name, _ in appendix]}
    return out, log


def paper_system(paper_md: str, addendum: str | None) -> str:
    text = f"{SYSTEM}\n\nThe paper is below:\n<paper>\n{paper_md}\n</paper>"
    if addendum:
        text += ("\n\nThe addendum below clarifies the paper and the scope of the reproduction:\n"
                 f"<addendum>\n{addendum}\n</addendum>")
    return text


def make_rubric_deep(paper_dir: Path, paper_md: str, addendum: str | None) -> tuple[dict, str]:
    """(PaperBench 형식 채점 기준, 논문 제목)"""
    run_dir = paper_dir / "prepare"
    run_dir.mkdir(exist_ok=True)
    rg = RubricGraph(run_dir, paper_system(paper_md, addendum), [_norm(s) for s in (paper_md, addendum) if s], paper_md)
    t = time.time()
    out = rg.graph.invoke({"log": {}}, config={"max_concurrency": PARALLEL, "recursion_limit": 50})
    log = {**out["log"], "parallel": PARALLEL, "grid_enabled": rg.grid_on, "sec": round(time.time() - t, 1)}
    (run_dir / "rubric_log.json").write_text(json.dumps(log, ensure_ascii=False, indent=1))
    return out["rubric"], out["title"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mermaid", action="store_true", help="그래프 두 개를 mermaid로 출력한다")
    args = ap.parse_args()
    if args.mermaid:
        rg = RubricGraph(None, "", [])
        print("%% main graph\n" + rg.graph.get_graph().draw_mermaid())
        print("%% section graph (deepen_section 안에서 영역마다 돈다)\n" + rg.section_graph.get_graph().draw_mermaid())


if __name__ == "__main__":
    main()
