#!/usr/bin/env bash
# AWS EC2에 PaperAgent 백업을 설치한다(다시 돌려도 된다). 무엇을 어디에 담는지는 scripts/backup.sh에 적었다.
# - restic을 설치하고, 암호(/etc/paperagent-backup.pass, 없을 때만 만든다)와 설정(/etc/paperagent-backup.env)을 둔다.
# - EC2 디스크 저장소와 S3 저장소를 처음 한 번 만든다.
# - paperagent-backup.timer: EC2가 켜지고 25분 뒤, 그 뒤 1시간마다 부른다. 하루에 한 번만 실제로 백업한다(MIN_AGE_H).
# 암호를 잃으면 백업을 풀 수 없다. 설치한 뒤 암호를 EC2 밖(관리자 컴퓨터)에도 둔다.
# 사용(EC2, mini-paperbench 폴더에서): sudo scripts/install_backup.sh      바로 한 번: sudo paperagent-backup --force
set -euo pipefail
cd "$(dirname "$0")/.."
SRC=$(pwd)
REGION=${REGION:-us-east-1}
BUCKET=$(grep -E '^S3_BUCKET=' .env | head -1 | cut -d= -f2- | tr -d '\r"' || true)
if [ -z "$BUCKET" ]; then
  echo "S3_BUCKET is not set in .env: backup is only for the AWS deployment"; exit 1
fi
command -v restic >/dev/null || { apt-get install -y restic >/dev/null || { apt-get update -qq && apt-get install -y restic >/dev/null; }; }
PASS=/etc/paperagent-backup.pass
if [ ! -s "$PASS" ]; then
  (umask 077; openssl rand -base64 32 > "$PASS")
fi
chmod 600 "$PASS"
mkdir -p /var/backups/paperagent
cat > /etc/paperagent-backup.env <<CONF
SRC=$SRC
DATA=/data
LOCAL_REPO=/var/backups/paperagent/restic
S3_REPO=s3:s3.$REGION.amazonaws.com/$BUCKET/backups/restic
RESTIC_PASSWORD_FILE=$PASS
AWS_DEFAULT_REGION=$REGION
RESTIC_CACHE_DIR=/var/cache/paperagent-restic
MIN_AGE_H=20
PG_IMAGE=postgres:18-alpine
CONF
chmod 600 /etc/paperagent-backup.env
# shellcheck disable=SC1091
source /etc/paperagent-backup.env
export RESTIC_PASSWORD_FILE AWS_DEFAULT_REGION RESTIC_CACHE_DIR
for repo in "$LOCAL_REPO" "$S3_REPO"; do
  restic -r "$repo" cat config >/dev/null 2>&1 || restic -r "$repo" init --quiet
done
install -m 0755 scripts/backup.sh /usr/local/sbin/paperagent-backup

cat > /etc/systemd/system/paperagent-backup.service <<'UNIT'
[Unit]
Description=PaperAgent backup (DB, data, settings, code) to the EC2 disk and S3
Wants=network-online.target
After=network-online.target docker.service paperagent-rds.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/paperagent-backup
Nice=10
TimeoutStartSec=1800
UNIT
cat > /etc/systemd/system/paperagent-backup.timer <<'UNIT'
[Unit]
Description=PaperAgent backup: 25 min after boot, then hourly (does real work once a day)

[Timer]
OnBootSec=25min
OnUnitActiveSec=1h
RandomizedDelaySec=2min

[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now paperagent-backup.timer >/dev/null
systemctl list-timers --no-pager paperagent-backup.timer | head -3
