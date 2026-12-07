#!/usr/bin/env bash
# EKS 배포를 끈다. 다시 켤 때는 scripts/eks_up.sh.
#   --pause  잠시 끄기: LoadBalancer와 노드만 지우고 클러스터(설정, Secret, ConfigMap)는 남긴다.
#            노드·디스크·ELB 요금은 없고 컨트롤 플레인 요금(시간당 0.10달러)만 나간다. eks_up.sh로 약 10분 만에 다시 켠다
#   (없음)   다 지우기: 클러스터까지 지운다. 요금이 없고, 다시 만들면 약 16분 걸린다
#   --purge  다 지우고 ECR 저장소(이미지)도 지운다
# 노드 디스크의 /data(SQLite, 예제 데이터)는 노드와 함께 지워진다. eks_up.sh가 예제 데이터를 다시 넣는다.
# 사용(Git Bash, 내 PC): scripts/eks_down.sh [--pause | --purge]
set -euo pipefail
cd "$(dirname "$0")/.."

AWS=${AWS:-aws}
REGION=${REGION:-us-east-1}
CLUSTER=${CLUSTER:-paperagent-eks}
NODEGROUP=${NODEGROUP:-main}
KUBECONFIG_FILE=${KUBECONFIG_FILE:-$HOME/.kube/paperagent-eks}
IMAGES="web judge-worker agent"
CR=$(printf '\r')
aws_() { "$AWS" --region "$REGION" "$@" | tr -d "$CR"; }
step() { echo; echo "=== $* ==="; }

if aws_ eks describe-cluster --name "$CLUSTER" >/dev/null 2>&1; then
  step "1/4 LoadBalancer Service"
  aws_ eks update-kubeconfig --name "$CLUSTER" --kubeconfig "$KUBECONFIG_FILE" --alias "$CLUSTER" >/dev/null
  kubectl --kubeconfig "$KUBECONFIG_FILE" -n paperbench delete svc web-public --ignore-not-found --wait=true || true

  step "2/4 node group"
  if aws_ eks describe-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" >/dev/null 2>&1; then
    aws_ eks delete-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" --query nodegroup.status --output text
    aws_ eks wait nodegroup-deleted --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP"
  fi

  if [ "${1:-}" = "--pause" ]; then
    echo; echo "paused: cluster $CLUSTER kept (control plane only). Turn on again: scripts/eks_up.sh"; exit 0
  fi

  step "3/4 cluster"
  aws_ eks delete-cluster --name "$CLUSTER" --query cluster.status --output text
  aws_ eks wait cluster-deleted --name "$CLUSTER"
else
  echo "cluster $CLUSTER: none"
fi

if [ "${1:-}" = "--purge" ]; then
  step "4/4 ECR repositories"
  for img in $IMAGES; do
    aws_ ecr delete-repository --repository-name "paperbench/$img" --force --query repository.repositoryName --output text 2>/dev/null || true
  done
fi
echo "done"
