#!/usr/bin/env bash
# 빈 Ubuntu VM에 k3s를 설치하고 paperbench를 배포한다.
# 여러 번 실행해도 안전하다. 이미 된 단계는 건너뛴다.
#
# 준비: 이 저장소를 VM에 clone하고, mini-paperbench/.env에 LLM_API_KEY를 넣는다.
#       LLM을 Claude 구독(claude-bridge)으로 쓰면 CLAUDE_CODE_OAUTH_TOKEN도 넣는다.
#       웹 로그인과 DB: DATABASE_URL(RDS, scripts/aws_setup.sh가 넣는다), ADMIN_USERNAME, ADMIN_PASSWORD, SERVICE_TOKEN.
#       S3: S3_BUCKET. 이 값들이 없으면 웹은 로컬 SQLite와 디스크만 쓴다(로그인할 관리자도 없다).
#       GPU 실행: JPUSHARE_API_KEY(JPUShare에서 만든 jpk_ 키). 없으면 GPU 실행을 묻지도, 버튼을 보이지도 않는다.
#       고정 공개 주소: PUBLIC_URL. http://로 시작하면(학교 서버 http://<NAT 주소>:<포트>) VM의 80번을 웹으로 연다.
#       https://로 시작하면(AWS Elastic IP, https://<IP>.sslip.io) Caddy가 80/443번을 받고 인증서를 저절로 받는다.
#       노드 여러 대(AWS, scripts/aws_ha.sh): EFS_ID(공유 저장소 Amazon EFS)와 IMAGE_REGISTRY(Amazon ECR 주소).
#         EFS_ID가 있으면 /data와 Caddy 인증서를 EFS에 두고(k8s/15-storage-efs.yaml), 없으면 이 노드의 디스크에 둔다
#         (k8s/15-storage-local.yaml, 데이터를 쓰는 Pod는 이 노드에만 뜬다).
#         IMAGE_REGISTRY가 있으면 이미지를 ECR에 올려 어느 노드든 받아 가게 한다. 노드가 2대 이상이면 반드시 있어야 한다.
# 사용(mini-paperbench 폴더에서, k3s 서버 노드에서): scripts/bootstrap.sh
#
# 단계: 1 스왑 → 2 k3s → 3 이미지 빌드 → 4 /data 준비 → 5 Secret → 6 kubectl apply
set -euo pipefail
cd "$(dirname "$0")/.."

# 이미지 태그 = 커밋 해시 (latest를 쓰지 않는다). 커밋하지 않은 변경을 올릴 때는 TAG=<이름>을 앞에 붙여 구분한다
TAG=${TAG:-$(git rev-parse --short HEAD)}
KUBECTL="sudo k3s kubectl"
step() { echo; echo "=== $* ==="; }
env_value() { grep -E "^$1=" .env 2>/dev/null | head -1 | cut -d= -f2- | tr -d '\r"' || true; }
# ConfigMap의 LLM_BASE_URL이 claude-bridge를 가리키면 브리지도 띄운다
USE_BRIDGE=0
grep -q '^ *LLM_BASE_URL: *"http://claude-bridge' k8s/10-configmap.yaml && USE_BRIDGE=1
EFS_ID=$(env_value EFS_ID)
IMAGE_REGISTRY=$(env_value IMAGE_REGISTRY); IMAGE_REGISTRY=${IMAGE_REGISTRY%/}
AWS_REGION=$(env_value AWS_REGION); AWS_REGION=${AWS_REGION:-us-east-1}

# 1. 스왑: 메모리가 작은 VM에서 빌드·실행이 죽지 않게 2GB를 만든다
step "1/6 swap"
if [ "$(swapon --show | wc -l)" -eq 0 ]; then
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
  sudo mkswap /swapfile && sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
else
  echo "skip: swap already on"
fi

# 2. k3s (traefik은 쓰지 않는다)
step "2/6 k3s"
if ! command -v k3s >/dev/null; then
  curl -sfL https://get.k3s.io | INSTALL_K3S_EXEC="--disable traefik" sh -
