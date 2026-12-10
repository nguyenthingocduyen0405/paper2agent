#!/usr/bin/env bash
# AWS 고가용성 구성: 클라우드컴퓨팅 14장(EFS로 서버 파일 공유)과 15장(Elastic Load Balancing)을 PaperAgent k3s에 적용한다.
#
#   인터넷 ─ Elastic IP ─ Network Load Balancer(TCP 80/443, 가용 영역 2곳)
#                              ├─ 노드 1 (k3s 서버, us-east-1a): Caddy, 웹, judge 워커, Job, Redis, 오케스트레이터
#                              └─ 노드 2 (k3s 에이전트, us-east-1b): Caddy, 웹, judge 워커, Job, claude-bridge
#   두 노드 모두 Amazon EFS(/data, Caddy 인증서)를 마운트하고, 이미지는 Amazon ECR에서 받는다. DB는 RDS, 보관은 S3.
#
# 내 PC(Git Bash)에서 AWS CLI로 실행한다. 자격 증명은 Learner Lab의 AWS Details 값(~/.aws/credentials).
# 단계마다 따로 부를 수 있고, 다시 불러도 이미 있는 것은 건너뛴다.
#   scripts/aws_ha.sh ecr      ECR 저장소(paperbench/*)를 만든다. 끝에 .env에 넣을 IMAGE_REGISTRY를 찍는다
#   scripts/aws_ha.sh efs      EFS 파일 시스템, 보안 그룹 paperagent-efs(NFS 2049는 k3s 노드에서만), 노드가 있는 AZ마다 탑재 대상
#                              끝에 .env에 넣을 EFS_ID를 찍는다
#   scripts/aws_ha.sh node     다른 AZ(기본 us-east-1b)에 k3s 에이전트 노드를 만들어 클러스터에 붙인다
#                              (AppArmor sysctl, ECR 로그인 설정, 서버와 같은 k3s 버전). NODE_NAME, NODE_AZ, NODE_ROLE로 바꾼다
#   scripts/aws_ha.sh nlb      Network Load Balancer: 대상 그룹(TCP 80/443, 노드 전부), 리스너, 교차 영역 분산.
#                              노드 1의 Elastic IP를 NLB로 옮겨 공개 주소(https://<IP>.sslip.io)는 그대로 둔다.
#                              옮기는 동안(2~3분) 접속이 끊긴다. 노드 1은 새 공인 IP를 받는다(SSH 주소가 바뀐다)
#   scripts/aws_ha.sh status   지금 상태(노드, EFS, NLB 대상 상태)
# 순서: ecr → efs → .env에 IMAGE_REGISTRY, EFS_ID → (k8s/README.md 'EFS로 옮기기') → node → bootstrap.sh → nlb
#
# 왜 ALB가 아니라 NLB인가: ALB가 HTTPS를 맡으려면 도메인과 ACM 인증서가 있어야 한다. 도메인이 없으므로
# Elastic IP를 붙일 수 있는 NLB(L4)로 TCP를 그대로 넘기고, HTTPS는 노드마다 뜬 Caddy가 공유 인증서(EFS)로 푼다.
# 비용(us-east-1, 2026-12 기준 대략): NLB 약 $0.55/일(랩을 꺼도 나간다), EFS·ECR 몇 GB에 월 $1~2, 노드 t3.large는 켜져 있을 때만.
set -euo pipefail
cd "$(dirname "$0")/.."

if command -v aws >/dev/null; then AWS=${AWS:-aws}; else AWS=${AWS:-"/c/Program Files/Amazon/AWSCLIV2/aws.exe"}; fi
REGION=${REGION:-us-east-1}
KEY=${KEY:-$HOME/paperagent.pem}
PRIMARY_NAME=${PRIMARY_NAME:-paperagent-node1}   # k3s 서버 노드의 Name 태그
NODE_PREFIX=paperagent-node                       # 이 이름으로 시작하는 실행 중 인스턴스 = 클러스터 노드(NLB 대상)
CR=$(printf '\r')
aws_() { MSYS_NO_PATHCONV=1 "$AWS" --region "$REGION" "$@" | tr -d "$CR"; }   # Windows AWS CLI는 CRLF로 찍는다
step() { echo; echo "=== $* ==="; }
ssh_() { local host=$1; shift; ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new "ubuntu@$host" "$@"; }

