#!/usr/bin/env bash
# PaperAgent 성능 시험 4종(부하, 스트레스, 스파이크, 지속)을 차례로 돌린다. 서버(쿠버네티스가 도는 호스트)의
# mini-paperbench 폴더에서 실행한다. k6(https://k6.io)가 필요하다. 시나리오는 perf/k6_paperagent.js에 있다.
#
# 시험마다 결과 폴더 <OUT>/<시험>/에 남기는 것:
#   k6.log, summary.json(k6 요약), k6.csv.gz(요청 하나하나), monitor.csv(서버 자원·큐, 15초마다),
#   jobs.json(시험 작업의 시각), times.json(시작, k6 끝, 큐가 빈 시각)
# 시험이 끝나면 시험 작업(모의 채점)을 지운다. 관리자 계정은 .env에서 읽고 화면에 찍지 않는다.
# 사용: perf/run_all.sh <결과 폴더> [load stress spike soak dry ...]
#       SOAK=2h BASE=http://127.0.0.1:30080 perf/run_all.sh ...
# 부하 발생기를 다른 노드에서 돌리려면(AWS: 2번 노드가 CPU를 웹과 나눠 쓰지 않게):
#       K6_NODE=<사설 IP> BASE=https://<공개 주소> perf/run_all.sh ...   (~/.ssh/paperagent_nodes 키로 접속, k6가 없으면 설치)
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=${1:?result folder}
shift
if [ $# -eq 0 ]; then TESTS=(load stress spike soak); else TESTS=("$@"); fi
SOAK=${SOAK:-2h}
BASE=${BASE:-http://127.0.0.1:30080}
K6_NODE=${K6_NODE:-}
K6_VERSION=${K6_VERSION:-v2.4.0}
NODE_SSH=(ssh -i "$HOME/.ssh/paperagent_nodes" -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new "ubuntu@$K6_NODE")
mkdir -p "$OUT"
set +x
# 관리자 계정(k6가 __ENV로 읽는다). 값을 셸 코드로 풀지 않고 그대로 넣는다(특수 문자가 있어도 안전하게)
while IFS='=' read -r key val; do
  val=${val%$'\r'}; val=${val%\"}; val=${val#\"}
  export "$key=$val"
done < <(grep -E '^ADMIN_(USERNAME|PASSWORD)=' .env)

web_pod() { sudo kubectl -n paperbench get pod -l app=web --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}'; }
jobs() {  # jobs <cmd> <start> [timeout]
  # 웹 컨테이너가 시험 중에 다시 시작되면(예: 메모리 한도 초과) exec가 끊긴다. 준비될 때까지 기다렸다가 다시 한다(3번까지)
  local w try
  for try in 1 2 3; do
    sudo kubectl -n paperbench wait pod -l app=web --for=condition=Ready --timeout=300s >/dev/null 2>&1 || true
    w=$(web_pod) || w=""
    if [ -n "$w" ] && sudo kubectl -n paperbench cp perf/jobs_pod.py "$w:/tmp/jobs_pod.py" >/dev/null \
       && sudo kubectl -n paperbench exec "$w" -- sh -c "cd /app && PYTHONPATH=/app python /tmp/jobs_pod.py $*"; then
      return 0
    fi
    echo "[$(date '+%F %T')] jobs $1: attempt $try failed" >> "$OUT/run.log"
    sleep 20
  done
  echo "{\"error\": \"jobs $1 failed 3 times\"}"
}
web_state() {  # 웹 Pod의 재시작 수와 마지막 종료 이유(예: OOMKilled)
  sudo kubectl -n paperbench get pod -l app=web -o jsonpath='{range .items[*]}{.metadata.name} restarts={.status.containerStatuses[0].restartCount} last={.status.containerStatuses[0].lastState.terminated.reason}@{.status.containerStatuses[0].lastState.terminated.finishedAt}{"\n"}{end}' || true
}
MON=""
trap '[ -n "$MON" ] && kill "$MON" 2>/dev/null || true' EXIT

run_k6() {  # run_k6 <test> <result dir>
  local t=$1 d=$2
  if [ -z "$K6_NODE" ]; then
    k6 run -e TEST="$t" -e SOAK="$SOAK" -e BASE="$BASE" --summary-export "$d/summary.json" \
       --out "csv=$d/k6.csv.gz" perf/k6_paperagent.js > "$d/k6.log" 2>&1 || echo "k6 exited with $?" >> "$d/k6.log"
    return
  fi
  "${NODE_SSH[@]}" "mkdir -p /tmp/pa-k6 && rm -f /tmp/pa-k6/*"
  "${NODE_SSH[@]}" "cat > /tmp/pa-k6/k6_paperagent.js" < perf/k6_paperagent.js
  # 계정은 그 노드의 600 파일로 넘기고, k6가 읽은 뒤 바로 지운다
  printf 'export ADMIN_USERNAME=%q\nexport ADMIN_PASSWORD=%q\n' "$ADMIN_USERNAME" "$ADMIN_PASSWORD" \
    | "${NODE_SSH[@]}" "umask 077; cat > /tmp/pa-k6/env"
  "${NODE_SSH[@]}" "cd /tmp/pa-k6 && . ./env && rm -f env && k6 run -e TEST=$t -e SOAK=$SOAK -e BASE=$BASE \
      --summary-export summary.json --out csv=k6.csv.gz k6_paperagent.js" > "$d/k6.log" 2>&1 || echo "k6 exited with $?" >> "$d/k6.log"
  "${NODE_SSH[@]}" "cat /tmp/pa-k6/summary.json" > "$d/summary.json" || true
  "${NODE_SSH[@]}" "cat /tmp/pa-k6/k6.csv.gz" > "$d/k6.csv.gz" || true
  "${NODE_SSH[@]}" "rm -rf /tmp/pa-k6"
}

if [ -n "$K6_NODE" ]; then
  "${NODE_SSH[@]}" "command -v k6 >/dev/null || (cd /tmp && curl -sSL -o k6.tgz https://github.com/grafana/k6/releases/download/$K6_VERSION/k6-$K6_VERSION-linux-amd64.tar.gz \
      && tar xzf k6.tgz && sudo install -m 0755 k6-$K6_VERSION-linux-amd64/k6 /usr/local/bin/k6)"
  echo "load generator: $K6_NODE ($("${NODE_SSH[@]}" "k6 version" | head -1)) → $BASE" | tee -a "$OUT/run.log"
fi

for t in "${TESTS[@]}"; do
  d="$OUT/$t"
  mkdir -p "$d"
  echo "[$(date '+%F %T')] $t: start (web: $(web_state))" | tee -a "$OUT/run.log"
  start=$(date +%s)
  python3 perf/monitor.py "$d/monitor.csv" 15 2>>"$d/monitor.err" &
  MON=$!
  run_k6 "$t" "$d"
  k6_end=$(date +%s)
  echo "[$(date '+%F %T')] $t: k6 done, waiting for the job queue" | tee -a "$OUT/run.log"
  jobs wait "$start" 1800 > "$d/wait.json"
  drained=$(date +%s)
  kill "$MON" 2>/dev/null || true
  wait "$MON" 2>/dev/null || true
  jobs export "$start" > "$d/jobs.json"
  jobs delete "$start" > "$d/delete.json"
  printf '{"test": "%s", "start": %s, "k6_end": %s, "drained": %s, "base": "%s"}\n' "$t" "$start" "$k6_end" "$drained" "$BASE" > "$d/times.json"
  web_state > "$d/web_state.txt"
  echo "[$(date '+%F %T')] $t: done ($(cat "$d/delete.json")) web: $(cat "$d/web_state.txt")" | tee -a "$OUT/run.log"
  sleep 60  # 다음 시험 전에 식힌다
done
echo "[$(date '+%F %T')] all done" | tee -a "$OUT/run.log"
