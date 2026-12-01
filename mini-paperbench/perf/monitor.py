"""성능 시험 동안 서버 자원과 작업 큐를 INTERVAL초마다 CSV로 적는다(서버 호스트에서, kubectl을 쓴다).

적는 것: 노드 CPU·메모리(%), Pod별 CPU(m)·메모리(Mi)(web, judge-worker 합, redis, claude-bridge),
웹 프로세스의 RSS·스레드·열린 파일 수(누수 확인), Redis 메모리·연결 수, 진행 중인 작업(단계별), 쿠버네티스 Job 수,
Pod 재시작 합, 디스크 사용량, (PostgreSQL이면) DB 연결 수.
사용: python3 perf/monitor.py <out.csv> [interval=15]   (멈출 때는 SIGTERM)
"""
import csv
import json
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

NS = "paperbench"
SQLITE = Path("/data/web/paperagent.db")  # 학교 서버(jcloud). AWS는 RDS(PostgreSQL)라 웹 Pod 안에서 읽는다
FIELDS = ["t", "node_cpu_pct", "node_mem_pct", "web_cpu_m", "web_mem_mi", "workers_cpu_m", "workers_mem_mi",
          "redis_cpu_m", "redis_mem_mi", "bridge_mem_mi", "web_rss_mb", "web_threads", "web_fds", "redis_used_mb",
          "redis_clients", "jobs_running", "jobs_waiting", "jobs_judging", "k8s_jobs", "pod_restarts", "disk_used_gb",
          "db_conns"]
_stop = False


def _term(*_):
    global _stop
    _stop = True


def kc(*args: str, timeout: int = 20) -> str:
    try:
        return subprocess.run(["sudo", "kubectl", *args], capture_output=True, text=True, timeout=timeout).stdout
    except subprocess.TimeoutExpired:
        return ""


def pod(app: str) -> str:
    return kc("-n", NS, "get", "pod", "-l", f"app={app}", "--field-selector=status.phase=Running",
              "-o", "jsonpath={.items[0].metadata.name}").strip()


def num(s: str) -> float:
    s = s.strip()
    for suf, mul in (("Mi", 1), ("Gi", 1024), ("Ki", 1 / 1024), ("m", 1), ("%", 1)):
        if s.endswith(suf):
            return float(s[: -len(suf)]) * mul
    try:
        return float(s) * 1000  # 단위 없는 CPU는 코어 수다(밀리코어로 바꾼다)
    except ValueError:
        return float("nan")


JOBS_PY = r"""
import json, os
from sqlalchemy import create_engine, text
e = create_engine(os.environ["DATABASE_URL"])
with e.connect() as c:
    rows = c.execute(text("select stage, count(*) from jobs where status='running' group by stage")).all()
    conns = c.execute(text("select count(*) from pg_stat_activity where datname = current_database()")).scalar()
print(json.dumps({"stages": {s: n for s, n in rows}, "conns": conns}))
"""


def job_stats(web: str) -> tuple[dict, float | str]:
    if SQLITE.exists():
        try:  # 웹이 쓰는 순간(WAL 파일)에는 읽기만 하는 연결도 실패할 수 있다: 이번 표본은 비우고 다음에 다시 읽는다
            with sqlite3.connect(f"file:{SQLITE}?mode=ro", uri=True, timeout=5) as c:
                rows = c.execute("select stage, count(*) from jobs where status='running' group by stage").fetchall()
        except (sqlite3.Error, OSError):
            return {}, ""
        return dict(rows), ""
    out = kc("-n", NS, "exec", web, "--", "python", "-c", JOBS_PY)
    try:
        d = json.loads(out.strip().splitlines()[-1])
        return d["stages"], d["conns"]
    except (ValueError, IndexError, KeyError):
        return {}, ""


def sample() -> dict:
    row: dict = {"t": round(time.time(), 1)}
    nodes = [ln.split() for ln in kc("top", "nodes", "--no-headers").splitlines() if ln.strip()]
    row["node_cpu_pct"] = max((num(n[2]) for n in nodes), default="")
    row["node_mem_pct"] = max((num(n[4]) for n in nodes), default="")
    pods = [ln.split() for ln in kc("-n", NS, "top", "pods", "--no-headers").splitlines() if ln.strip()]
    def agg(prefix: str, col: int) -> float:
        return sum(num(p[col]) for p in pods if p[0].startswith(prefix))
    row.update(web_cpu_m=agg("web-", 1), web_mem_mi=agg("web-", 2), workers_cpu_m=agg("judge-worker-", 1),
               workers_mem_mi=agg("judge-worker-", 2), redis_cpu_m=agg("redis-", 1), redis_mem_mi=agg("redis-", 2),
               bridge_mem_mi=agg("claude-bridge-", 2))
    web = pod("web")
    if web:
        st = kc("-n", NS, "exec", web, "--", "sh", "-c", "grep -E 'VmRSS|Threads' /proc/1/status; ls /proc/1/fd | wc -l")
        lines = st.split()
        try:
            row["web_rss_mb"] = round(int(lines[lines.index("VmRSS:") + 1]) / 1024, 1)
            row["web_threads"] = int(lines[lines.index("Threads:") + 1])
            row["web_fds"] = int(lines[-1])
        except (ValueError, IndexError):
            pass
    redis = pod("redis")
    if redis:
        info = kc("-n", NS, "exec", redis, "-c", "redis", "--", "redis-cli", "INFO")
        kv = dict(ln.strip().split(":", 1) for ln in info.splitlines() if ":" in ln and not ln.startswith("#"))
        if "used_memory" in kv:
            row["redis_used_mb"] = round(int(kv["used_memory"]) / 1e6, 2)
            row["redis_clients"] = int(kv.get("connected_clients", 0))
    stages, conns = job_stats(web) if web else ({}, "")
    row["jobs_running"] = sum(stages.values())
    row["jobs_waiting"] = sum(n for s, n in stages.items() if s in ("queued", "judge_wait", "prepare_wait", "repair_wait"))
    row["jobs_judging"] = sum(n for s, n in stages.items() if s in ("judge", "analyze"))
    row["db_conns"] = conns
    row["k8s_jobs"] = len([ln for ln in kc("-n", NS, "get", "jobs", "--no-headers").splitlines() if ln.strip()])
    restarts = 0
    for ln in kc("-n", NS, "get", "pods", "--no-headers").splitlines():
        parts = ln.split()
        if len(parts) > 3 and parts[2] == "Running" and parts[3].isdigit():
            restarts += int(parts[3])
    row["pod_restarts"] = restarts
    row["disk_used_gb"] = round(shutil.disk_usage("/").used / 1e9, 2)
    return row


def main() -> None:
    out = Path(sys.argv[1])
    interval = float(sys.argv[2]) if len(sys.argv) > 2 else 15.0
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        while not _stop:
            t0 = time.time()
            try:
                w.writerow(sample())
                f.flush()
            except Exception as e:  # 한 번 실패해도 계속 적는다
                print(f"monitor: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            while not _stop and time.time() - t0 < interval:
                time.sleep(0.5)


if __name__ == "__main__":
    main()