else
  echo "skip: k3s installed"
fi
until $KUBECTL get nodes 2>/dev/null | grep -q " Ready"; do echo "waiting for node..."; sleep 5; done

# 2a. 이 노드(k3s 서버)에 paperagent/primary=true 라벨을 단다. 노드 디스크에 남는 것(Redis AOF, 로컬 저장소)은
#     이 라벨이 있는 노드에만 뜬다(k8s/20-redis.yaml, k8s/15-storage-local.yaml).
MY_IP=$(ip route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}')
NODE_NAME=$($KUBECTL get nodes -o wide --no-headers | awk -v ip="$MY_IP" '$6 == ip {print $1}')
NODE_NAME=${NODE_NAME:-$(hostname)}
for other in $($KUBECTL get nodes -l paperagent/primary=true -o name); do
  [ "$other" = "node/$NODE_NAME" ] || $KUBECTL label "$other" paperagent/primary-
done
$KUBECTL label node "$NODE_NAME" paperagent/primary=true --overwrite
# 예전 방식(노드마다 이미지를 직접 넣고 라벨로 표시, 2026-12-10 전)의 흔적을 지운다
$KUBECTL label nodes --all paperagent/bridge-image- >/dev/null 2>&1 || true
NODE_COUNT=$($KUBECTL get nodes --no-headers | wc -l)
if [ "$NODE_COUNT" -gt 1 ] && [ -z "$IMAGE_REGISTRY" ]; then
  echo "ERROR: k3s 노드가 ${NODE_COUNT}대인데 IMAGE_REGISTRY가 없다. 다른 노드에 뜬 Pod가 이미지를 받을 곳이 없다."
  echo "       AWS면 scripts/aws_ha.sh ecr로 ECR 저장소를 만들고 .env에 IMAGE_REGISTRY=<계정>.dkr.ecr.<리전>.amazonaws.com 을 넣는다."
  exit 1
fi
[ -n "$(env_value LLM_NODE)" ] && echo "note: .env의 LLM_NODE는 더 이상 쓰지 않는다(이미지를 ECR에서 받는다). 지워도 된다."

# 2b. AppArmor: Ubuntu 24.04+의 kernel.apparmor_restrict_unprivileged_unconfined=1이면 컨테이너 시작 때 containerd 프로필이
# 'cri-containerd.apparmor.d//&unconfined'로 겹쳐 붙는데, containerd 프로필의 signal 규칙이 이 이름과 맞지 않아 컨테이너 안의
# 프로세스가 자기 자식에게도 신호를 못 보낸다(kill/terminate가 EACCES). 그래서 pip 시간 제한, CPU 실행의 시간 제한과 취소가
# 듣지 않고 Job이 멈췄다('[Errno 13] Permission denied', 2026-12-04 원인 확인). 0으로 두면 컨테이너는 원래 containerd 프로필로
# 그대로 격리된다. 이미 떠 있는 Pod는 다시 시작해야 적용된다.
APPARMOR_CONF='kernel.apparmor_restrict_unprivileged_unconfined = 0'
apply_apparmor_sysctl() {  # $1: 명령 앞에 붙일 원격 실행(비면 이 노드). 내용은 stdin으로 보내 따옴표가 ssh에서 깨지지 않게 한다
  printf '%s\n%s\n' "# PaperAgent: see scripts/bootstrap.sh step 2b" "$APPARMOR_CONF" \
    | $1 sudo tee /etc/sysctl.d/99-paperagent-apparmor.conf >/dev/null \
    && $1 sudo sysctl -q -p /etc/sysctl.d/99-paperagent-apparmor.conf \
    || echo "warn: could not set the AppArmor sysctl ($1)"
}
if [ -e /proc/sys/kernel/apparmor_restrict_unprivileged_unconfined ]; then
  apply_apparmor_sysctl ""
fi

