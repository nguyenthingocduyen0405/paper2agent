#!/usr/bin/env bash
# k3s 노드가 Amazon ECR에서 이미지를 받을 수 있게 kubelet image credential provider(ecr-credential-provider)를 설치한다.
# ECR 로그인 토큰은 12시간이면 끝나므로 비밀번호를 파일(registries.yaml)에 박아 두지 않는다. kubelet이 이미지를 받을 때마다
# 이 프로그램을 불러, 노드의 IAM 역할(EC2 instance profile, 메타데이터 서비스)로 새 토큰을 받는다.
# k3s는 아래 기본 경로(/var/lib/rancher/credentialprovider)에 파일이 있으면 kubelet에 넘긴다(k3s agent --help 참고).
#
# 사용(노드마다 root로): sudo scripts/ecr_credential_provider.sh
#   바뀐 것이 있으면 그 노드의 k3s(서버) 또는 k3s-agent를 다시 시작한다. 떠 있는 컨테이너는 그대로 돈다.
#   bootstrap.sh(첫 노드)와 scripts/aws_ha.sh node(새 노드)가 부른다.
set -euo pipefail
VERSION=${ECR_PROVIDER_VERSION:-v1.37.1}   # kubernetes/cloud-provider-aws 릴리스. k3s(v1.37)와 같은 마이너 버전
DIR=/var/lib/rancher/credentialprovider
BIN=$DIR/bin/ecr-credential-provider
CONF=$DIR/config.yaml
URL=https://artifacts.k8s.io/binaries/cloud-provider-aws/$VERSION/linux/amd64/ecr-credential-provider-linux-amd64
changed=0

mkdir -p "$DIR/bin"
if [ ! -x "$BIN" ] || [ "$(cat "$DIR/bin/.version" 2>/dev/null)" != "$VERSION" ]; then
  tmp=$(mktemp -d)
  curl -fsSL -o "$tmp/bin" "$URL"
  want_sum=$(curl -fsSL "$URL.sha256" | awk '{print $1}')
  got_sum=$(sha256sum "$tmp/bin" | awk '{print $1}')
  if [ "$want_sum" != "$got_sum" ]; then
    echo "ERROR: ecr-credential-provider checksum mismatch ($got_sum != $want_sum)"; rm -rf "$tmp"; exit 1
  fi
  install -m 755 "$tmp/bin" "$BIN" && rm -rf "$tmp"
  echo "$VERSION" > "$DIR/bin/.version"
  changed=1
fi

want='apiVersion: kubelet.config.k8s.io/v1
kind: CredentialProviderConfig
providers:
  - name: ecr-credential-provider
    matchImages: ["*.dkr.ecr.*.amazonaws.com"]
    defaultCacheDuration: "6h"
    apiVersion: credentialprovider.kubelet.k8s.io/v1'
if [ "$(cat "$CONF" 2>/dev/null)" != "$want" ]; then
  printf '%s\n' "$want" > "$CONF"
  changed=1
fi

if [ "$changed" = 1 ]; then
  for svc in k3s k3s-agent; do
    if systemctl is-active -q "$svc"; then systemctl restart "$svc" && echo "ecr-credential-provider: restarted $svc"; fi
  done
else
  echo "skip: ecr-credential-provider $VERSION already configured"
fi
