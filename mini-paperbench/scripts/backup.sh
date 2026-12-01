#!/usr/bin/env bash
# PaperAgent 백업(AWS EC2에서 root로, systemd paperagent-backup.timer가 부른다). 설치: scripts/install_backup.sh
#
# 담는 것: DB(RDS Postgres, pg_dump), 서비스 데이터(/data의 web, agent_runs, results, rubric_compare, paperbench, synthetic),
#          .env(비밀 값, 백업은 암호화된다), 지금 코드 전체(git bundle: GitHub에 아직 없는 커밋도 담긴다).
# 빼는 것: GPU 실행용 wheel·데이터셋 캐시(다시 받을 수 있다), 실험 폴더(exp_*).
# 어디에: restic 저장소 두 곳. EC2 디스크(/var/backups/paperagent/restic, 다른 컴퓨터가 SSH로 가져가 AWS 밖에 둔다)와
#         S3(s3:…/backups/restic, EC2를 잃어도 남는다). 둘 다 같은 암호로 암호화되고, 같은 보관 규칙(일 7, 주 4, 월 3)을 쓴다.
# 언제: EC2는 Learner Lab 세션 동안만 켜져 있다. 그래서 켜진 뒤와 그 뒤 몇 시간마다 부르고, 마지막 성공이 MIN_AGE_H시간 안이면
#       건너뛴다(--force는 바로 한다).
# 확인: 매번 restic check, 그리고 방금 만든 스냅숏에서 DB 덤프를 꺼내 pg_restore --list로 읽히는지 본다.
# 결과: /data/web/backup_status.json (관리 화면이 보여 준다), journalctl -u paperagent-backup
#
# 되살리기(EC2에서 root로. 저장소는 S3 것이나 EC2 디스크 것, 또는 밖에 가져간 사본. 암호 파일이 있어야 한다):
#   source /etc/paperagent-backup.env; export RESTIC_PASSWORD_FILE AWS_DEFAULT_REGION RESTIC_CACHE_DIR
#   restic -r "$S3_REPO" snapshots                       # 스냅숏 목록
#   restic -r "$S3_REPO" restore latest --target /tmp/r  # /tmp/r/var/backups/paperagent/stage/{db.dump,env,code.bundle}, /tmp/r/data/...
#   DB: pg_restore --clean --if-exists --no-owner -d <DATABASE_URL의 DB> db.dump   (같은 메이저 버전, 예: docker postgres:18-alpine)
#   데이터: /tmp/r/data/<폴더>를 /data/<폴더>로 되돌린다.  코드: git clone code.bundle paper2agent, 설정: env → mini-paperbench/.env
#   EC2를 새로 만들면: 코드와 .env를 되살린 뒤 scripts/bootstrap.sh, 그다음 DB와 /data를 되돌린다.
set -euo pipefail
umask 077

ENV_FILE=/etc/paperagent-backup.env
# shellcheck disable=SC1090
source "$ENV_FILE"   # SRC, DATA, LOCAL_REPO, S3_REPO, RESTIC_PASSWORD_FILE, AWS_DEFAULT_REGION, RESTIC_CACHE_DIR, MIN_AGE_H, PG_IMAGE
export RESTIC_PASSWORD_FILE AWS_DEFAULT_REGION RESTIC_CACHE_DIR   # S3 키는 EC2 인스턴스 프로파일(LabInstanceProfile)에서 restic이 가져온다
STATUS="$DATA/web/backup_status.json"
STAGE=/var/backups/paperagent/stage
FORCE=${1:-}

status() {  # status <ok|error> <message> [snapshot]
  python3 - "$STATUS" "$1" "$2" "${3:-}" "$S3_REPO" <<'PY'
import json, sys, time
path, state, msg, snap, s3 = sys.argv[1:]
try:
    old = json.load(open(path))
except Exception:
    old = {}
now = time.time()
new = dict(old, last_try=now, repo_local=True, repo_s3=s3.split(":", 1)[-1])
if state == "ok":
    new.update(last_ok=now, snapshot=snap, error=None, summary=msg)
else:
    new.update(error=msg[-500:])
tmp = path + ".tmp"
json.dump(new, open(tmp, "w"), ensure_ascii=False)
import os; os.replace(tmp, path); os.chmod(path, 0o644)
PY
}

trap 'status error "backup failed at line $LINENO (see journalctl -u paperagent-backup)"' ERR