instance_id() {  # Name 태그 → 실행 중인 인스턴스 ID
  aws_ ec2 describe-instances --filters "Name=tag:Name,Values=$1" "Name=instance-state-name,Values=pending,running" \
    --query "Reservations[0].Instances[0].InstanceId" --output text | sed 's/^None$//'
}
inst() { aws_ ec2 describe-instances --instance-ids "$1" --query "Reservations[0].Instances[0].$2" --output text; }
sg_id() { aws_ ec2 describe-security-groups --filters "Name=group-name,Values=$1" "Name=vpc-id,Values=$VPC" --query "SecurityGroups[0].GroupId" --output text | sed 's/^None$//'; }
default_subnet() { aws_ ec2 describe-subnets --filters "Name=vpc-id,Values=$VPC" "Name=availability-zone,Values=$1" "Name=default-for-az,Values=true" --query "Subnets[0].SubnetId" --output text; }
node_ids() { aws_ ec2 describe-instances --filters "Name=tag:Name,Values=$NODE_PREFIX*" "Name=instance-state-name,Values=running" --query "Reservations[].Instances[].InstanceId" --output text; }

PRIMARY=$(instance_id "$PRIMARY_NAME")
[ -n "$PRIMARY" ] || { echo "ERROR: 실행 중인 $PRIMARY_NAME 이 없다(랩을 켰는지 확인)"; exit 1; }
VPC=$(inst "$PRIMARY" VpcId)
PRIMARY_AZ=$(inst "$PRIMARY" Placement.AvailabilityZone)
ACCOUNT=$(aws_ sts get-caller-identity --query Account --output text)
REGISTRY="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"
primary_host() { inst "$PRIMARY" PublicIpAddress; }

cmd_ecr() {
  step "ECR repositories"
  # 저장소마다 최근 이미지 5개만 남긴다(런타임 이미지가 몇 GB라 쌓이면 저장 요금이 붙는다)
  local policy='{"rules":[{"rulePriority":1,"description":"keep the last 5 images","selection":{"tagStatus":"any","countType":"imageCountMoreThan","countNumber":5},"action":{"type":"expire"}}]}'
  for img in web judge-worker agent claude-bridge runtime-cpp-rust-java runtime-formal; do
    if aws_ ecr describe-repositories --repository-names "paperbench/$img" >/dev/null 2>&1; then
      echo "skip: paperbench/$img"
    else
      aws_ ecr create-repository --repository-name "paperbench/$img" --image-scanning-configuration scanOnPush=false \
        --encryption-configuration encryptionType=AES256 --query repository.repositoryUri --output text
    fi
    aws_ ecr put-lifecycle-policy --repository-name "paperbench/$img" --lifecycle-policy-text "$policy" >/dev/null
  done
  echo "IMAGE_REGISTRY=$REGISTRY   # mini-paperbench/.env에 넣는다"
}

efs_id() { aws_ efs describe-file-systems --query "FileSystems[?Name=='paperagent-data'] | [0].FileSystemId" --output text | sed 's/^None$//'; }

