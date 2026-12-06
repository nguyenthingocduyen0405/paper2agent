"""논문 준비: PDF를 markdown으로 바꾸고, 채점 기준이 없으면 논문을 읽고 만든다.

웹에서 PDF를 올렸거나 rubric.json 없이 올렸을 때 에이전트(P1~P5)보다 먼저 돈다.
결과는 paper-dir 안에 생긴다. 이미 있으면 건너뛴다(다시 실행해도 안전하다).
  paper.md     PDF에서 뽑은 본문 (pymupdf4llm)
  rubric.json  PaperBench 형식 채점 기준. 만드는 방법은 환경 변수 RUBRIC_MODE가 정한다
               basic(기본): LLM 1회 호출로 영역 > 항목 2단계, 20~40개 (JSON 스키마 출력)
               deep: agent/rubric_graph.py (LangGraph). 초안 → 영역별 세분화 최대 3번 → 전체 검토, 4~5단계 트리
  meta.json    {"title": ..., "rubric_generated": true/false}
  prepare/calls.jsonl  LLM 호출 기록

사용: python -m agent.prepare --paper-dir data/web/jobs/<id>/paper [--make-rubric | --markdown-only]
  --markdown-only  PDF를 글로 바꾸기만 한다. 웹이 그 글로 내용이 같은 논문을 찾아보고(web/paper_match.py),
                   없을 때만 --make-rubric으로 다시 부른다.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import unicodedata
import uuid
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from agent.llm import LLM
from safety.untrusted import PAPER_NOTE, clean_text, find_injection, hidden_pdf_text, strip_hidden_instructions

RUBRIC_MODE = os.environ.get("RUBRIC_MODE", "basic")
MIN_ITEMS, MAX_ITEMS = 20, 40
# 논문 본문 상한(글자 수). 에이전트는 매 호출에 논문 전체와 지금까지 쓴 코드를 함께 보내므로 넉넉히 남겨 둔다.
# PaperBench 논문 가운데 가장 긴 것이 약 19만 자다.
MAX_PAPER_CHARS = 250_000
MIN_PAPER_CHARS = 2_000
# pymupdf4llm은 "## **References**"처럼 굵게 표시를 붙인다(2026-12-06: PDF 23편 중 22편). 예전 규칙은 1편만 잡아
# 250k자가 넘는 PDF가 참고문헌을 잘라 보지도 못하고 실패했다
REFERENCES_RE = re.compile(r"^#{1,6}\s*(?:\*\*|__)?\s*(\d+\.?\s*)?(references|bibliography|참고\s*문헌)\b.*$", re.I | re.M)

SYSTEM = """You are an expert ML researcher who writes grading rubrics for paper reproductions, in the style of the PaperBench benchmark.
A reproduction is a codebase written from scratch that implements the paper's methods and experiments.
An automated judge reads the submitted code and decides pass or fail for each rubric item, so every item must be specific and checkable.

""" + PAPER_NOTE

# 항목 수 규칙. deep 모드(agent/rubric_graph.py)는 상한 없는 규칙을 쓴다: 상한을 없애도 항목은 늘지 않았고(2026-11-27 실험)
# 항목을 늘리는 것은 뒤의 세분화 단계다
COUNT_RULE = f'Write {MIN_ITEMS} to {MAX_ITEMS} items in total, at least two thirds of them "Code Development".'
COUNT_RULE_FREE = ("There is no fixed number of items: write as many as the paper needs so that a careful expert grader "
                   'could check every requirement of the reproduction. At least two thirds of them must be "Code Development".')

INSTRUCTION_TEMPLATE = """Write the grading rubric for reproducing this paper.

Group the items into sections, one per core contribution or experiment of the paper (usually 3 to 8 sections).
Each item must:
- state one requirement that can be judged pass or fail by reading one place in the code. The settings of one component
  belong together in one item (write "Training uses Adam with learning rate 1e-3 and no weight decay", not three items);
