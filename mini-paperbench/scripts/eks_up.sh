#!/usr/bin/env bash
# EKS 배포: k3s와 같은 매니페스트(k8s/)를 Amazon EKS에 올린다. 평소에는 꺼 둔다(scripts/eks_down.sh).
#
# 왜 평소에 꺼 두나: EKS 컨트롤 플레인은 시간당 요금이 붙고 멈출 수 없다(노드를 0대로 줄여도 계속 나간다).
# Learner Lab은 세션이 끝나면 EC2만 끄므로, 켜 둔 채로 두면 아무도 쓰지 않는 동안에도 크레딧이 나간다.
#
# Learner Lab 제약: IAM 역할을 만들 수 없다. 그래서 클러스터 역할과 노드 역할 모두 LabRole을 쓰고,
# 역할을 새로 만드는 eksctl 대신 AWS CLI를 쓴다.
#
# k3s 배포(bootstrap.sh)와 다른 점
#   이미지      노드에 직접 넣지 않고 ECR에 올린다. k3s 노드에 이미 있는 이미지를 그대로 옮긴다(다시 빌드하지 않는다)
#   Job 템플릿  이미지 안의 /app/k8s/jobs 대신 ECR 주소로 바꾼 템플릿을 ConfigMap으로 덮어 쓴다(앱 코드는 그대로)
#   외부 공개   Caddy+Elastic IP 대신 Service type LoadBalancer(k8s/56-web-public.yaml). 시험용이라 http만
#   저장        DATABASE_URL과 S3_BUCKET을 넣지 않는다: 운영 RDS·S3를 건드리지 않고 /data의 SQLite를 쓴다
#   빼는 것     claude-bridge(Claude 토큰을 넣지 않는다), Caddy, cloudflared, Hermes. 그래서 이 배포의 확인은
#               LLM을 부르지 않는 작업(예제 논문 + 기존 제출물 + 모의 채점)으로 한다
#   /data       노드 디스크(hostPath). 노드가 1대라 k3s와 같다. 운영으로 쓰려면 EBS CSI의 PVC로 바꿔야 한다
#
# 사용(Git Bash, 내 PC):
#   K3S_SSH="ssh -i ~/paperagent.pem ubuntu@<k3s 노드 주소>" scripts/eks_up.sh
#   AWS CLI 자격 증명은 Learner Lab의 AWS Details 값(~/.aws/credentials). kubectl이 있어야 한다.
#   관리자 비밀번호는 화면에 찍지 않고 ~/.paperagent/eks-admin.txt에만 남긴다.
# 단계: 1 클러스터 2 노드 그룹 3 kubeconfig 4 ECR 5 Secret·ConfigMap 6 매니페스트 7 예제 데이터 8 주소
set -euo pipefail
cd "$(dirname "$0")/.."

AWS=${AWS:-aws}
REGION=${REGION:-us-east-1}
CLUSTER=${CLUSTER:-paperagent-eks}
NODEGROUP=${NODEGROUP:-main}
NODE_TYPE=${NODE_TYPE:-t3.large}
NODES=${NODES:-1}
K8S_VERSION=${K8S_VERSION:-1.37}
KUBECONFIG_FILE=${KUBECONFIG_FILE:-$HOME/.kube/paperagent-eks}
IMAGES="web judge-worker agent"
: "${K3S_SSH:?K3S_SSH=\"ssh -i <key> ubuntu@<k3s node>\" 가 필요하다(이미지를 옮겨 오고 예제 데이터를 복사한다)}"

CR=$(printf '\r')
aws_() { "$AWS" --region "$REGION" "$@" | tr -d "$CR"; }   # Windows AWS CLI는 CRLF로 찍는다
# Git Bash는 /로 시작하는 인자를 Windows 경로로 바꾼다(컨테이너 안 경로 /data도). kubectl에는 끄고,
# 내 PC의 파일 경로만 winpath로 바꿔 넘긴다
winpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else echo "$1"; fi; }
k() { MSYS_NO_PATHCONV=1 kubectl --kubeconfig "$(winpath "$KUBECONFIG_FILE")" "$@"; }
step() { echo; echo "=== $* ==="; }

ACCOUNT=$(aws_ sts get-caller-identity --query Account --output text)
REG="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
ROLE=$(aws_ iam get-role --role-name LabRole --query Role.Arn --output text)
TAG=${TAG:-$($K3S_SSH "sudo k3s kubectl -n paperbench get deploy web -o jsonpath='{.spec.template.spec.containers[0].image}'" | sed 's/.*://')}
echo "image tag: $TAG"