if [ "$FORCE" != "--force" ] && [ -f "$STATUS" ]; then
  last=$(python3 -c "import json,sys; print(int(json.load(open(sys.argv[1])).get('last_ok') or 0))" "$STATUS")
  if [ $(( $(date +%s) - last )) -lt $(( MIN_AGE_H * 3600 )) ]; then
    echo "last backup is newer than ${MIN_AGE_H} h; skipping"
    exit 0
  fi
fi

rm -rf "$STAGE" && mkdir -p "$STAGE"

# 1) DB: .env의 DATABASE_URL로 pg_dump(서버와 같은 메이저 버전의 공식 이미지). 비밀번호는 화면·로그에 내지 않는다
DB_URL=$(grep -E '^DATABASE_URL=' "$SRC/.env" | head -1 | cut -d= -f2- | tr -d '\r"')
if [ -n "$DB_URL" ]; then
  eval "$(python3 - "$DB_URL" <<'PY'
import shlex, sys
from urllib.parse import unquote, urlsplit
u = urlsplit(sys.argv[1].replace("postgresql+psycopg://", "postgresql://").replace("postgresql+psycopg2://", "postgresql://"))
for k, v in (("PGHOST", u.hostname), ("PGPORT", str(u.port or 5432)), ("PGUSER", unquote(u.username or "")),
             ("PGPASSWORD", unquote(u.password or "")), ("PGDATABASE", u.path.lstrip("/"))):
    print(f"export {k}={shlex.quote(v or '')}")
PY
)"
  docker run --rm --network host -e PGHOST -e PGPORT -e PGUSER -e PGPASSWORD -e PGDATABASE "$PG_IMAGE" \
    pg_dump --format=custom --no-owner > "$STAGE/db.dump"
  unset PGPASSWORD
fi

# 2) 코드와 설정
git -c safe.directory='*' -C "$SRC/.." bundle create "$STAGE/code.bundle" --all 2>/dev/null
git -c safe.directory='*' -C "$SRC/.." log --oneline -1 > "$STAGE/code_head.txt"
install -m 0600 "$SRC/.env" "$STAGE/env"

# 3) 백업(EC2 디스크 저장소) → S3 저장소로 복사 → 두 곳 모두 보관 규칙 적용
PATHS=("$STAGE")
for d in web agent_runs results rubric_compare paperbench synthetic; do
  [ -e "$DATA/$d" ] && PATHS+=("$DATA/$d")
done
restic -r "$LOCAL_REPO" backup --tag paperagent --exclude "$STATUS" --exclude '*.part' "${PATHS[@]}" --quiet
SNAP=$(restic -r "$LOCAL_REPO" snapshots --tag paperagent --latest 1 --json | python3 -c "import json,sys; print(json.load(sys.stdin)[-1]['short_id'])")
restic -r "$S3_REPO" copy --from-repo "$LOCAL_REPO" --from-password-file "$RESTIC_PASSWORD_FILE" --quiet
for repo in "$LOCAL_REPO" "$S3_REPO"; do
  restic -r "$repo" forget --tag paperagent --keep-daily 7 --keep-weekly 4 --keep-monthly 3 --prune --quiet
done

# 4) 확인: 저장소 구조, 그리고 방금 스냅숏의 DB 덤프를 실제로 읽을 수 있는지
restic -r "$LOCAL_REPO" check --quiet
restic -r "$S3_REPO" check --quiet
if [ -s "$STAGE/db.dump" ]; then
  CHECK=$(mktemp -d)
  restic -r "$S3_REPO" restore latest --tag paperagent --target "$CHECK" --include "$STAGE/db.dump" --quiet
  docker run --rm -v "$CHECK$STAGE:/d:ro" "$PG_IMAGE" pg_restore --list /d/db.dump | grep -c "TABLE DATA" > "$CHECK/tables"
  TABLES=$(cat "$CHECK/tables")
  rm -rf "$CHECK"
  [ "$TABLES" -gt 0 ]
fi

SIZE=$(du -sh "$LOCAL_REPO" | cut -f1)
chgrp -R ubuntu "$(dirname "$LOCAL_REPO")"   # ubuntu 그룹이 읽어 AWS 밖으로 가져갈 수 있게(내용은 암호화돼 있다)
chmod -R g+rX,o-rwx "$(dirname "$LOCAL_REPO")"
rm -rf "$STAGE"
status ok "snapshot $SNAP, DB tables ${TABLES:-0}, local repo $SIZE" "$SNAP"
echo "backup ok: snapshot $SNAP, DB tables ${TABLES:-0}, local repo $SIZE"
