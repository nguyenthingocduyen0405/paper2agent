"""작업 점수: PaperBench처럼 채점 기준 트리의 가중치로 계산한다.

노드 점수 = 자식 점수의 가중 평균(자식의 weight). 리프 점수 = 충족 1, 아니면 0(부분 충족도 0).
검증하지 않은 리프(코드 구현 항목만 검증하면 실행·결과 항목)와 검증 오류 리프는 빼고, 검증한 리프가 하나도 없는
자식도 뺀다. 그래서 코드 구현 항목만 검증한 작업은 그 리프들로 이룬 트리의 점수다(PaperBench Code-Dev와 같은 방식).

항목 수로 센 비율(충족/검증)과 다른 점: 한 영역이 잘게 나뉘어 항목이 많아도 그 영역의 비중은 형제 영역과 같다.
자동 설계한 기준(deep)은 설정값 하나하나가 항목이 되기 쉬워서, 항목 수 비율은 그런 영역에 끌려간다.
합성 논문 18개 제출물에서 정답 점수와의 상관이 0.69(항목 수 비율)에서 0.84(트리 가중치)로 올랐다(2026-11-30).
"""
from __future__ import annotations

import json
from pathlib import Path


def tree_score(root: dict, scores: dict[str, int]) -> float | None:
    """scores: 리프 id → 0/1(검증한 리프만). 검증한 리프가 없으면 None."""
    def walk(n: dict) -> float | None:
        kids = n.get("sub_tasks") or []
        if not kids:
            s = scores.get(n.get("id"))
            return None if s is None else float(s)
        num = den = 0.0
        for c in kids:
            v = walk(c)
            if v is None:
                continue
            w = float(c.get("weight", 1) if c.get("weight") is not None else 1)
            num += w * v
            den += w
        return num / den if den > 0 else None

    return walk(root)


def leaf_scores(leaves: dict) -> dict[str, int]:
    """결과 JSON의 leaves(리프 id → {score | error}) 중 검증한 것."""
    return {lid: int(v["score"]) for lid, v in leaves.items() if "error" not in v and v.get("score") is not None}


def run_score(paper_dir: Path | str, leaves: dict) -> dict:
    """{"passed", "judged", "errors", "weighted"(0~1, 기준을 읽지 못하면 None)}"""
    scores = leaf_scores(leaves)
    out = {"passed": sum(scores.values()), "judged": len(scores), "errors": len(leaves) - len(scores), "weighted": None}
    try:
        root = json.loads((Path(paper_dir) / "rubric.json").read_text())
    except (OSError, ValueError):
        return out
    w = tree_score(root, scores)
    out["weighted"] = round(w, 4) if w is not None else None
    return out


def pct(score: dict | None) -> int | None:
    """보여 줄 점수(%): 가중치 점수가 있으면 그것, 없으면(예전 작업) 항목 수 비율."""
    if not score:
        return None
    if score.get("weighted") is not None:
        return round(100 * score["weighted"])
    return round(100 * score["passed"] / score["judged"]) if score.get("judged") else None