step "1/8 cluster $CLUSTER"
if ! aws_ eks describe-cluster --name "$CLUSTER" >/dev/null 2>&1; then
  VPC=$(aws_ ec2 describe-vpcs --filters Name=isDefault,Values=true --query 'Vpcs[0].VpcId' --output text)
  # us-east-1e는 EKS 컨트롤 플레인을 지원하지 않는다. a, b, c를 쓴다
  SUBNETS=$(aws_ ec2 describe-subnets --filters Name=vpc-id,Values="$VPC" \
    "Name=availability-zone,Values=${REGION}a,${REGION}b,${REGION}c" --query 'Subnets[].SubnetId' --output text | tr '\t' ',')
  aws_ eks create-cluster --name "$CLUSTER" --role-arn "$ROLE" --kubernetes-version "$K8S_VERSION" \
    --resources-vpc-config "subnetIds=$SUBNETS,endpointPublicAccess=true,endpointPrivateAccess=true" \
    --access-config authenticationMode=API_AND_CONFIG_MAP,bootstrapClusterCreatorAdminPermissions=true \
    --tags project=paperagent --query cluster.status --output text
fi
aws_ eks wait cluster-active --name "$CLUSTER"
echo "cluster active"

step "2/8 node group $NODEGROUP ($NODES x $NODE_TYPE)"
if ! aws_ eks describe-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" >/dev/null 2>&1; then
  SUBNETS=$(aws_ eks describe-cluster --name "$CLUSTER" --query 'cluster.resourcesVpcConfig.subnetIds' --output text | tr '\t' ' ')
  # shellcheck disable=SC2086
  aws_ eks create-nodegroup --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" --node-role "$ROLE" \
    --subnets $SUBNETS --instance-types "$NODE_TYPE" --disk-size 30 --ami-type AL2023_x86_64_STANDARD \
    --scaling-config "minSize=0,maxSize=$NODES,desiredSize=$NODES" --tags project=paperagent \
    --query nodegroup.status --output text
else
  aws_ eks update-nodegroup-config --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP" \
    --scaling-config "minSize=0,maxSize=$NODES,desiredSize=$NODES" --query update.status --output text || true
fi
aws_ eks wait nodegroup-active --cluster-name "$CLUSTER" --nodegroup-name "$NODEGROUP"

step "3/8 kubeconfig ($KUBECONFIG_FILE)"
mkdir -p "$(dirname "$KUBECONFIG_FILE")"
aws_ eks update-kubeconfig --name "$CLUSTER" --kubeconfig "$KUBECONFIG_FILE" --alias "$CLUSTER" >/dev/null
k wait --for=condition=Ready node --all --timeout=600s

step "4/8 ECR: k3s 노드의 이미지를 그대로 옮긴다"
for img in $IMAGES; do
  aws_ ecr describe-repositories --repository-names "paperbench/$img" >/dev/null 2>&1 || \
    aws_ ecr create-repository --repository-name "paperbench/$img" --image-scanning-configuration scanOnPush=false \
      --tags Key=project,Value=paperagent --query repository.repositoryName --output text
done
# 토큰은 명령줄이 아니라 표준 입력으로 넘긴다
aws_ ecr get-login-password | $K3S_SSH "TOKEN=\$(cat); for img in $IMAGES; do
  src=docker.io/paperbench/\$img:$TAG; dst=$REG/paperbench/\$img:$TAG
  sudo k3s ctr -n k8s.io images tag --force \$src \$dst >/dev/null && sudo k3s ctr -n k8s.io images push --user AWS:\$TOKEN \$dst >/dev/null && echo pushed \$img:$TAG
done"

step "5/8 namespace, Secret, ConfigMap"
k apply -f k8s/00-namespace.yaml
# 시험 배포용 값: 운영 비밀(Claude 토큰, RDS, 서비스 토큰)은 넣지 않는다
mkdir -p "$HOME/.paperagent"
if [ ! -f "$HOME/.paperagent/eks-admin.txt" ]; then
  printf 'PaperAgent EKS test admin\nid: admin\npassword: %s\n' "$(openssl rand -hex 12)" > "$HOME/.paperagent/eks-admin.txt"