- be specific to this paper: name the concrete method step, formula, architecture, dataset, split, hyperparameter value or metric
  (write "The learning rate is set to 1e-3 for all runs", not "Hyperparameters follow the paper");
- be understandable on its own, without reading the other items.

Item categories:
- "Code Development": the code implements something (a method or one of its steps, a model, a data pipeline, a hyperparameter setting, an evaluation metric). Most items must be this category.
- "Code Execution": running the code produces something (a training run completes, a results file is written).
- "Result Analysis": the produced results match or support a specific claim of the paper (a number in a table, a trend in a figure).

{count_rule}
Cover every core contribution, and also what the experiments need in order to run as the paper describes them, even though it is
not the paper's own contribution. Consider what a reproduction in the paper's field must build or set up (for example
environments with their observation and action spaces in reinforcement learning, evaluation metrics such as FID in image
generation, pretrained encoders or language models in NLP, pretrained backbones and the compared methods in vision), and
give each of these its own "Code Development" item about implementing or loading it, separate from the items about running
the experiments: loading each dataset and its splits, setting up each environment, loading each pretrained model or encoder,
implementing each evaluation metric (for example "The FID metric is implemented"), and implementing every baseline the paper
compares against (say where its code comes from if the paper gives it).
Do not write items about the writing, related work, or anything the paper (or the addendum, if given) puts out of scope.
Also leave out what a reproduction cannot do with public resources, and list each such part in "out_of_scope" with a short
reason: experiments that need model weights or data whose access requires permission (for example the original LLaMA weights),
human studies or human preference evaluations, and runs whose compute is far beyond a single GPU (for example pretraining a
large model from scratch). Open models and models reachable through a public paid API are in scope. If an addendum is given,
follow its scope instead. When unsure, keep the part in the rubric.

For every item also give "evidence": the passage of the paper (or the addendum) that the requirement comes from,
copied word for word, about 5 to 40 words, so that a reader can find it in the paper. Do not paraphrase, translate, or join passages
from different places. If the requirement rests on a formula or a table, copy a sentence that introduces it or the table caption.
Also return the paper's title exactly as written in the paper, in normal capitalization.
Put the complete rubric in the answer itself; do not write it out as text first."""
INSTRUCTION = INSTRUCTION_TEMPLATE.format(count_rule=COUNT_RULE)


def draft_problem(sections: list, text_len: int) -> str | None:
    """초안이 너무 짧으면 그 이유. 모델이 기준을 글로 먼저 쓰고 답(JSON)에는 한두 항목만 넣은 일이 있었다
    (115k자 논문에 1개). 이런 답은 형식은 맞아도 쓸 수 없으므로 다시 묻는다."""
    n = sum(1 for s in sections for i in s.items if i.requirement.strip())
    need = 8 if text_len >= 20_000 else 3
    return f"the rubric draft has only {n} items (expected at least {need})" if n < need else None


class Item(BaseModel):
    requirement: str = Field(description="One specific, checkable requirement")
    category: Literal["Code Development", "Code Execution", "Result Analysis"]
    evidence: str = Field(description="The passage of the paper this requirement comes from, copied word for word")


class Section(BaseModel):
    name: str = Field(description="The contribution or experiment this group covers, as one sentence")
    items: list[Item]


class OutOfScope(BaseModel):
    part: str = Field(description="The experiment or result of the paper that is left out of the rubric")
    reason: str = Field(description="Why a reproduction cannot do it with public resources")


class RubricDraft(BaseModel):
    title: str
    sections: list[Section]
    out_of_scope: list[OutOfScope] = Field([], description="Parts of the paper left out of the rubric, with the reason")


def scope_sha(addendum: str | None) -> str | None:
    """재현 범위(addendum) 글의 해시. 같은 논문이라도 범위가 다르면 채점 기준을 다시 쓰지 않으려고 기준에 남긴다."""
    return hashlib.sha256(addendum.strip().encode()).hexdigest() if addendum and addendum.strip() else None


def pdf_to_markdown(pdf: Path) -> str:
    import pymupdf4llm  # 에이전트 이미지에만 있다

    return pymupdf4llm.to_markdown(str(pdf))


def write_atomic(path: Path, text: str) -> None:
    """반쯤 쓴 파일이 남지 않게 임시 파일에 쓰고 바꿔 넣는다(Pod가 중간에 죽어도 다음 실행이 깨진 파일을 보지 않는다)."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def fit_paper(md: str) -> str:
    """너무 길면 참고문헌부터 뒤를 잘라 본다. 그래도 길면 실패로 끝낸다."""
    if len(md) <= MAX_PAPER_CHARS:
        return md
    refs = [m.start() for m in REFERENCES_RE.finditer(md)]
    if refs and refs[-1] > len(md) // 3:
        md = md[:refs[-1]].rstrip() + "\n"
        print(f"paper trimmed at the references section → {len(md)} chars", flush=True)
    if len(md) > MAX_PAPER_CHARS:
        raise SystemExit(f"논문이 너무 깁니다(본문 {len(md):,}자, 최대 {MAX_PAPER_CHARS:,}자). "
                         "부록을 뺀 본문만 PDF로 올려 주세요.")
    return md