# 2c. 레지스트리(ECR)를 쓰면 이 노드의 kubelet이 ECR에 로그인할 수 있게 한다(다른 노드는 scripts/aws_ha.sh node가 같은 일을 한다)
if [ -n "$IMAGE_REGISTRY" ]; then
  sudo bash scripts/ecr_credential_provider.sh
  until $KUBECTL get nodes 2>/dev/null | grep -q " Ready"; do echo "waiting for k3s..."; sleep 5; done
fi

# 3. 이미지: docker로 빌드해서 이 노드의 k3s(containerd)에 넣는다.
#    IMAGE_REGISTRY가 있으면 레지스트리(ECR)에도 올린다. 다른 노드의 kubelet은 거기서 받는다. 이 노드에는 레지스트리 이름으로도
#    태그를 달아 두어(IfNotPresent) 같은 이미지를 다시 받지 않는다.
step "3/6 images (tag $TAG)"
if ! command -v docker >/dev/null; then
  sudo apt-get update && sudo apt-get install -y docker.io
fi
# 격리 CPU 실행(cpu-run Job)의 런타임 이미지도 같은 태그로 만든다(web/runtime_profiles.py). 처음에는 오래 걸리지만 다음부터는 캐시를 쓴다
IMAGES="judge-worker agent web runtime-cpp-rust-java runtime-formal"
[ "$USE_BRIDGE" = 1 ] && IMAGES="$IMAGES claude-bridge"
CTR="sudo k3s ctr -n k8s.io"
if [ -n "$IMAGE_REGISTRY" ]; then
  # docker push용 로그인: kubelet과 같은 프로그램(ecr-credential-provider)으로 이 노드의 IAM 역할에서 12시간짜리 토큰을 받는다
  printf '{"apiVersion":"credentialprovider.kubelet.k8s.io/v1","kind":"CredentialProviderRequest","image":"%s/paperbench/web"}' "$IMAGE_REGISTRY" \
    | sudo /var/lib/rancher/credentialprovider/bin/ecr-credential-provider \
    | python3 -c 'import json, sys; print(next(iter(json.load(sys.stdin)["auth"].values()))["password"])' \
    | sudo docker login -u AWS --password-stdin "$IMAGE_REGISTRY" >/dev/null
fi
for img in $IMAGES; do
  ref="paperbench/$img:$TAG"
  if $CTR images ls -q | grep -qx "docker.io/$ref"; then
    echo "skip: $ref already in k3s"
  else
    sudo docker build -f "docker/$img.Dockerfile" -t "$ref" .
    sudo docker save "$ref" | $CTR images import -
  fi
  if [ -n "$IMAGE_REGISTRY" ]; then
    remote="$IMAGE_REGISTRY/$ref"
    if ! sudo docker image inspect "$ref" >/dev/null 2>&1; then   # k3s에만 있으면 docker로 꺼내 온다
      $CTR images export - "docker.io/$ref" | sudo docker load -q
    fi
    sudo docker tag "$ref" "$remote"
    sudo docker push -q "$remote" >/dev/null   # 실패하면 여기서 멈춘다(다른 노드가 이 이미지를 받을 수 없다)
    echo "pushed: $remote"
    $CTR images tag --force "docker.io/$ref" "$remote" >/dev/null
  fi
done
# docker login이 남긴 12시간짜리 토큰을 디스크(/root/.docker/config.json)에 두지 않는다
[ -n "$IMAGE_REGISTRY" ] && sudo docker logout "$IMAGE_REGISTRY" >/dev/null

