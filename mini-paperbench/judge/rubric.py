"""루브릭 JSON에서 리프 노드와 그 앞 맥락(preceding criteria)을 뽑는다."""
import json
from pathlib import Path


def load_leaves(rubric_path: Path) -> list[dict]:
    """리프마다 {id, requirements, task_category, preceding} 를 루브릭 순서대로 돌려준다.

    preceding: 원본 TaskNode.get_prior_nodes와 같은 규칙
    (조상 + 앞선 형제 + 조상의 앞선 형제)의 requirements 목록.
    group: 실험 격자 노드("grid": true, agent/rubric_graph.py)의 바로 아래 Code Development 리프에만 붙는다(그 노드의 id).
    작업 생성기가 같은 group의 리프를 한 메시지로 묶어 judge가 한 번에 채점한다(judge.judge.judge_group).
    """
    root = json.loads(Path(rubric_path).read_text())
    leaves: list[dict] = []

    def walk(node: dict, prior: list[str], group: str | None) -> None:
        if not node["sub_tasks"]:
            leaf = {
                "id": node["id"],
                "requirements": node["requirements"],
                "task_category": node.get("task_category"),
                "preceding": prior,
            }
            if group and leaf["task_category"] == "Code Development":
                leaf["group"] = group
            leaves.append(leaf)
            return
        prior = prior + [node["requirements"]]
        kid_group = node["id"] if node.get("grid") else None
        for i, child in enumerate(node["sub_tasks"]):
            siblings = [s["requirements"] for s in node["sub_tasks"][:i]]
            walk(child, prior + siblings, kid_group)

    walk(root, [], None)
    return leaves
