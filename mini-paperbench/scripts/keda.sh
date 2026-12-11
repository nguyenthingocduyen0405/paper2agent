#!/usr/bin/env bash
# judge 워커 자동 확장(KEDA)을 켜고 끈다. 노드 1(k3s 서버)에서 mini-paperbench 폴더에서 실행한다.
#
#   scripts/keda.sh on [워커당 목표 항목 수]   KEDA 설치(처음 한 번) + k8s/60-judge-worker-keda.yaml 적용. 기본 목표 5
#   scripts/keda.sh off                       자동 확장을 끄고 워커를 예전처럼 6개로 고정한다(KEDA 자체는 남긴다)
#   scripts/keda.sh status                    남은 일, 워커 수, HPA 상태
#   scripts/keda.sh watch                     위 상태를 5초마다 찍는다(시연용, Ctrl+C로 끝)
#   scripts/keda.sh uninstall                 KEDA까지 지운다
#
# 필요한 것: 웹 Secret web-secrets에 SERVICE_TOKEN(.env에 SERVICE_TOKEN=... 넣고 bootstrap.sh). KEDA가 이 토큰으로 웹에 묻는다.
# 켜 둔 동안 scripts/k8s_run.sh scale은 효과가 없다(HPA가 곧 되돌린다). bootstrap.sh를 다시 돌려도 HPA가 다시 맞춘다.
set -euo pipefail
cd "$(dirname "$0")/.."

KEDA_VERSION=${KEDA_VERSION:-2.21.1}
KEDA_URL="https://github.com/kedacore/keda/releases/download/v$KEDA_VERSION/keda-$KEDA_VERSION-core.yaml"
KUBECTL=${KUBECTL:-"sudo k3s kubectl"}
K="$KUBECTL -n paperbench"
step() { echo; echo "=== $* ==="; }

backlog() {  # 웹 Pod 안에서 Redis를 직접 읽는다(토큰이 필요 없다)
  $K exec deploy/web -- python -c 'import json; from judge.backlog import backlog; from judge.common import connect; b = backlog(connect()); print(json.dumps({k: b[k] for k in ("backlog", "runs", "paused_until")}))' 2>/dev/null \
    || echo '{"backlog": "?"}'
}

status() {
  echo "남은 일: $(backlog)"
  $K get deploy judge-worker -o jsonpath='워커: 원하는 {.spec.replicas}개, 준비 {.status.readyReplicas}개{"\n"}'
  $K get scaledobject judge-worker 2>/dev/null || echo "(자동 확장 꺼짐)"
  $K get hpa keda-hpa-judge-worker 2>/dev/null || true
}

case "${1:-}" in
  on)
    TARGET=${2:-5}
    [[ "$TARGET" =~ ^[0-9]+$ && "$TARGET" -ge 1 ]] || { echo "목표 항목 수는 1 이상의 정수"; exit 1; }
    if ! $K get secret web-secrets -o jsonpath='{.data.SERVICE_TOKEN}' 2>/dev/null | grep -q .; then
      echo "ERROR: Secret web-secrets에 SERVICE_TOKEN이 없다. .env에 SERVICE_TOKEN=<긴 무작위 문자열>을 넣고 scripts/bootstrap.sh를 다시 돌린다."
      exit 1
    fi
    step "1/3 KEDA $KEDA_VERSION"
    if $KUBECTL get deploy -n keda keda-operator >/dev/null 2>&1; then
      echo "이미 설치되어 있다: $($KUBECTL get deploy -n keda keda-operator -o jsonpath='{.spec.template.spec.containers[0].image}')"
    else
      # admission webhook 없는 core 매니페스트. CRD가 커서 server-side apply를 쓴다
      $KUBECTL apply --server-side -f "$KEDA_URL"
    fi
    $KUBECTL -n keda rollout status deploy/keda-operator --timeout=300s
    $KUBECTL -n keda rollout status deploy/keda-metrics-apiserver --timeout=300s
    step "2/3 웹이 큐 상태 API를 갖고 있는지"
    if ! $K exec deploy/web -- python -c 'import judge.backlog' 2>/dev/null; then
      echo "ERROR: 웹 이미지에 judge/backlog.py가 없다. 이 커밋으로 scripts/bootstrap.sh를 다시 돌려 이미지를 새로 만든다."
      exit 1
    fi
    step "3/3 ScaledObject (워커당 목표 $TARGET개)"
    sed -e "s/__TARGET_PER_WORKER__/$TARGET/" k8s/60-judge-worker-keda.yaml | $KUBECTL apply -f -
    sleep 15
    status
    ;;
  off)
    $K delete scaledobject judge-worker --ignore-not-found
    $K delete triggerauthentication judge-backlog-auth --ignore-not-found
    $K scale deployment/judge-worker --replicas=6
    status
    ;;
  status)
    status
    ;;
  watch)
    while true; do
      printf '%s  남은 일 %s  워커 %s\n' "$(date +%H:%M:%S)" \
        "$(backlog | python3 -c 'import json,sys; print(json.load(sys.stdin)["backlog"])' 2>/dev/null || echo '?')" \
        "$($K get deploy judge-worker -o jsonpath='{.status.readyReplicas}/{.spec.replicas}')"
      sleep 5
    done
    ;;
  uninstall)
    "$0" off || true
    $KUBECTL delete -f "$KEDA_URL" --ignore-not-found
    ;;
  *)
    sed -n '2,12p' "$0"; exit 1 ;;
esac