# 4. /data: 논문·JudgeEval·합성 논문을 받아서 /data에 둔다. Pod는 PVC paperagent-data(k8s/15-storage-*.yaml)로 같은 곳을 본다.
#    EFS_ID가 있으면 /data는 EFS의 /data 폴더다(이 노드에도 마운트해 백업과 운영 스크립트가 그대로 /data를 읽는다).
step "4/6 /data"
if [ -n "$EFS_ID" ]; then
  EFS_DNS="$EFS_ID.efs.$AWS_REGION.amazonaws.com"
  NFS_OPTS="nfsvers=4.1,rsize=1048576,wsize=1048576,hard,timeo=600,retrans=2,noresvport,lookupcache=positive"   # AWS 권장 값 + 다른 노드가 만든 파일을 바로 본다
  command -v mount.nfs4 >/dev/null || { sudo apt-get update && sudo apt-get install -y nfs-common; }
  if ! mountpoint -q /data; then
    if [ -n "$(sudo ls -A /data 2>/dev/null)" ]; then
      echo "ERROR: /data에 이 노드 디스크의 파일이 있다. EFS로 옮긴 뒤 다시 실행한다(k8s/README.md의 'EFS로 옮기기')."
      exit 1
    fi
    sudo mkdir -p /data /mnt/paperagent-efs
    sudo mount -t nfs4 -o "$NFS_OPTS" "$EFS_DNS:/" /mnt/paperagent-efs   # EFS 안에 /data, /caddy 폴더를 만든다
    sudo mkdir -p /mnt/paperagent-efs/data /mnt/paperagent-efs/caddy
    sudo umount /mnt/paperagent-efs
    grep -q " /data nfs4 " /etc/fstab || echo "$EFS_DNS:/data /data nfs4 $NFS_OPTS,_netdev 0 0" | sudo tee -a /etc/fstab >/dev/null
    sudo mount /data
  fi
  echo "/data = $(findmnt -n -o SOURCE /data)"
fi
if [ ! -f /data/papers/semantic-self-consistency/paper.md ] || [ ! -d /data/synthetic ]; then
  sudo apt-get install -y git-lfs python3 rsync
  scripts/fetch_data.sh
  python3 scripts/import_synthetic.py datasets/synthetic_*.zip
  sudo mkdir -p /data/results
  sudo rsync -a data/ /data/
else
  echo "skip: /data ready"
fi
sudo mkdir -p /data/results /data/agent_runs

# 5. Secret: .env에서 LLM_API_KEY 한 줄만 가져온다. 파일로 저장하지 않는다.
step "5/6 secret llm-keys"
$KUBECTL apply -f k8s/00-namespace.yaml
if [ ! -f .env ] || ! grep -q '^LLM_API_KEY=.\+' .env; then
  echo "ERROR: put LLM_API_KEY=... in mini-paperbench/.env first"; exit 1
fi
grep '^LLM_API_KEY=' .env | $KUBECTL -n paperbench create secret generic llm-keys \
  --from-env-file=/dev/stdin --dry-run=client -o yaml | $KUBECTL apply -f -
if [ "$USE_BRIDGE" = 1 ]; then
  if ! grep -q '^CLAUDE_CODE_OAUTH_TOKEN=.\+' .env; then
    echo "ERROR: put CLAUDE_CODE_OAUTH_TOKEN=... (claude setup-token) in mini-paperbench/.env first"; exit 1
  fi
  grep '^CLAUDE_CODE_OAUTH_TOKEN=' .env | $KUBECTL -n paperbench create secret generic claude-token \
    --from-env-file=/dev/stdin --dry-run=client -o yaml | $KUBECTL apply -f -
fi
# 웹: DB 주소, 첫 관리자, 서비스 토큰. 값은 Secret에만 두고 화면에 찍지 않는다
WEB_KEYS='^(DATABASE_URL|ADMIN_USERNAME|ADMIN_PASSWORD|SERVICE_TOKEN)=.'
if grep -Eq "$WEB_KEYS" .env; then
  grep -E "$WEB_KEYS" .env | $KUBECTL -n paperbench create secret generic web-secrets \
    --from-env-file=/dev/stdin --dry-run=client -o yaml | $KUBECTL apply -f -
