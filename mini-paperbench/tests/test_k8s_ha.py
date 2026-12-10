"""여러 노드 배포(EFS + 레지스트리 + 로드 밸런서)를 위한 매니페스트와 Job 렌더링 검사."""
from pathlib import Path

import yaml

from web import k8s

ROOT = Path(__file__).resolve().parents[1]
K8S = ROOT / "k8s"
DATA_PODS = ["30-judge-worker.yaml", "40-web.yaml", "41-orchestrator.yaml"] + [f"jobs/{p.name}" for p in (K8S / "jobs").glob("*.yaml")]


def _docs(rel: str) -> list[dict]:
    return [d for d in yaml.safe_load_all((K8S / rel).read_text(encoding="utf-8").replace("__ARGS__", "[]")) if d]


def _pod_spec(doc: dict) -> dict:
    return doc["spec"]["template"]["spec"]


def test_data_pods_use_shared_pvc_not_hostpath():
    for rel in DATA_PODS:
        for doc in _docs(rel):
            if doc["kind"] not in ("Deployment", "Job"):
                continue
            vols = {v["name"]: v for v in _pod_spec(doc).get("volumes", [])}
            assert "hostPath" not in (K8S / rel).read_text(encoding="utf-8"), rel
            assert vols["data"]["persistentVolumeClaim"]["claimName"] == "paperagent-data", rel
            for c in _pod_spec(doc)["containers"]:
                for m in c.get("volumeMounts", []):
                    if m["mountPath"] == "/app/results":
                        assert m == {"name": "data", "mountPath": "/app/results", "subPath": "results"}, rel


def test_storage_variants_define_same_claims():
    local = {(d["kind"], d["metadata"]["name"]) for d in _docs("15-storage-local.yaml")}
    efs = {(d["kind"], d["metadata"]["name"]) for d in _docs("15-storage-efs.yaml")}
    assert local == efs == {("PersistentVolume", "paperagent-data"), ("PersistentVolume", "paperagent-caddy"),
                            ("PersistentVolumeClaim", "paperagent-data"), ("PersistentVolumeClaim", "paperagent-caddy")}
    for d in _docs("15-storage-local.yaml"):
        if d["kind"] == "PersistentVolume":   # 로컬 디스크는 그 디스크가 있는 노드에만 묶는다
            term = d["spec"]["nodeAffinity"]["required"]["nodeSelectorTerms"][0]["matchExpressions"][0]
            assert term == {"key": "paperagent/primary", "operator": "In", "values": ["true"]}
    for d in _docs("15-storage-efs.yaml"):
        if d["kind"] == "PersistentVolume":
            assert d["spec"]["csi"]["driver"] == "efs.csi.aws.com"
            assert "nodeAffinity" not in d["spec"]
        else:
            assert d["spec"]["storageClassName"] == "" and d["spec"]["volumeName"] == d["metadata"]["name"]


def test_node_local_state_is_pinned_to_primary_node():
    redis = next(d for d in _docs("20-redis.yaml") if d["kind"] == "Deployment")
    assert _pod_spec(redis)["nodeSelector"] == {"paperagent/primary": "true"}


def test_bridge_no_longer_requires_node_local_image_label():
    bridge = next(d for d in _docs("25-claude-bridge.yaml") if d["kind"] == "Deployment")
    aff = _pod_spec(bridge)["affinity"]["nodeAffinity"]
    assert "requiredDuringSchedulingIgnoredDuringExecution" not in aff
    assert "bridge-image" not in (K8S / "25-claude-bridge.yaml").read_text(encoding="utf-8")


def test_frontends_spread_across_nodes():
    for rel, app, n in (("40-web.yaml", "web", 2), ("57-caddy.yaml", "caddy", 2), ("30-judge-worker.yaml", "judge-worker", 6)):
        dep = next(d for d in _docs(rel) if d["kind"] == "Deployment")
        assert dep["spec"]["replicas"] == n
        tsc = _pod_spec(dep)["topologySpreadConstraints"][0]
        assert tsc["topologyKey"] == "kubernetes.io/hostname" and tsc["labelSelector"]["matchLabels"]["app"] == app
        if app in ("web", "caddy"):   # 입구는 노드마다 반드시 하나씩, 내려간 노드는 세지 않는다
            assert tsc["whenUnsatisfiable"] == "DoNotSchedule" and tsc["nodeTaintsPolicy"] == "Honor"
            assert tsc["matchLabelKeys"] == ["pod-template-hash"]
    caddy = next(d for d in _docs("57-caddy.yaml") if d["kind"] == "Deployment")
    vols = {v["name"]: v for v in _pod_spec(caddy)["volumes"]}
    assert vols["caddy-data"]["persistentVolumeClaim"]["claimName"] == "paperagent-caddy"


def test_render_job_without_registry_keeps_node_images(monkeypatch):
    monkeypatch.setattr(k8s, "IMAGE_TAG", "abc1234")
    monkeypatch.setattr(k8s, "IMAGE_REGISTRY", "")
    job = k8s.render_job("agent-run", "agent-r1", ["--x"])
    c = job["spec"]["template"]["spec"]["containers"][0]
    assert c["image"] == "paperbench/agent:abc1234" and c["imagePullPolicy"] == "Never"


def test_render_job_with_registry_pulls_from_it(monkeypatch):
    reg = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
    monkeypatch.setattr(k8s, "IMAGE_TAG", "abc1234")
    monkeypatch.setattr(k8s, "IMAGE_REGISTRY", reg)
    for tpl in ("agent-run", "analyze", "prepare"):
        c = k8s.render_job(tpl, f"{tpl}-r1", [])["spec"]["template"]["spec"]["containers"][0]
        assert c["image"].startswith(f"{reg}/paperbench/") and c["imagePullPolicy"] == "IfNotPresent"
    cpu = k8s.render_job("cpu-run", "cpu-r1", [], image="paperbench/runtime-formal", run_id="r1")
    c = cpu["spec"]["template"]["spec"]["containers"][0]
    assert c["image"] == f"{reg}/paperbench/runtime-formal:abc1234"
    mounts = {m["mountPath"]: m for m in c["volumeMounts"]}
    assert mounts["/app/data/agent_runs/r1"]["subPath"] == "agent_runs/r1"


def _pod(reason: str, age_sec: float, now):
    from datetime import timedelta
    from types import SimpleNamespace as N
    cs = N(state=N(waiting=N(reason=reason, message="x")))
    return N(metadata=N(creation_timestamp=now - timedelta(seconds=age_sec)),
             status=N(init_container_statuses=None, container_statuses=[cs]))


def test_image_pull_errors_get_a_grace_period_only_with_a_registry(monkeypatch):
    from datetime import datetime, timezone
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(k8s, "PULL_GRACE_SEC", 600)
    monkeypatch.setattr(k8s, "IMAGE_REGISTRY", "123456789012.dkr.ecr.us-east-1.amazonaws.com")
    assert k8s.pod_stuck(_pod("ImagePullBackOff", 60, now), now) == ""            # 다시 받는 중일 수 있다
    assert k8s.pod_stuck(_pod("ImagePullBackOff", 900, now), now).startswith("ImagePullBackOff")
    assert k8s.pod_stuck(_pod("CreateContainerConfigError", 5, now), now)          # 기다려도 풀리지 않는다
    monkeypatch.setattr(k8s, "IMAGE_REGISTRY", "")
    assert k8s.pod_stuck(_pod("ErrImagePull", 5, now), now).startswith("ErrImagePull")
    assert k8s.pod_stuck(_pod("ContainerCreating", 5000, now), now) == ""