def first_heading(md: str) -> str | None:
    m = re.search(r"^#{1,2}\s+(.+?)\s*$", md[:5000], re.M)
    return " ".join(m.group(1).replace("*", "").split()) if m else None


# 원문 대조에서 LaTeX와 유니코드를 같게 본다. 논문 markdown은 기호를 LaTeX로($(\uparrow)$, $\lambda$), LLM은 유니코드로(↑, λ)
# 적곤 해서, 원문에 있는 문장도 못 찾았다고 나왔다(2026-12-05: 격자 칸 근거의 caption 대부분). 양쪽 모두 기호는 LaTeX 이름으로
# 바꾸고, 글자 모양만 바꾸는 명령(\mathrm, \text ...)은 지운다. web/paper_match.py의 norm과 같아야 한다(테스트가 확인한다).
NORM_SYMBOLS = {
    "↑": " uparrow ", "↓": " downarrow ", "→": " rightarrow ", "←": " leftarrow ", "⇒": " Rightarrow ", "↔": " leftrightarrow ",
    "∞": " infty ", "ℓ": " ell ", "±": " pm ", "×": " times ", "≤": " leq ", "≥": " geq ", "≈": " approx ", "∈": " in ",
    "∇": " nabla ", "∑": " sum ", "∏": " prod ", "√": " sqrt ", "∼": " sim ", "∂": " partial ",
    "α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta", "ε": "epsilon", "ϵ": "epsilon", "ζ": "zeta", "η": "eta",
    "θ": "theta", "ϑ": "theta", "κ": "kappa", "λ": "lambda", "μ": "mu", "ν": "nu", "ξ": "xi", "π": "pi", "ρ": "rho",
    "σ": "sigma", "τ": "tau", "φ": "phi", "ϕ": "phi", "χ": "chi", "ψ": "psi", "ω": "omega", "Γ": "Gamma", "Δ": "Delta",
    "Θ": "Theta", "Λ": "Lambda", "Σ": "Sigma", "Φ": "Phi", "Ψ": "Psi", "Ω": "Omega"}
NORM_VARIANTS = {r"\varepsilon": r"\epsilon", r"\varphi": r"\phi", r"\vartheta": r"\theta", r"\varrho": r"\rho"}
NORM_FORMAT = re.compile(
    r"\\(text|textrm|textbf|textit|texttt|mathrm|mathbf|mathit|mathcal|mathbb|mathsf|mathtt|boldsymbol|bm|operatorname|"
    r"emph|left|right|big|Big|bigg|Bigg|displaystyle|scriptstyle|hat|tilde|bar|overline|widehat|widetilde)(?![a-zA-Z])")
