"""파일이 달라도 내용이 같은 논문인지 가린다(LLM을 부르지 않는다).

같은 논문이라도 파일은 여러 가지다: arXiv 판(v1, v2), 학회 PDF, 직접 만든 markdown. 파일 해시(records.fingerprint)는
이것들을 다른 논문으로 본다. 그래서 글 내용으로 한 번 더 본다.

1. 비슷한 글인가: 글을 단어로 나눠 연속한 6단어 조각(shingle)의 해시 가운데 가장 작은 SKETCH_SIZE개를 서명으로 둔다
   (bottom-k 스케치). 두 서명으로 두 글의 조각 집합이 얼마나 겹치는지(Jaccard)를 어림한다.
2. 그 논문의 채점 기준이 이 글에도 맞는가: 예전에 설계한 채점 기준의 항목마다 단 논문 근거 문장(paper_evidence,
   원문에서 그대로 찾은 것만) 가운데 이 글에서도 그대로 찾은 비율.
둘 다 기준을 넘으면 같은 논문으로 보고 그 채점 기준을 다시 쓴다. 애매하면 새로 설계한다(잘못 맞추면 엉뚱한 기준으로 채점한다).
기준은 '같은 판(또는 조금 고친 판)'을 잡도록 정했다. 많이 고쳐 쓴 판이나 내용이 크게 늘어난 판은 새로 설계한다.

측정 (2026-11-30, PaperBench 23편과 그 arXiv 판들, 글은 모두 서비스와 같은 pymupdf4llm 변환)
                                     비슷한 정도(스케치)   근거 문장(앞 판의 기준을 이 판에서)
  같은 판, 다른 PDF 파일              0.92~1.00             88~100%
  앞선 arXiv 판 (v1 ↔ 최종판)          0.09~0.86             67~94%  (6편)
  다른 논문                            0.02 이하             1.9% 이하
  같은 판인데 벤치마크 markdown ↔ PDF  0.28~0.80             45~86%  (형식 차이: 대개 새로 설계된다)
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata

SHINGLE_WORDS = 6
SKETCH_SIZE = 256
MIN_SIMILARITY = 0.60  # 같은 판(0.92 이상)은 넘고, 많이 고쳐 쓴 판(0.09~0.3)은 못 넘는다. 다른 논문은 0.02 이하
MIN_EVIDENCE = 0.85    # 앞 판의 채점 기준 근거 문장이 이 글에 85% 넘게 그대로 있어야 한다
MIN_QUOTES = 10        # 근거 문장이 이보다 적은 채점 기준은 내용으로 맞추지 않는다(판단할 거리가 모자라다)


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).lower())


def signature(text: str) -> list[int]:
    """글의 서명: 6단어 조각 해시(64비트) 가운데 가장 작은 SKETCH_SIZE개, 오름차순."""
    w = _words(text)
    hashes = {int.from_bytes(hashlib.blake2b(" ".join(w[i:i + SHINGLE_WORDS]).encode(), digest_size=8).digest(), "big")
              for i in range(len(w) - SHINGLE_WORDS + 1)}
    return sorted(hashes)[:SKETCH_SIZE]


def similarity(a: list[int], b: list[int]) -> float:
    """두 서명으로 어림한 Jaccard 유사도(0~1). 합집합에서 가장 작은 k개 가운데 양쪽에 다 있는 것의 비율."""
    if not a or not b:
        return 0.0
    k = min(SKETCH_SIZE, max(len(a), len(b)))
    union = sorted(set(a) | set(b))[:k]
    both = set(a) & set(b)
    return sum(x in both for x in union) / len(union)


def dumps(sig: list[int]) -> str:
    return json.dumps(sig, separators=(",", ":"))


def loads(text: str | None) -> list[int]:
    return json.loads(text) if text else []


# agent/prepare.py의 NORM_SYMBOLS, NORM_VARIANTS, NORM_FORMAT과 같다(web 이미지에는 agent 패키지가 없어 옮겨 적었다.
# tests/test_paper_match.py가 두 norm이 같은 결과를 내는지 확인한다)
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
NORM_TAG = re.compile(r"<!--.*?-->|</?(?:sup|sub|u|b|i|em|strong|mark|s|del|code|span|br)\s*/?>", re.I | re.S)


def _symbols(text: str) -> str:
    return "".join(NORM_SYMBOLS.get(ch, ch) for ch in text)


def norm(text: str) -> str:
    """원문 대조용: 글자와 숫자만 남기고 HTML 태그를 지우고 LaTeX와 유니코드 기호를 같게 본다.
    agent/prepare.py의 _norm과 같아야 한다(근거 문장을 찾은 방법이 같아야 한다)."""
    text = unicodedata.normalize("NFKC", _symbols(NORM_TAG.sub(" ", text)))
    for a, b in NORM_VARIANTS.items():
        text = text.replace(a, b)
    text = _symbols(NORM_FORMAT.sub(" ", text))
    return re.sub(r"[\W_]+", "", text.lower())


def _found(quote: str, normed: str) -> bool:
    """agent/prepare.py의 evidence_found와 같은 규칙(줄임표로 나뉜 조각은 모두 있어야 하고, 12자 미만은 치지 않는다)."""
    parts = [p for p in (norm(x) for x in re.split(r"\.\.\.|…|\[\.\.\.\]", quote)) if p]
    return bool(parts) and sum(len(p) for p in parts) >= 12 and all(p in normed for p in parts)


def rubric_quotes(rubric: dict) -> list[str]:
    """채점 기준 리프의 근거 문장 가운데 설계할 때 원문에서 그대로 찾은 것. 같은 문장은 한 번만 넣는다:
    격자의 칸들은 표 caption 하나를 같이 달아서, 그대로 두면 caption 하나가 비율을 좌우한다."""
    out: list[str] = []
    seen: set[str] = set()

    def walk(n: dict) -> None:
        if not n.get("sub_tasks"):
            q = " ".join((n.get("paper_evidence") or "").split())
            if n.get("evidence_found") and q and q not in seen:
                seen.add(q)
                out.append(q)
            return
        for c in n["sub_tasks"]:
            walk(c)

    walk(rubric)
    return out


def evidence_ratio(quotes: list[str], text: str) -> float:
    normed = norm(text)
    return sum(_found(q, normed) for q in quotes) / len(quotes) if quotes else 0.0