fi
S3_BUCKET=$(grep -E '^S3_BUCKET=' .env | head -1 | cut -d= -f2- | tr -d '\r"' || true)
PUBLIC_URL=$(grep -E '^PUBLIC_URL=' .env | head -1 | cut -d= -f2- | tr -d '\r"' || true)
PUBLIC_HOST=""   # https 주소일 때만: Caddy가 인증서를 받을 이름
case "$PUBLIC_URL" in https://*) PUBLIC_HOST=${PUBLIC_URL#https://}; PUBLIC_HOST=${PUBLIC_HOST%%/*} ;; esac
GPU_RUN=0
grep -q '^JPUSHARE_API_KEY=.\+' .env && GPU_RUN=1
# GPU 실행(JPUShare): API 키는 gpu-run Job에만 들어간다(k8s/jobs/gpu-run.yaml)
if grep -q '^JPUSHARE_API_KEY=.\+' .env; then
  grep '^JPUSHARE_API_KEY=' .env | $KUBECTL -n paperbench create secret generic jpushare \
    --from-env-file=/dev/stdin --dry-run=client -o yaml | $KUBECTL apply -f -
fi

# 6. 상시 실행되는 것들: ConfigMap, Redis, (claude-bridge), judge 워커, 웹
step "6/6 apply"
# 저장소 먼저: 모든 Pod가 PVC paperagent-data(와 Caddy는 paperagent-caddy)를 쓴다.
# PV의 저장 방식(디스크 ↔ EFS)은 바꿀 수 없으므로, 지금 것과 다르면 멈추고 옮기는 방법을 알려 준다.
if [ -n "$EFS_ID" ]; then
  STORAGE=k8s/15-storage-efs.yaml; WANT_DRIVER=efs.csi.aws.com
  $KUBECTL apply -f k8s/addons/efs-csi-driver-v4.0.0.yaml
  $KUBECTL -n kube-system rollout status daemonset/efs-csi-node --timeout=300s
else
  STORAGE=k8s/15-storage-local.yaml; WANT_DRIVER=""
fi
for pv in paperagent-data paperagent-caddy; do
  if $KUBECTL get pv "$pv" >/dev/null 2>&1; then
    HAVE_DRIVER=$($KUBECTL get pv "$pv" -o jsonpath='{.spec.csi.driver}')
    if [ "$HAVE_DRIVER" != "$WANT_DRIVER" ]; then
      echo "ERROR: PV $pv의 저장 방식이 다르다(지금 '${HAVE_DRIVER:-hostPath}', 바라는 것 '${WANT_DRIVER:-hostPath}')."
      echo "       데이터를 옮긴 뒤 이 볼륨을 쓰는 Pod를 내리고 PVC와 PV를 지운 다음 다시 실행한다(k8s/README.md의 'EFS로 옮기기')."
      exit 1
    fi
  fi
done
sed -e "s/__EFS_ID__/$EFS_ID/g" "$STORAGE" | $KUBECTL apply -f -
# 노드가 2대 이상이면: 노드가 내려갔다 돌아온 뒤 한쪽에 몰린 웹, Caddy, judge 워커를 5분마다 다시 나눈다
if [ "$NODE_COUNT" -gt 1 ]; then
  $KUBECTL apply -f k8s/addons/descheduler-v0.37.0.yaml
fi
MANIFESTS="k8s/10-configmap.yaml k8s/20-redis.yaml"
[ "$USE_BRIDGE" = 1 ] && MANIFESTS="$MANIFESTS k8s/25-claude-bridge.yaml"
# 임시 공개 주소(Cloudflare quick tunnel)는 .env에 PUBLIC_TUNNEL=1이 있을 때만 연다
grep -q '^PUBLIC_TUNNEL=1' .env 2>/dev/null && MANIFESTS="$MANIFESTS k8s/55-cloudflared.yaml"
# 고정 공개 주소: https면 Caddy(80/443), http면 80번만. 둘 다 VM의 80번을 쓰므로 안 쓰는 쪽은 지운다
if [ -n "$PUBLIC_HOST" ]; then
  MANIFESTS="$MANIFESTS k8s/57-caddy.yaml"
  $KUBECTL -n paperbench delete service web-public --ignore-not-found