# PDF 변환(pymupdf4llm)이 넣는 HTML 태그와 주석(<sup>4</sup>, <u>, <!-- Start of picture text -->): 글자로 남기면 "sup", "br"이
# 원문에 끼어 태그 없이 옮긴 문장을 못 찾는다. agent/paper_layout.py의 TAG와 같다(caption은 태그를 떼고 옮긴다)
NORM_TAG = re.compile(r"<!--.*?-->|</?(?:sup|sub|u|b|i|em|strong|mark|s|del|code|span|br)\s*/?>", re.I | re.S)


def _symbols(text: str) -> str:
    return "".join(NORM_SYMBOLS.get(ch, ch) for ch in text)


def _norm(text: str) -> str:
    """원문 대조용: 글자와 숫자만 남긴다. PDF 변환이 남긴 줄바꿈, 하이픈, 굵게(**), 표 구분선(|), HTML 태그 차이를 없애고,
    LaTeX와 유니코드 기호를 같게 본다(위 NORM_SYMBOLS). NFKC는 ℓ을 l로 바꾸므로 기호는 NFKC 앞뒤로 바꾼다."""
    text = unicodedata.normalize("NFKC", _symbols(NORM_TAG.sub(" ", text)))
    for a, b in NORM_VARIANTS.items():
        text = text.replace(a, b)
    text = _symbols(NORM_FORMAT.sub(" ", text))
    return re.sub(r"[\W_]+", "", text.lower())


def evidence_found(quote: str, sources: list[str]) -> bool:
    """LLM이 옮겨 적은 근거 문장이 논문(또는 addendum)에 그대로 있는가. sources는 _norm을 거친 글이다.
    중간을 줄임표로 생략했으면 조각마다 찾는다. 너무 짧은 조각(12자 미만)은 어디에나 있을 수 있어 근거로 치지 않는다."""
    parts = [_norm(p) for p in re.split(r"\.\.\.|…|\[\.\.\.\]", quote)]
    parts = [p for p in parts if p]
    if not parts or sum(len(p) for p in parts) < 12:
        return False
    return any(all(p in src for p in parts) for src in sources)


def rubric_node(requirements: str, sub_tasks: list, category: str | None = None) -> dict:
    return {"id": str(uuid.uuid4()), "requirements": requirements.strip(), "weight": 1,
            "sub_tasks": sub_tasks, "task_category": category, "finegrained_task_category": None}


def rubric_leaf(item: Item, normed: list[str]) -> dict:
    """리프에는 PaperBench 형식에 없는 paper_evidence(논문 근거 문장)와 evidence_found(원문에서 찾았는가)를 덧붙인다.
    judge는 requirements만 읽으므로 채점에는 영향이 없다. normed는 _norm을 거친 논문(과 addendum)."""
    n = rubric_node(item.requirement, [], item.category)
    n["paper_evidence"] = " ".join(item.evidence.split())
    n["evidence_found"] = evidence_found(item.evidence, normed)
    return n


def evidence_counts(leaves: list[dict]) -> tuple[int, int]:
    """(원문에서 찾은 근거 문장 수, 근거 문장 수). 같은 문장은 한 번만 센다: 격자의 칸들은 표 caption 하나를 같이 단다.
    web/views.py의 rubric_summary도 같은 방법으로 센다."""
    seen: dict[str, bool] = {}
    for leaf in leaves:
        text = " ".join((leaf.get("paper_evidence") or "").split())
        if text:
            seen[text] = seen.get(text, False) or bool(leaf.get("evidence_found"))
    return sum(seen.values()), len(seen)


def tree_leaves(node: dict) -> list[dict]:
    """깊이와 상관없이 리프(sub_tasks가 빈 노드)를 순서대로."""
    if not node["sub_tasks"]:
        return [node]
    return [x for c in node["sub_tasks"] for x in tree_leaves(c)]


