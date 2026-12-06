"""논문 markdown에서 표와 그림의 caption, References 줄을 찾는다(LLM을 부르지 않는다). rubric_graph의 실험 격자가 쓴다.

1. 근거 문장: 격자의 칸들은 그 표의 caption을 근거로 단다. 예전에는 LLM이 caption을 옮겨 적었는데, caption에는 LaTeX
   ($(\\uparrow)$, $\\rightarrow$, $\\lambda$)가 많아 LLM이 ↑ → λ로 바꿔 적으면 원문 대조에서 못 찾았고, caption 하나가
   칸 수만큼(많게는 40개) 붙어 근거를 찾은 비율이 크게 떨어졌다(2026-12-05 8편: 96.4% → 89.0%, bridging 57%).
   이제 표 번호로 원문에서 caption 줄을 찾아 그대로 옮긴다. 못 찾으면 LLM이 적은 문장을 그대로 쓴다.
2. 부록 표: References 뒤에 caption이 있고 본문(References 앞)이 한 번도 가리키지 않는 표는 부록 결과로 본다.
   사람 기준(PaperBench)은 이런 표의 칸을 거의 적지 않는다(8편에서 사람 기준과 맞지 않은 칸 112개 중 98개가 부록 표).
   그런 표는 칸마다 항목을 만들지 않고 항목 하나로 묶는다(rubric_graph.GRID_APPENDIX).
   본문이 가리키는 부록 표(fre의 Table 4)는 사람 기준에 있어서 그대로 칸을 만든다.

판단이 서지 않으면 부록이 아닌 것으로 본다(예전처럼 칸을 만든다): References 줄이 없거나 둘 이상이면,
caption 줄이 없거나 둘 이상이면, 표 이름을 읽을 수 없으면("Table I", "Figure 2-4").

규칙은 서비스가 쓰는 PDF 변환(pymupdf4llm 2.1)과 PaperBench markdown(Mathpix) 둘 다로 쟀다 (2026-12-06, PaperBench 23편,
PaperBench caption 452개가 정답): References 23/23 둘 다, caption PaperBench 452/452 · PDF 449/452, 잘못 잡은 줄 0.
PDF 변환은 ICML 형식 caption을 "_Table 1._"로, 그림 안 글자를 "<!-- Start of picture text -->" 블록으로 낸다.
다른 출판 형식 PDF 12편(ICLR, ACL, ACM, IEEE, Elsevier, MDPI, arXiv)에서는 본문이 가리킨 표/그림 322개 중 307개.
스크립트와 결과: 세션 scratchpad pdfcheck/ (analyze.py, results_per_paper.tsv, failures.txt).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

CAPTION_MAX_WORDS = 40

# pymupdf4llm은 그림 안의 글자를 이 블록에 옮기고 caption을 한 번 더 적기도 한다: 줄로 나누기 전에 뺀다
_PICTURE = re.compile(r"<!-- Start of picture text -->.*?<!-- End of picture text -->", re.S)
# 줄 앞의 서식: \section*{  \multicolumn{4}{c}{  #  >  **  _  공백
_LEAD = re.compile(r"^(?:\\(?:sub)*section\*?\{|\\multicolumn\{\d+\}\{\w*\}\{|#+|>|[*_\s])*")
_MARK = re.compile(r"[*_]+")
# pymupdf4llm이 내는 태그만("_<u>Table 4.</u>_"). <[^>]+>는 "<dalmatian>"이나 "$a<b$ ... c>d"까지 지워서 쓰지 않는다.
# agent/prepare.py의 원문 대조(_norm)도 같은 태그를 지운다(caption에서 태그를 뗀 뒤에도 원문에서 찾도록)
TAG = re.compile(r"</?(?:sup|sub|u|b|i|em|strong|mark|s|del|code|span|br)\s*/?>", re.I)
_KIND = {"Table": r"(?:Table|Tab\.)", "Figure": r"(?:Figure|Fig\.)"}
_KIND_PLURAL = {"Table": r"(?:Tables?|Tabs?\.)", "Figure": r"(?:Figures?|Figs?\.)"}
_REF_LINE = re.compile(r"(?:\d+\.?\s*)?(?:References?|Bibliography)\s*[}:.]?", re.I)


def split_lines(md: str) -> list[str]:
    return [line.strip() for line in _PICTURE.sub("\n", md).splitlines()]


def _head(line: str) -> str:
    """맞춰 보기용(보여 주지 않는다): 태그와 줄 앞 서식, 굵게/기울임 표시를 뗀다."""
    return _MARK.sub("", _LEAD.sub("", TAG.sub("", line)))


def is_references_heading(line: str) -> bool:
    h = _head(line).strip()
    if len(h) > 40:
        return False
    squeezed = re.sub(r"(?<=[A-Za-z]) (?=[A-Za-z])", "", h)  # 작은 대문자 "R EFERENCES"
    return bool(_REF_LINE.fullmatch(h) or _REF_LINE.fullmatch(squeezed))


def _caption_pattern(kind: str, num: str) -> re.Pattern:
    # 번호 뒤: . : | (전각 포함), 그 뒤에 숫자가 오면 안 된다("Figure 5.1:"은 Figure 5가 아니다)
    return re.compile(rf"{_KIND[kind]}\s*{re.escape(num)}\s*[.:|．：](?!\d)", re.I)


def parse_refs(name: str) -> list[tuple[str, str]]:
    """격자 이름의 표/그림 번호: "Table 4 / Figure 5" -> [("Table", "4"), ("Figure", "5")], "Table 7/8" -> 표 7, 표 8,
    "Table 1 (non-goal-reaching block)" -> [("Table", "1")]. 읽을 수 없으면("Table I", "Figure 2-4", "Main results") []."""
    out: list[tuple[str, str]] = []
    kind = None
    for tok in re.split(r"\s*(?:/|,|&|\band\b)\s*", re.sub(r"\([^)]*\)", " ", name).strip()):
        m = re.fullmatch(r"(?:(Tables?|Tab\.|Figures?|Figs?\.)\s*)?([A-Z]?\d+(?:\.\d+)?)", tok.strip(), re.I)
        if not m:
            return []
        if m.group(1):
            kind = "Table" if m.group(1).lower().startswith("tab") else "Figure"
        if kind is None:
            return []
        if (kind, m.group(2)) not in out:
            out.append((kind, m.group(2)))
    return out


def clean_caption(text: str, max_words: int = CAPTION_MAX_WORDS) -> str:
    """보여 줄 caption: 태그, 줄 앞 서식, 굵게/기울임 표시, 깨진 글자(U+FFFD)를 떼고 앞 max_words 단어.
    떼는 것은 모두 원문 대조(prepare._norm)가 어차피 지우는 것이라 뗀 뒤에도 원문에서 찾는다. "|"는 두다(P(y|x))."""
    t = re.sub(r"<!--.*?-->|<br\s*/?>", " ", text)
    t = _MARK.sub("", _LEAD.sub("", TAG.sub("", t)))
    t = t.replace(chr(0xFFFD), "")
    t = re.sub(r"(\d)\s+\.\s*(\d)", r"\1.\2", t)  # PDF의 "0 _._ 1" -> "0.1"
    t = re.sub(r"\s+([.,;:)])", r"\1", t)
    t = re.sub(r"\(\s+", "(", t)
    words = t.split()
    return " ".join(words[:max_words]) + (" ..." if len(words) > max_words else "")


@dataclass
class GridRef:
    caption: str | None   # 원문의 caption(clean_caption), 못 찾으면 None
    appendix_only: bool   # 이름이 가리키는 표/그림이 모두 References 뒤에 있고 본문이 하나도 가리키지 않는다


class PaperLayout:
    def __init__(self, paper_md: str):
        self.lines = split_lines(paper_md)
        hits = [i for i, line in enumerate(self.lines) if is_references_heading(line)]
        self.references = hits[0] if len(hits) == 1 else None  # 없거나 둘 이상이면 모른다
        main = "\n".join(self.lines[:self.references]) if self.references is not None else ""
        main = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", main)  # "Ta-\nble"
        self.main = _MARK.sub("", TAG.sub("", main)).replace("~", " ")

    def caption_line(self, kind: str, num: str) -> int | None:
        pat = _caption_pattern(kind, str(num))
        hits = [i for i, line in enumerate(self.lines) if pat.match(_head(line))]
        return hits[0] if len(hits) == 1 else None  # 없거나 둘 이상이면 모른다

    def mentioned_in_main(self, kind: str, num: str) -> bool:
        """본문이 가리키는가: "Table 7", "Tables 7, 8, and 9", "Figure 18a", "Figs. 2 and 3", "Table 7-9"."""
        sep = r"\s*(?:,\s*and|,|and|&|[-–—]|to)\s*"
        num = re.escape(str(num))
        return bool(re.search(rf"\b{_KIND_PLURAL[kind]}\s*(?:[A-Z]?\d+[a-z]?{sep})*{num}(?!\.?\d)(?:[a-z](?![a-z]))?(?![A-Za-z0-9])",
                              self.main))

    def locate(self, name: str) -> GridRef:
        refs = parse_refs(name)
        lines = {r: self.caption_line(*r) for r in refs}
        caption = next((clean_caption(self.lines[i]) for i in lines.values() if i is not None), None)
        appendix = (self.references is not None and bool(refs)
                    and all(i is not None and i > self.references and not self.mentioned_in_main(*r) for r, i in lines.items()))
        return GridRef(caption=caption or None, appendix_only=appendix)