else
  [ -n "$PUBLIC_URL" ] && MANIFESTS="$MANIFESTS k8s/56-web-public.yaml"
  $KUBECTL -n paperbench delete deployment/caddy service/caddy configmap/caddy --ignore-not-found
fi
# 레지스트리를 쓰면 상시 Pod의 이미지도 거기서 받는다(Job은 web/k8s.py가 IMAGE_REGISTRY로 같은 일을 한다)
REG_SED=()
[ -n "$IMAGE_REGISTRY" ] && REG_SED=(-e "s|image: paperbench/|image: $IMAGE_REGISTRY/paperbench/|" -e "s|imagePullPolicy: Never|imagePullPolicy: IfNotPresent|")
for f in $MANIFESTS k8s/30-judge-worker.yaml k8s/40-web.yaml k8s/41-orchestrator.yaml k8s/45-network.yaml k8s/46-cpu-run-network.yaml; do
  sed -e "s/__TAG__/$TAG/g" -e "s/__S3_BUCKET__/${S3_BUCKET:-}/g" -e "s|__PUBLIC_URL__|${PUBLIC_URL:-}|g" -e "s|__PUBLIC_HOST__|${PUBLIC_HOST}|g" \
      -e "s/__GPU_RUN__/$GPU_RUN/g" -e "s|__IMAGE_REGISTRY__|$IMAGE_REGISTRY|g" "${REG_SED[@]}" "$f" | $KUBECTL apply -f -
done
$KUBECTL -n paperbench rollout restart deployment/web deployment/orchestrator   # Secret web-secrets가 바뀌었을 수 있다
if [ "$USE_BRIDGE" = 1 ]; then
  # Secret이 바뀌어도 Pod는 그대로라서, 다시 띄워 새 토큰을 읽게 한다
  $KUBECTL -n paperbench rollout restart deployment/claude-bridge
  $KUBECTL -n paperbench rollout status deployment/claude-bridge --timeout=180s
fi
$KUBECTL -n paperbench rollout status deployment/redis --timeout=120s
$KUBECTL -n paperbench rollout status deployment/judge-worker --timeout=120s
$KUBECTL -n paperbench rollout status deployment/web --timeout=120s
$KUBECTL -n paperbench rollout status deployment/orchestrator --timeout=120s
if [ -n "$PUBLIC_HOST" ]; then
  # Caddyfile(ConfigMap)이 바뀌어도 Pod는 예전 설정으로 돈다. 다시 띄워 읽게 한다(인증서는 PVC paperagent-caddy에 남아 있다)
  $KUBECTL -n paperbench rollout restart deployment/caddy
  $KUBECTL -n paperbench rollout status deployment/caddy --timeout=120s || true
fi
# 백업(AWS 배포만: S3_BUCKET이 있을 때). 설치는 다시 해도 되고, 실패해도 배포는 계속한다(scripts/install_backup.sh)
if [ -n "${S3_BUCKET:-}" ]; then
  sudo bash scripts/install_backup.sh || echo "warning: backup install failed; run sudo scripts/install_backup.sh by hand"
fi
$KUBECTL -n paperbench get pods
echo
if grep -q '^PUBLIC_TUNNEL=1' .env 2>/dev/null; then
  $KUBECTL -n paperbench rollout status deployment/cloudflared --timeout=120s || true
  URL=""
  for _ in $(seq 1 20); do
    URL=$($KUBECTL -n paperbench logs deployment/cloudflared 2>/dev/null | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1)
    [ -n "$URL" ] && break
    sleep 3
  done
  echo "외부 공개 주소(이번 세션 동안): ${URL:-아직 없음. 웹의 /admin/system에서 확인}"
fi
[ -n "$PUBLIC_URL" ] && echo "고정 공개 주소: $PUBLIC_URL"
echo "done. next: scripts/k8s_run.sh judge <run> <작업 수>   (자세한 사용법은 k8s/README.md)"
echo "웹 화면: 내 컴퓨터에서 ssh -i <키> -L 8080:localhost:30080 ubuntu@<이 VM 주소> 를 실행하고 http://localhost:8080 을 연다"
