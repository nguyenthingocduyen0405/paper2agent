"""쿠버네티스 API: Job 만들기, 상태와 로그 읽기, judge 워커에게 run 맡기기.

Job은 k8s/jobs/의 템플릿을 그대로 쓴다(scripts/k8s_run.sh와 같은 방식).
권한은 k8s/40-web.yaml의 Role(web)에 있다.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import yaml
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

NAMESPACE = os.environ.get("NAMESPACE", "paperbench")
IMAGE_TAG = os.environ.get("IMAGE_TAG", "latest")
# 비어 있으면 노드에 직접 넣은 이미지(imagePullPolicy: Never). 있으면(예: <계정>.dkr.ecr.us-east-1.amazonaws.com)
# Job의 paperbench/* 이미지를 그 레지스트리에서 받는다. 노드가 여러 대일 때 Job이 어느 노드에 떠도 이미지가 있게 한다.
IMAGE_REGISTRY = os.environ.get("IMAGE_REGISTRY", "").strip().rstrip("/")
TEMPLATES = Path(__file__).resolve().parent.parent / "k8s" / "jobs"
# Pod가 이 이유로 기다리면 저절로 풀리지 않는다. 실패로 본다.
STUCK_REASONS = {"ErrImageNeverPull", "ErrImagePull", "ImagePullBackOff", "InvalidImageName",
                 "CreateContainerConfigError", "CreateContainerError"}
# 레지스트리(ECR)에서 받을 때는 받기 오류가 잠깐 났다가 kubelet이 다시 받아 풀릴 수 있다(네트워크, 토큰 갱신,
# 새 노드에서 몇 GB짜리 런타임 이미지를 처음 받을 때). 그래서 이 이유는 Pod가 생긴 지 이 시간이 지나도 그대로일 때만 실패로 본다.
PULL_REASONS = {"ErrImagePull", "ImagePullBackOff"}
PULL_GRACE_SEC = int(os.environ.get("PULL_GRACE_SEC", "600"))

_apis = None


def _api():
    global _apis
    if _apis is None:
        config.load_incluster_config()
        _apis = (client.BatchV1Api(), client.CoreV1Api(), client.AppsV1Api())
    return _apis


def job_name(prefix: str, run: str) -> str:
    return f"{prefix}-{run}".lower().replace("_", "-")[:63]


def use_registry(manifest: dict, registry: str | None = None) -> dict:
    """registry(기본 IMAGE_REGISTRY)가 있으면 Job의 paperbench/* 이미지를 그 레지스트리 주소로 바꾸고 받아 오게(IfNotPresent) 한다."""
    registry = IMAGE_REGISTRY if registry is None else registry
    if not registry:
        return manifest
    pod = manifest["spec"]["template"]["spec"]
    for c in pod.get("initContainers", []) + pod.get("containers", []):
        if str(c.get("image", "")).startswith("paperbench/"):
            c["image"] = f"{registry}/{c['image']}"
            c["imagePullPolicy"] = "IfNotPresent"
    return manifest


def render_job(template: str, name: str, args: list[str], *, image: str | None = None,
               run_id: str | None = None) -> dict:
    text = (TEMPLATES / f"{template}.yaml").read_text(encoding="utf-8")
    text = (text.replace("__NAME__", name).replace("__TAG__", IMAGE_TAG)
            .replace("__ARGS__", json.dumps(args, ensure_ascii=False)))
    if image is not None:
        text = text.replace("__IMAGE__", image)
    if run_id is not None:
        text = text.replace("__RUN_ID__", run_id)
    return use_registry(yaml.safe_load(text))


def create_job(template: str, name: str, args: list[str], *, image: str | None = None, run_id: str | None = None) -> None:
    manifest = render_job(template, name, args, image=image, run_id=run_id)
    batch, _, _ = _api()
    try:
        batch.create_namespaced_job(NAMESPACE, manifest)
    except ApiException as e:
        if e.status != 409:  # 이미 있으면 그대로 쓴다(같은 단계를 다시 불러도 안전하다)
            raise


def job_state(name: str) -> tuple[str, str]:
    """("missing" | "running" | "succeeded" | "failed", 설명)"""
    batch, core, _ = _api()
    try:
        job = batch.read_namespaced_job(name, NAMESPACE)
    except ApiException as e:
        if e.status == 404:
            return "missing", ""
        raise
    for c in job.status.conditions or []:
        if c.status == "True" and c.type == "Complete":
            return "succeeded", ""
        if c.status == "True" and c.type == "Failed":
            return "failed", c.message or c.reason or ""
    for pod in core.list_namespaced_pod(NAMESPACE, label_selector=f"job-name={name}").items:
        stuck = pod_stuck(pod)
        if stuck:
            return "failed", stuck
    return "running", ""


def pod_stuck(pod, now: datetime | None = None) -> str:
    """Pod가 저절로 풀리지 않는 이유로 기다리고 있으면 그 설명, 아니면 ""."""
    created = pod.metadata.creation_timestamp
    age = ((now or datetime.now(timezone.utc)) - created).total_seconds() if created else PULL_GRACE_SEC
    for cs in (pod.status.init_container_statuses or []) + (pod.status.container_statuses or []):
        waiting = cs.state.waiting if cs.state else None
        if not waiting or waiting.reason not in STUCK_REASONS:
            continue
        if IMAGE_REGISTRY and waiting.reason in PULL_REASONS and age < PULL_GRACE_SEC:
            continue   # 레지스트리에서 다시 받는 중일 수 있다
        return f"{waiting.reason}: {waiting.message or ''}".strip()
    return ""


def job_logs(name: str, tail: int = 40) -> str:
    _, core, _ = _api()
    pods = core.list_namespaced_pod(NAMESPACE, label_selector=f"job-name={name}").items
    if not pods:
        return ""
    pod = max(pods, key=lambda p: p.metadata.creation_timestamp)
    try:
        return core.read_namespaced_pod_log(pod.metadata.name, NAMESPACE, tail_lines=tail) or ""
    except ApiException:
        return ""


def delete_job(name: str) -> None:
    """Job과 그 Pod를 지운다. 없으면 그냥 지나간다."""
    batch, _, _ = _api()
    try:
        batch.delete_namespaced_job(name, NAMESPACE, propagation_policy="Background")
    except ApiException as e:
        if e.status != 404:
            raise


def pods_alive(job_name: str) -> int:
    """이 Job의 Pod 가운데 아직 끝나지 않은(지우는 중 포함) 것의 수."""
    _, core, _ = _api()
    pods = core.list_namespaced_pod(NAMESPACE, label_selector=f"job-name={job_name}").items
    return sum(1 for p in pods if p.status.phase not in ("Succeeded", "Failed"))


def list_pods() -> list[dict]:
    _, core, _ = _api()
    out = []
    for p in core.list_namespaced_pod(NAMESPACE).items:
        cs = p.status.container_statuses or []
        labels = p.metadata.labels or {}
        waiting = next((c.state.waiting.reason for c in cs if c.state and c.state.waiting), None)
        out.append({"name": p.metadata.name, "phase": p.status.phase, "reason": waiting,
                    "ready": bool(cs) and all(c.ready for c in cs), "restarts": sum(c.restart_count for c in cs),
                    "terminating": p.metadata.deletion_timestamp is not None,
                    "finished": p.status.phase in ("Succeeded", "Failed"),
                    "created": p.metadata.creation_timestamp.timestamp() if p.metadata.creation_timestamp else None,
                    "app": labels.get("app") or labels.get("job-name") or ""})
    return sorted(out, key=lambda x: (x["app"], x["name"]))


def list_jobs() -> list[dict]:
    batch, _, _ = _api()
    return [{"name": j.metadata.name, "active": j.status.active or 0, "succeeded": j.status.succeeded or 0,
             "failed": j.status.failed or 0,
             "started": j.status.start_time.timestamp() if j.status.start_time else None}
            for j in batch.list_namespaced_job(NAMESPACE).items]


def worker_replicas() -> dict:
    _, _, apps = _api()
    dep = apps.read_namespaced_deployment("judge-worker", NAMESPACE)
    return {"want": dep.spec.replicas or 0, "ready": dep.status.ready_replicas or 0}


def worker_run() -> tuple[str | None, str | None]:
    """judge 워커가 지금 맡은 (RUN_ID, MOCK_JUDGE)."""
    _, _, apps = _api()
    dep = apps.read_namespaced_deployment("judge-worker", NAMESPACE)
    container = next(c for c in dep.spec.template.spec.containers if c.name == "worker")
    env = {e.name: e.value for e in (container.env or [])}
    return env.get("RUN_ID"), env.get("MOCK_JUDGE")


def assign_workers(run: str, mock: bool) -> None:
    """judge 워커에게 이 run을 맡긴다. 환경 변수가 바뀌므로 워커 Pod가 새로 뜬다(k8s_run.sh의 set env와 같다)."""
    _, _, apps = _api()
    for attempt in range(3):
        dep = apps.read_namespaced_deployment("judge-worker", NAMESPACE)
        container = next(c for c in dep.spec.template.spec.containers if c.name == "worker")
        env = [e for e in (container.env or []) if e.name not in ("RUN_ID", "MOCK_JUDGE")]
        env += [client.V1EnvVar(name="RUN_ID", value=run),
                client.V1EnvVar(name="MOCK_JUDGE", value="1" if mock else "0")]
        container.env = env
        try:
            apps.replace_namespaced_deployment("judge-worker", NAMESPACE, dep)
            return
        except ApiException as e:
            if e.status != 409 or attempt == 2:  # 409: 그사이 누가 바꿨다. 다시 읽고 시도한다
                raise


# 자동 확장 화면은 3초마다 부른다. API 서버가 느리면 요청이 쌓이지 않게 짧게 끊는다(초)
K8S_TIMEOUT = 5


def worker_pods() -> list[dict]:
    """judge 워커 Pod 목록(자동 확장 화면용): 이름, 노드, 상태, 준비 여부, 만든 시각."""
    _, core, _ = _api()
    out = []
    for p in core.list_namespaced_pod(NAMESPACE, label_selector="app=judge-worker", _request_timeout=K8S_TIMEOUT).items:
        cs = p.status.container_statuses or []
        waiting = next((c.state.waiting.reason for c in cs if c.state and c.state.waiting), None)
        out.append({"name": p.metadata.name, "node": p.spec.node_name or "", "phase": p.status.phase,
                    "reason": waiting, "ready": bool(cs) and all(c.ready for c in cs),
                    "terminating": p.metadata.deletion_timestamp is not None,
                    "created": p.metadata.creation_timestamp.timestamp() if p.metadata.creation_timestamp else None})
    return sorted(out, key=lambda x: x["created"] or 0)


def kill_worker(name: str = "") -> str:
    """judge 워커 Pod 하나를 바로 지운다(grace 0: 갑자기 죽은 것처럼). 장애 시연용.
    Deployment가 새 Pod를 띄우고, 죽은 Pod가 들고 있던 항목은 CLAIM_IDLE_SEC 뒤 다른 워커가 가져간다.
    app=judge-worker 라벨이 붙은 Pod만 지운다. 지운 Pod 이름을 돌려준다."""
    _, core, _ = _api()
    pods = [p for p in core.list_namespaced_pod(NAMESPACE, label_selector="app=judge-worker", _request_timeout=K8S_TIMEOUT).items
            if p.metadata.deletion_timestamp is None and p.status.phase == "Running"]
    if name:
        pods = [p for p in pods if p.metadata.name == name]
    if not pods:
        raise LookupError("지울 수 있는 judge 워커 Pod가 없습니다")
    import random
    victim = random.choice(pods)
    core.delete_namespaced_pod(victim.metadata.name, NAMESPACE, grace_period_seconds=0, _request_timeout=K8S_TIMEOUT)
    return victim.metadata.name


def keda_scaling() -> dict:
    """KEDA ScaledObject(judge-worker)와 그 HPA의 상태. 꺼져 있거나 KEDA가 없으면 enabled=False.
    권한: k8s/40-web.yaml의 Role에 scaledobjects, horizontalpodautoscalers get이 있어야 한다."""
    _api()
    try:
        so = client.CustomObjectsApi().get_namespaced_custom_object(
            "keda.sh", "v1alpha1", NAMESPACE, "scaledobjects", "judge-worker", _request_timeout=K8S_TIMEOUT)
    except ApiException as e:
        if e.status in (403, 404):
            return {"enabled": False, "reason": "권한 없음" if e.status == 403 else ""}
        raise
    spec = so.get("spec", {})
    trig = next(iter(spec.get("triggers") or []), {}).get("metadata", {})
    out = {"enabled": True, "min": spec.get("minReplicaCount"), "max": spec.get("maxReplicaCount"),
           "target": _num(trig.get("targetValue")), "fallback": (spec.get("fallback") or {}).get("replicas"),
           "ready": next((c.get("status") == "True" for c in so.get("status", {}).get("conditions", [])
                          if c.get("type") == "Ready"), None),
           "desired": None, "current": None}
    hpa_name = so.get("status", {}).get("hpaName") or "keda-hpa-judge-worker"
    try:
        hpa = client.AutoscalingV2Api().read_namespaced_horizontal_pod_autoscaler(hpa_name, NAMESPACE, _request_timeout=K8S_TIMEOUT)
        out["desired"], out["current"] = hpa.status.desired_replicas, hpa.status.current_replicas
    except ApiException as e:
        if e.status not in (403, 404):
            raise
    return out


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