cmd_efs() {
  step "security group paperagent-efs"
  local k3s_sg efs_sg fs
  k3s_sg=$(sg_id paperagent-k3s)
  efs_sg=$(sg_id paperagent-efs)
  if [ -z "$efs_sg" ]; then
    efs_sg=$(aws_ ec2 create-security-group --group-name paperagent-efs --description "PaperAgent EFS: NFS from k3s nodes only" \
      --vpc-id "$VPC" --query GroupId --output text)
  fi
  aws_ ec2 authorize-security-group-ingress --group-id "$efs_sg" --ip-permissions \
    "IpProtocol=tcp,FromPort=2049,ToPort=2049,UserIdGroupPairs=[{GroupId=$k3s_sg,Description=k3s nodes}]" >/dev/null 2>&1 || true
  echo "$efs_sg"

  step "file system paperagent-data"
  fs=$(efs_id)
  if [ -z "$fs" ]; then
    fs=$(aws_ efs create-file-system --creation-token paperagent-data --encrypted --performance-mode generalPurpose \
      --throughput-mode elastic --tags Key=Name,Value=paperagent-data --query FileSystemId --output text)
  fi
  until [ "$(aws_ efs describe-file-systems --file-system-id "$fs" --query 'FileSystems[0].LifeCycleState' --output text)" = available ]; do sleep 3; done
  echo "$fs"

  step "mount targets (노드가 있는 AZ + ${NODE_AZ:-us-east-1b})"
  local azs az subnet
  azs=$( { for id in $(node_ids); do inst "$id" Placement.AvailabilityZone; done; echo "${NODE_AZ:-us-east-1b}"; } | sort -u)
  for az in $azs; do
    if [ "$(aws_ efs describe-mount-targets --file-system-id "$fs" --query "length(MountTargets[?AvailabilityZoneName=='$az'])" --output text)" != 0 ]; then
      echo "skip: $az"; continue
    fi
    subnet=$(default_subnet "$az")
    aws_ efs create-mount-target --file-system-id "$fs" --subnet-id "$subnet" --security-groups "$efs_sg" \
      --query "[AvailabilityZoneName,IpAddress]" --output text
  done
  until [ "$(aws_ efs describe-mount-targets --file-system-id "$fs" --query "length(MountTargets[?LifeCycleState!='available'])" --output text)" = 0 ]; do sleep 5; done
  echo "EFS_ID=$fs   # mini-paperbench/.env에 넣는다"
}

cmd_node() {
  local name=${NODE_NAME:-paperagent-node2b} az=${NODE_AZ:-us-east-1b} role=${NODE_ROLE:-llm} id host private ver server_ip
  step "instance $name ($az)"
  id=$(instance_id "$name")
  if [ -z "$id" ]; then
    local sgs
    sgs="$(sg_id paperagent-k3s) $(sg_id paperagent-ssh) $(sg_id paperagent-web)"   # 클러스터 안 통신, SSH(학교), NLB가 넘기는 80/443
    # shellcheck disable=SC2086
    id=$(aws_ ec2 run-instances --image-id "$(inst "$PRIMARY" ImageId)" --instance-type "${NODE_TYPE:-t3.large}" \
      --key-name "$(inst "$PRIMARY" KeyName)" --subnet-id "$(default_subnet "$az")" --security-group-ids $sgs \
      --iam-instance-profile "Arn=$(inst "$PRIMARY" IamInstanceProfile.Arn)" \
      --metadata-options "HttpTokens=required,HttpPutResponseHopLimit=2,HttpEndpoint=enabled" \
      --block-device-mappings "DeviceName=/dev/sda1,Ebs={VolumeSize=${NODE_DISK_GB:-40},VolumeType=gp3,DeleteOnTermination=true}" \
      --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=$name}]" --query "Instances[0].InstanceId" --output text)
  fi
  aws_ ec2 wait instance-running --instance-ids "$id"
  host=$(inst "$id" PublicIpAddress); private=$(inst "$id" PrivateIpAddress)
  echo "$id $private $host"
  until ssh_ "$host" true 2>/dev/null; do echo "waiting for ssh..."; sleep 5; done

  step "node setup (AppArmor sysctl, ECR credential provider)"
  # bootstrap.sh 2b와 같은 이유: Ubuntu 26.04에서 컨테이너 안 프로세스가 자식에게 신호를 못 보내는 문제를 막는다
  printf '%s\n%s\n' "# PaperAgent: see scripts/bootstrap.sh step 2b" 'kernel.apparmor_restrict_unprivileged_unconfined = 0' \
    | ssh_ "$host" "sudo tee /etc/sysctl.d/99-paperagent-apparmor.conf >/dev/null && sudo sysctl -q -p /etc/sysctl.d/99-paperagent-apparmor.conf"
  ssh_ "$host" "sudo bash -s" < scripts/ecr_credential_provider.sh

  step "join k3s"
  local primary_ssh
  primary_ssh=$(primary_host)
  ver=$(ssh_ "$primary_ssh" "k3s --version | head -1 | awk '{print \$3}'")
  server_ip=$(inst "$PRIMARY" PrivateIpAddress)
  if ssh_ "$host" "systemctl is-active -q k3s-agent"; then
    echo "skip: k3s-agent already running"
  else
    # 토큰은 노드 1에서 읽어 바로 새 노드로 넘긴다(화면과 user-data에 남기지 않는다)
    ssh_ "$primary_ssh" "sudo cat /var/lib/rancher/k3s/server/node-token" \
      | ssh_ "$host" "TOKEN=\$(cat); curl -sfL https://get.k3s.io | sudo env INSTALL_K3S_VERSION='$ver' K3S_URL='https://$server_ip:6443' K3S_TOKEN=\"\$TOKEN\" sh -s - agent"
  fi
  local node
  for _ in $(seq 1 60); do
    node=$(ssh_ "$primary_ssh" "sudo k3s kubectl get nodes -o wide --no-headers" | awk -v ip="$private" '$6 == ip && $2 == "Ready" {print $1}')
    [ -n "$node" ] && break
    sleep 5
  done
  [ -n "$node" ] || { echo "ERROR: $name did not become Ready"; exit 1; }
  [ -n "$role" ] && ssh_ "$primary_ssh" "sudo k3s kubectl label node $node paperagent/role=$role --overwrite"
  ssh_ "$primary_ssh" "sudo k3s kubectl get nodes -o wide"
}