fi
ADMIN_PASSWORD=$(sed -n 's/^password: //p' "$HOME/.paperagent/eks-admin.txt")
# Windows의 kubectl.exe는 /dev/stdin을 못 읽는다. 나만 읽을 수 있는 임시 파일에 쓰고 바로 지운다
secret_from_env() {   # $1: Secret 이름, 표준 입력: KEY=VALUE 줄
  local f; f=$(mktemp); chmod 600 "$f"; cat > "$f"
  k -n paperbench create secret generic "$1" --from-env-file="$(winpath "$f")" --dry-run=client -o yaml | k apply -f -
  rm -f "$f"
}
printf 'ADMIN_USERNAME=admin\nADMIN_PASSWORD=%s\n' "$ADMIN_PASSWORD" | secret_from_env web-secrets
printf 'LLM_API_KEY=%s\n' "$(openssl rand -hex 16)" | secret_from_env llm-keys
# Job 템플릿: 이미지 주소만 ECR로 바꾼다. __TAG__ 등 나머지 자리표시는 앱(web/k8s.py)이 채운다
JOBS=$(mktemp -d)
for f in k8s/jobs/*.yaml; do
  sed -e "s|image: paperbench/|image: $REG/paperbench/|" -e "s|image: __IMAGE__|image: $REG/__IMAGE__|" \
      -e "s|imagePullPolicy: Never|imagePullPolicy: IfNotPresent|" "$f" > "$JOBS/$(basename "$f")"
done
k -n paperbench create configmap job-templates --from-file="$(winpath "$JOBS")" --dry-run=client -o yaml | k apply -f -
rm -rf "$JOBS"

step "6/8 manifests"
render() {
  sed -e "s|image: paperbench/|image: $REG/paperbench/|" -e "s|imagePullPolicy: Never|imagePullPolicy: IfNotPresent|" \
      -e "s/__TAG__/$TAG/g" -e "s/__S3_BUCKET__//g" -e "s|__PUBLIC_URL__|${PUBLIC_URL:-}|g" -e "s/__GPU_RUN__/0/g" \
      -e "s|__IMAGE_REGISTRY__|$REG|g" "$1"
}
# 저장소: 노드 디스크의 /data(k8s/15-storage-local.yaml). 노드가 1대라서 그 노드에 primary 라벨을 달아 데이터와 Redis를 둔다
k label nodes --all paperagent/primary=true --overwrite >/dev/null
k apply -f - < k8s/15-storage-local.yaml
for f in k8s/10-configmap.yaml k8s/20-redis.yaml k8s/30-judge-worker.yaml k8s/40-web.yaml k8s/41-orchestrator.yaml \
         k8s/45-network.yaml k8s/46-cpu-run-network.yaml k8s/56-web-public.yaml; do
  render "$f" | k apply -f -
done
MOUNT='[{"op":"add","path":"/spec/template/spec/volumes/-","value":{"name":"job-templates","configMap":{"name":"job-templates"}}},
        {"op":"add","path":"/spec/template/spec/containers/0/volumeMounts/-","value":{"name":"job-templates","mountPath":"/app/k8s/jobs","readOnly":true}}]'
for d in web orchestrator; do
  k -n paperbench get deploy "$d" -o jsonpath='{.spec.template.spec.volumes[*].name}' | grep -qw job-templates || \
    k -n paperbench patch deploy "$d" --type json -p "$MOUNT"
done

step "7/8 example papers (/data/papers, /data/synthetic)"
k -n paperbench run data-loader --image=busybox:1.37 --restart=Never --overrides='{"spec":{"containers":[{"name":"data-loader","image":"busybox:1.37","command":["sleep","600"],"volumeMounts":[{"name":"data","mountPath":"/data"}]}],"volumes":[{"name":"data","hostPath":{"path":"/data","type":"DirectoryOrCreate"}}]}}' \
  >/dev/null 2>&1 || true
k -n paperbench wait --for=condition=Ready pod/data-loader --timeout=180s
$K3S_SSH "sudo tar -C /data -czf - papers synthetic" | k -n paperbench exec -i data-loader -- tar -C /data -xzf -
k -n paperbench exec data-loader -- sh -c 'mkdir -p /data/results /data/agent_runs && du -sh /data/papers /data/synthetic'
k -n paperbench delete pod data-loader --wait=false
k -n paperbench rollout restart deploy/web deploy/orchestrator deploy/judge-worker
k -n paperbench rollout status deploy/web --timeout=300s
k -n paperbench rollout status deploy/orchestrator --timeout=300s

step "8/8 address"
for _ in $(seq 1 60); do
  HOST=$(k -n paperbench get svc web-public -o jsonpath='{.status.loadBalancer.ingress[0].hostname}' 2>/dev/null || true)
  [ -n "$HOST" ] && break; sleep 5
done
echo "web: http://$HOST  (DNS가 퍼지는 데 몇 분 걸린다; 관리자 비밀번호는 ~/.paperagent/eks-admin.txt)"
echo "끝나면 꼭 끈다: scripts/eks_down.sh"
