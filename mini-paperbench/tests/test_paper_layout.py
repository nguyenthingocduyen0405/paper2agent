"""agent/paper_layout.py: 표/그림 caption과 References 줄 찾기, 부록 표 가리기(LLM 없이).
예시 줄은 대부분 2026-12-06 PaperBench 23편의 PDF 변환(pymupdf4llm 2.1)과 PaperBench markdown에서 실제로 나온 모양이다."""
from __future__ import annotations

import pytest

from agent.paper_layout import CAPTION_MAX_WORDS, PaperLayout, clean_caption, is_references_heading, parse_refs

# PaperBench(Mathpix) 형식: \section*{...}, caption은 줄 맨 앞의 "Table N."
MATHPIX = "\n".join([
    "\\section*{4. Experiments}",
    "Table 1 compares our method with the baselines, and Tables 2 and 3 show the ablations.",
    "Table 1. Intra-LPIPS $(\\uparrow)$ results for both DDPM and GAN-based baselines on 10 -shot tasks.",
    "| Method | A | B |",
    "Table 2: Ablation of the loss.",
    "Table 3 | Effect of the step size.",
    "Full results on AntMaze are in Table 7 in the appendix.",
    "\\section*{References}",
    "Ho, J. et al. Denoising diffusion probabilistic models. 2020.",
    "\\section*{A. Additional results}",
    "Table 6. Effects of $\\gamma$ in FFHQ $\\rightarrow$ Sunglasses case in terms of FID and Intra-LPIPS.",
    "Table 7. Full results comparing FRE agents trained on different subsets of random reward functions in AntMaze.",
    "Figure 6. Samples on more target domains.",
])

# PDF 변환 형식(ICML): "_Table 1._", 밑줄 태그, 그림 글자 블록에 caption이 한 번 더 나온다
PDF = "\n".join([
    "## **4 Experiments**",
    "As shown in Tab. 1, our method is faster. Figures 6, 7, and 8 are in the appendix.",
    "_Table 1._ Efficiency comparison of FARE<sup>4</sup> and TeCoA on ImageNet.",
    "<!-- Start of picture text -->",
    "_Table 1._ Efficiency comparison of FARE<sup>4</sup> and TeCoA on ImageNet.",
    "<!-- End of picture text -->",
    "Figure 5.1: Gaussian targets.",
    "## **References**",
    "[1] A paper.",
    "_<u>Table 4.</u>_ <u>Statistics of the datasets.</u>",
    "**Figure 8:** More samples.",
    "Figure 5. Learning curves on all tasks.",
])


def test_parse_refs():
    assert parse_refs("Table 1") == [("Table", "1")]
    assert parse_refs("Table 4 / Figure 5") == [("Table", "4"), ("Figure", "5")]
    assert parse_refs("Table 7/8") == [("Table", "7"), ("Table", "8")]
    assert parse_refs("Tables 2 and 3") == [("Table", "2"), ("Table", "3")]
    assert parse_refs("Fig. 3") == [("Figure", "3")]
    assert parse_refs("Figure A1") == [("Figure", "A1")]
    assert parse_refs("Table 1 (non-goal-reaching block)") == [("Table", "1")]
    for unclear in ("Table I", "Figure 2-4", "Section 3", "Main results", "Table 2, top block"):
        assert parse_refs(unclear) == [], unclear


def test_mathpix_layout():
    lay = PaperLayout(MATHPIX)
    assert lay.references == 7
    one = lay.locate("Table 1")
    assert one.caption.startswith("Table 1. Intra-LPIPS $(\\uparrow)$") and one.appendix_only is False
    assert lay.locate("Table 2").caption == "Table 2: Ablation of the loss."
    assert lay.locate("Table 3").caption == "Table 3 | Effect of the step size."
    # 부록에 있고 본문이 가리키지 않는다 → 부록 결과
    six = lay.locate("Table 6")
    assert six.appendix_only is True and six.caption.startswith("Table 6. Effects of $\\gamma$")
    assert lay.locate("Figure 6").appendix_only is True
    # 부록에 있지만 본문이 가리킨다(fre의 Table 4처럼) → 칸을 만든다
    assert lay.locate("Table 7").appendix_only is False
    # 이름이 둘이면 하나라도 본문 쪽이면 부록으로 보지 않는다
    assert lay.locate("Table 1 / Table 6").appendix_only is False
    assert lay.locate("Table 6 / Figure 6").appendix_only is True


def test_pdf_layout():
    lay = PaperLayout(PDF)
    assert lay.references is not None
    one = lay.locate("Table 1")  # 그림 글자 블록의 같은 caption은 빼고 센다(아니면 두 줄이라 모른다가 된다)
    assert one.caption == "Table 1. Efficiency comparison of FARE4 and TeCoA on ImageNet." and one.appendix_only is False
    four = lay.locate("Table 4")
    assert four.caption == "Table 4. Statistics of the datasets." and four.appendix_only is True
    assert lay.locate("Figure 8").appendix_only is False  # "Figures 6, 7, and 8"
    # "Figure 5.1:"은 Figure 5의 caption이 아니다 → 부록의 진짜 Figure 5만 하나 남는다
    five = lay.locate("Figure 5")
    assert five.caption == "Figure 5. Learning curves on all tasks." and five.appendix_only is True