cmd_nlb() {
  local tg80 tg443 lb alloc eip ids subnets maps az
  step "target groups"
  for port in 80 443; do
    if ! aws_ elbv2 describe-target-groups --names "paperagent-tcp$port" >/dev/null 2>&1; then
      aws_ elbv2 create-target-group --name "paperagent-tcp$port" --protocol TCP --port "$port" --vpc-id "$VPC" --target-type instance \
        --health-check-protocol TCP --health-check-interval-seconds 10 --healthy-threshold-count 2 --unhealthy-threshold-count 2 >/dev/null
    fi
  done
  tg80=$(aws_ elbv2 describe-target-groups --names paperagent-tcp80 --query "TargetGroups[0].TargetGroupArn" --output text)
  tg443=$(aws_ elbv2 describe-target-groups --names paperagent-tcp443 --query "TargetGroups[0].TargetGroupArn" --output text)
  ids=$(node_ids)
  for tg in "$tg80" "$tg443"; do
    # 노드가 빠질 때 기존 연결을 30초만 기다린다(기본 300초). 클라이언트 IP는 그대로 넘긴다(로그인 잠금이 IP를 쓴다)
    aws_ elbv2 modify-target-group-attributes --target-group-arn "$tg" \
      --attributes Key=deregistration_delay.timeout_seconds,Value=30 Key=preserve_client_ip.enabled,Value=true >/dev/null
    # shellcheck disable=SC2046
    aws_ elbv2 register-targets --target-group-arn "$tg" --targets $(for id in $ids; do echo "Id=$id"; done)
  done
  echo "targets: $ids"

  step "network load balancer paperagent-nlb"
  lb=$(aws_ elbv2 describe-load-balancers --names paperagent-nlb --query "LoadBalancers[0].LoadBalancerArn" --output text 2>/dev/null | sed 's/^None$//' || true)
  if [ -z "$lb" ]; then
    # 공개 주소는 노드 1의 Elastic IP(.env의 PUBLIC_URL). NLB를 만들 때만 붙일 수 있으므로 노드 1에서 떼어 NLB에 준다
    # 찾는 순서: 노드 1에 붙은 것 → 지난번에 단 태그(paperagent-public, 도중에 실패해 떨어져 있을 때) → EIP_ALLOC
    alloc=$(aws_ ec2 describe-addresses --filters "Name=instance-id,Values=$PRIMARY" --query "Addresses[0].AllocationId" --output text | sed 's/^None$//')
    [ -n "$alloc" ] || alloc=$(aws_ ec2 describe-addresses --filters "Name=tag:Name,Values=paperagent-public" --query "Addresses[0].AllocationId" --output text | sed 's/^None$//')
    alloc=${alloc:-${EIP_ALLOC:-}}
    [ -n "$alloc" ] || { echo "ERROR: 공개 주소로 쓸 Elastic IP를 찾지 못했다. EIP_ALLOC=<eipalloc-...>로 줄 수 있다"; exit 1; }
    eip=$(aws_ ec2 describe-addresses --allocation-ids "$alloc" --query "Addresses[0].PublicIp" --output text)
    aws_ ec2 create-tags --resources "$alloc" --tags Key=Name,Value=paperagent-public
    maps=("SubnetId=$(default_subnet "$PRIMARY_AZ"),AllocationId=$alloc")
    for az in $(for id in $ids; do inst "$id" Placement.AvailabilityZone; done | sort -u); do
      [ "$az" = "$PRIMARY_AZ" ] || maps+=("SubnetId=$(default_subnet "$az")")
    done
    echo "moving Elastic IP $eip from $PRIMARY_NAME to the NLB (site is unreachable until the NLB is active)"
    local assoc
    assoc=$(aws_ ec2 describe-addresses --allocation-ids "$alloc" --query "Addresses[0].AssociationId" --output text | sed 's/^None$//')
    [ -n "$assoc" ] && aws_ ec2 disassociate-address --association-id "$assoc"
    if ! lb=$(aws_ elbv2 create-load-balancer --name paperagent-nlb --type network --scheme internet-facing --ip-address-type ipv4 \
        --subnet-mappings "${maps[@]}" --query "LoadBalancers[0].LoadBalancerArn" --output text) || [ -z "$lb" ]; then
      # 만들지 못했으면 공개 주소가 끊긴 채로 두지 않는다: Elastic IP를 노드 1에 다시 붙인다
      echo "ERROR: NLB를 만들지 못했다. Elastic IP $eip를 $PRIMARY_NAME에 다시 붙인다"
      aws_ ec2 associate-address --allocation-id "$alloc" --instance-id "$PRIMARY" >/dev/null
      exit 1
    fi
  fi
  # NLB는 기본으로 자기 AZ의 대상에만 보낸다. Elastic IP가 붙은 AZ로 들어온 연결도 다른 AZ 노드로 가게 교차 영역 분산을 켠다
  aws_ elbv2 modify-load-balancer-attributes --load-balancer-arn "$lb" --attributes Key=load_balancing.cross_zone.enabled,Value=true >/dev/null
  for port in 80 443; do
    local tg; [ "$port" = 80 ] && tg=$tg80 || tg=$tg443
    if [ "$(aws_ elbv2 describe-listeners --load-balancer-arn "$lb" --query "length(Listeners[?Port==\`$port\`])" --output text)" = 0 ]; then
      aws_ elbv2 create-listener --load-balancer-arn "$lb" --protocol TCP --port "$port" --default-actions "Type=forward,TargetGroupArn=$tg" >/dev/null
    fi
  done
  aws_ elbv2 wait load-balancer-available --load-balancer-arns "$lb"
  echo "NLB active. 노드 1의 새 SSH 주소: $(primary_host)"
  cmd_status
}

cmd_status() {
  step "nodes"
  aws_ ec2 describe-instances --filters "Name=tag:Name,Values=$NODE_PREFIX*" "Name=instance-state-name,Values=pending,running,stopping,stopped" \
    --query "Reservations[].Instances[].[Tags[?Key=='Name']|[0].Value,InstanceId,State.Name,Placement.AvailabilityZone,PrivateIpAddress,PublicIpAddress]" --output text
  step "EFS"
  local fs; fs=$(efs_id)
  if [ -n "$fs" ]; then
    aws_ efs describe-mount-targets --file-system-id "$fs" --query "MountTargets[].[FileSystemId,AvailabilityZoneName,IpAddress,LifeCycleState]" --output text
  else echo "(none)"; fi
  step "NLB"
  aws_ elbv2 describe-load-balancers --names paperagent-nlb --query "LoadBalancers[0].[State.Code,DNSName,join(',',AvailabilityZones[].join(':',[ZoneName,LoadBalancerAddresses[0].IpAddress || '-']))]" --output text 2>/dev/null || echo "(none)"
  for port in 80 443; do
    local tg
    tg=$(aws_ elbv2 describe-target-groups --names "paperagent-tcp$port" --query "TargetGroups[0].TargetGroupArn" --output text 2>/dev/null) || continue
    aws_ elbv2 describe-target-health --target-group-arn "$tg" --query "TargetHealthDescriptions[].[\`$port\`,Target.Id,TargetHealth.State,TargetHealth.Reason]" --output text
  done
}

case "${1:-}" in
  ecr) cmd_ecr ;;
  efs) cmd_efs ;;
  node) cmd_node ;;
  nlb) cmd_nlb ;;
  status) cmd_status ;;
  *) sed -n '2,25p' "$0"; exit 1 ;;
esac