def rubric_root(title: str, sections: list[dict]) -> dict:
    """영역 노드들을 루트 아래에 둔다. 빈 영역은 빼고, 코드 구현 항목이 하나도 없으면 실패로 본다."""
    sections = [s for s in sections if s["sub_tasks"]]
    if not any(leaf["task_category"] == "Code Development" for s in sections for leaf in tree_leaves(s)):
        raise ValueError("the generated rubric has no Code Development items")
    return rubric_node(f'The core contributions of the paper "{title.strip()}" have been reproduced.', sections)


def build_rubric(draft: RubricDraft, sources: list[str] | None = None) -> dict:
    """LLM 초안(섹션 > 항목)을 PaperBench 루브릭 트리로 바꾼다. 리프는 sub_tasks가 빈 노드."""
    normed = [_norm(s) for s in sources or [] if s]
    sections = [rubric_node(s.name, [rubric_leaf(i, normed) for i in s.items if i.requirement.strip()])
                for s in draft.sections]
    return rubric_root(draft.title, sections)


def make_rubric(paper_dir: Path, paper_md: str, addendum: str | None) -> RubricDraft:
    run_dir = paper_dir / "prepare"
    run_dir.mkdir(exist_ok=True)
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"The paper is below:\n<paper>\n{paper_md}\n</paper>"},
    ]
    if addendum:
        messages.append({"role": "user", "content": f"The addendum below clarifies the paper and the scope of the reproduction:\n<addendum>\n{addendum}\n</addendum>"})
    messages.append({"role": "user", "content": INSTRUCTION})
    for attempt in (1, 2):  # 너무 짧은 초안(draft_problem)은 한 번 더 묻는다
        text = LLM(run_dir).chat("rubric", messages, response_format={
            "type": "json_schema", "json_schema": {"name": "rubric", "schema": RubricDraft.model_json_schema()}})
        (run_dir / "rubric_raw.json").write_text(text)
        draft = RubricDraft.model_validate_json(text)
        problem = draft_problem(draft.sections, len(paper_md))
        if problem is None:
            return draft
        print(f"attempt {attempt}: {problem}", flush=True)
    raise ValueError(problem)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paper-dir", required=True)
    ap.add_argument("--make-rubric", action="store_true", help="rubric.json이 없으면 논문을 읽고 만든다")
    ap.add_argument("--markdown-only", action="store_true",
                    help="PDF를 markdown으로 바꾸기만 한다. 채점 기준은 웹이 내용이 같은 논문을 찾아본 뒤 정한다")
    args = ap.parse_args()
    if RUBRIC_MODE not in ("basic", "deep"):
        raise RuntimeError(f"RUBRIC_MODE must be basic or deep, not {RUBRIC_MODE!r}")
    paper_dir = Path(args.paper_dir)
    meta_path = paper_dir / "meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}

    md_path, pdf_path = paper_dir / "paper.md", paper_dir / "paper.pdf"
    if not md_path.exists():
        if not pdf_path.exists():
            raise SystemExit("paper.md and paper.pdf are both missing")
        print("PDF → markdown ...", flush=True)
        md = pdf_to_markdown(pdf_path)
        if len(md.strip()) < MIN_PAPER_CHARS:
            raise SystemExit("PDF에서 글자를 거의 뽑지 못했습니다. 스캔본(이미지)일 수 있습니다.")
        write_atomic(md_path, fit_paper(md))
        print(f"paper.md: {len(md)} chars", flush=True)
    paper_md = md_path.read_text()
    # 믿을 수 없는 입력: 안 보이는 문자를 지우고, PDF의 숨은 글 가운데 AI에게 하는 지시는 빼고, 지시처럼 보이는 곳을 적어 둔다
    cleaned, n_invisible = clean_text(paper_md)
    hidden_removed: list[str] = []
    if pdf_path.exists():
        try:
            cleaned, hidden_removed = strip_hidden_instructions(cleaned, hidden_pdf_text(pdf_path))
        except Exception as e:  # PDF를 다시 못 읽어도 준비는 계속한다
            print(f"hidden text check skipped: {type(e).__name__}: {e}", flush=True)
    if cleaned != paper_md:
        paper_md = cleaned
        write_atomic(md_path, paper_md)
    meta["untrusted"] = {"invisible_chars": n_invisible, "hidden_removed": [x[:240] for x in hidden_removed],
                         "suspicious": find_injection(paper_md)}
    if n_invisible or hidden_removed or meta["untrusted"]["suspicious"]:
        print(f"untrusted input: {n_invisible} invisible chars removed, {len(hidden_removed)} hidden instructions removed, "
              f"{len(meta['untrusted']['suspicious'])} suspicious passages", flush=True)
    if len(paper_md.strip()) < MIN_PAPER_CHARS:
        raise SystemExit("논문 내용이 너무 짧습니다. 논문 본문 전체를 올려 주세요.")
    if len(paper_md) > MAX_PAPER_CHARS:  # 직접 올린 markdown
        paper_md = fit_paper(paper_md)
        write_atomic(md_path, paper_md)
    if not meta.get("title"):
        meta["title"] = first_heading(paper_md)

    rubric_path = paper_dir / "rubric.json"
    if args.markdown_only:
        write_atomic(meta_path, json.dumps(meta, ensure_ascii=False))
        print(f"title: {meta.get('title')} (markdown only)", flush=True)
        return
    if args.make_rubric and not rubric_path.exists():
        print(f"rubric: asking the LLM (mode {RUBRIC_MODE}) ...", flush=True)
        addendum_path = paper_dir / "addendum.md"
        addendum = addendum_path.read_text() if addendum_path.exists() else None
        if RUBRIC_MODE == "deep":
            from agent.rubric_graph import make_rubric_deep  # langgraph는 deep 모드에서만 불러온다

            rubric, title = make_rubric_deep(paper_dir, paper_md, addendum)
        else:
            draft = make_rubric(paper_dir, paper_md, addendum)
            rubric, title = build_rubric(draft, [paper_md, addendum]), draft.title
            rubric["out_of_scope"] = [x.model_dump() for x in draft.out_of_scope]
        # PaperBench 형식에 없는 키: 평가에서 뺀 부분과 이 기준을 만들 때 쓴 재현 범위(웹이 보여 주고, 다시 쓸지 정한다)
        rubric.setdefault("out_of_scope", [])
        rubric["addendum_sha"] = scope_sha(addendum)
        write_atomic(rubric_path, json.dumps(rubric, ensure_ascii=False, indent=2))
        leaves = tree_leaves(rubric)
        found, total = evidence_counts(leaves)
        meta.update(title=title.strip() or meta.get("title"), rubric_generated=True, rubric_mode=RUBRIC_MODE,
                    evidence_found=found, evidence_total=total, out_of_scope=len(rubric["out_of_scope"]))
        code_dev = sum(1 for leaf in leaves if leaf["task_category"] == "Code Development")
        print(f"rubric.json: {len(rubric['sub_tasks'])} sections, {len(leaves)} items ({code_dev} Code Development), "
              f"evidence found in the paper for {found}/{total} distinct sentences", flush=True)
    if not rubric_path.exists():
        raise SystemExit("rubric.json is missing (run with --make-rubric to generate it)")

    write_atomic(meta_path, json.dumps(meta, ensure_ascii=False))
    print(f"title: {meta.get('title')}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if isinstance(e.code, str):  # 사용자에게 보여 줄 실패 이유: 웹이 이 파일을 읽어 작업 화면에 띄운다
            args = argparse.ArgumentParser()
            args.add_argument("--paper-dir")
            known, _ = args.parse_known_args()
            if known.paper_dir:
                write_atomic(Path(known.paper_dir) / "prepare_error.txt", e.code)
        raise