def test_caption_from_pdf_is_found_by_the_evidence_check():
    """태그를 뗀 caption도 원문 대조에서 찾는다(prepare._norm이 같은 태그를 지운다)."""
    from agent.prepare import _norm, evidence_found

    cap = PaperLayout(PDF).locate("Table 1").caption
    assert evidence_found(cap, [_norm(PDF)])
    assert evidence_found(PaperLayout(PDF).locate("Table 4").caption, [_norm(PDF)])


def test_unsure_means_not_appendix():
    """References 줄이나 caption을 못 찾거나 둘 이상이면 부록으로 보지 않는다(예전처럼 칸을 만든다)."""
    no_refs = PaperLayout(MATHPIX.replace("\\section*{References}", "Bibliography follows below"))
    assert no_refs.references is None and no_refs.locate("Table 6").appendix_only is False
    two_refs = PaperLayout(MATHPIX + "\n## References\n[9] Appendix reference.")
    assert two_refs.references is None and two_refs.locate("Table 6").appendix_only is False
    lay = PaperLayout(MATHPIX)
    missing = lay.locate("Table 9")
    assert missing.caption is None and missing.appendix_only is False
    assert lay.locate("Main results").appendix_only is False
    twice = PaperLayout(MATHPIX + "\nTable 6. The same caption written again.")
    assert twice.locate("Table 6").caption is None and twice.locate("Table 6").appendix_only is False


@pytest.mark.parametrize("line,want", [
    ("## **References**", True), ("# **REFERENCES**", True), ("\\section*{References}", True), ("## References", True),
    ("References", True), ("**7** **References**", True), ("## **7. References**", True), ("## **R** **EFERENCES**", True),
    ("Bibliography", True), ("## **Reference**", True),
    ("References to prior work are given below.", False), ("## **References and Notes on the Appendix**", False),
    ("Appendix B. References", False)])
def test_references_heading_forms(line: str, want: bool):
    assert is_references_heading(line) is want


@pytest.mark.parametrize("line,kind,num,want", [
    ("_Table 1._ Efficiency comparison", "Table", "1", True), ("**Table 1:** Results", "Table", "1", True),
    ("**Table 1** : Results", "Table", "1", True), ("_<u>Table 4.</u>_ <u>Statistics</u>", "Table", "4", True),
    ("Table 1．Efficiency", "Table", "1", True), ("TABLE 3. Results", "Table", "3", True), ("Fig. 3. Overview", "Figure", "3", True),
    ("**Fig. 1.** Overview", "Figure", "1", True), ("\\multicolumn{4}{c}{ Table 9. Simple grid search", "Table", "9", True),
    ("Figure 5.1: Gaussian targets", "Figure", "5", False), ("Figure 5.3 compares the relative", "Figure", "5", False),
    ("Table 2 presents the main results", "Table", "2", False), ("Table 12. Raw", "Table", "1", False),
    ("Figure A1. Capabilities", "Figure", "A1", True), ("### **4.3 Ablation** Table 2: Ablation", "Table", "2", False),
    ("|Table 2: x|", "Table", "2", False)])
def test_caption_forms(line: str, kind: str, num: str, want: bool):
    assert (PaperLayout(line).caption_line(kind, num) == 0) is want


@pytest.mark.parametrize("text,kind,num,want", [
    ("Table 1 and 6 show the tokens", "Table", "6", True), ("results in Table 7, 8 and 9 and", "Table", "8", True),
    ("Tables 8, and 9 contain", "Table", "9", True), ("See Figure 18a and Figure 18b", "Figure", "18", True),
    ("as can be seen in Figs. 2 and 3.", "Figure", "3", True), ("as shown in Tab. 4, SEMA", "Table", "4", True),
    ("Figure 5.3 compares", "Figure", "5", False), ("(see Table 1). Not only", "Table", "11", False),
    ("see Table 11.", "Table", "1", False), ("Figures 7-8 show", "Figure", "8", True), ("Ta-\nble 4 shows", "Table", "4", True),
    ("**Table 6**", "Table", "6", True), ("Table~6", "Table", "6", True), ("Table 61", "Table", "6", False),
    ("Table 6a", "Table", "6", True)])
def test_mentions_in_main_text(text: str, kind: str, num: str, want: bool):
    assert PaperLayout(text + "\n## References\n[1] x").mentioned_in_main(kind, num) is want


def test_clean_caption():
    assert clean_caption("_<u>Table 4.</u>_ <u>Statistics</u>") == "Table 4. Statistics"
    assert clean_caption("**Table 2:** Results on ImageNet , with $\\lambda$ = 0 _._ 1 ( ours )") == \
        "Table 2: Results on ImageNet, with $\\lambda$ = 0.1 (ours)"
    assert clean_caption("Table 3: P(y|x) for each class") == "Table 3: P(y|x) for each class"  # "|"는 둔다
    words = " ".join(f"w{i}" for i in range(100))
    cut = clean_caption(f"Table 1. {words}")
    assert cut.endswith(" ...") and len(cut.split()) == CAPTION_MAX_WORDS + 1
