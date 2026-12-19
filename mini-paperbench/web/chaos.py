"""자동 장애 실험(카오스 실험)과 복구 리포트. 관리자 화면 /admin/chaos.

한 번의 실험:
1. 모의 채점 항목 n개를 부하 시험 run(loadtest-*)으로 넣는다(LLM을 부르지 않는다, web/loadtest.py).
2. 정해 둔 시각마다 judge 워커 Pod 하나를 갑자기 지운다(grace 0, web/k8s.py kill_worker).
   가장 최근에 항목을 가져간 워커를 고른다. 막 시작한 일을 들고 있어야 "다른 워커가 이어받는" 경로를 실제로 시험한다
   (이미 거의 끝낸 워커를 고르면, 지우는 요청과 컨테이너가 실제로 멈추는 사이 1초 안팎에 스스로 끝내 버린다).
3. 2초마다 워커 수와 남은 일을 기록한다.
4. 모든 항목이 끝나면(또는 시간이 다 되면) 리포트를 만든다.

리포트가 답하는 질문:
- 유실: 워커가 죽어도 모든 항목의 결과가 남았는가(유실 0건이 목표).
- 인계 시간: 종료를 요청한 시점부터, 그 워커가 들고 있던 항목을 다른 워커가 이어받아 끝내기까지 몇 초 걸렸는가.
  죽은 워커가 멈추기 직전에 스스로 끝낸 항목은 인계가 아니므로 따로(self_finished) 센다.
- 중복 채점: 같은 항목을 두 번 이상 채점한 횟수(LLM이었다면 그만큼 비용이 더 든다).
- 처리량: 10초마다 끝난 항목 수, 워커 수와 같은 시간축으로.

실행은 웹 Pod 안의 백그라운드 작업(app.py lifespan)이 2초마다 tick()을 부른다. 웹 Pod가 여러 개여도
Redis 잠금으로 한 Pod만 한 번의 tick을 실행한다. 실험 기록은 Redis에 RUN_TTL과 상관없이 KEEP_SEC 동안 남는다.
"""
from __future__ import annotations

import json
import secrets
import time
from typing import Callable

from judge.common import k

from web import loadtest

CURRENT = "pb:chaos:current"
LIST = "pb:chaos:list"
LOCK = "pb:chaos:lock"
KEEP = 20                      # 기록해 두는 실험 수
KEEP_SEC = 7 * 24 * 3600
MAX_SEC = 20 * 60              # 이 시간이 지나면 끝나지 않았어도 멈추고 리포트를 만든다
MAX_KILLS = 5
MAX_SAMPLES = 900              # 2초마다 30분
BUCKET_SEC = 10


def _key(exp_id: str) -> str:
    return f"pb:chaos:exp:{exp_id}"


def load(r, exp_id: str) -> dict | None:
    raw = r.get(_key(exp_id))
    return json.loads(raw) if raw else None


def save(r, exp: dict) -> None:
    r.set(_key(exp["id"]), json.dumps(exp, ensure_ascii=False), ex=KEEP_SEC)


def current(r) -> dict | None:
    exp_id = r.get(CURRENT)
    return load(r, exp_id) if exp_id else None


def recent(r) -> list[dict]:
    out = []
    for exp_id in r.lrange(LIST, 0, KEEP - 1):
        exp = load(r, exp_id)
        if exp:
            out.append({key: exp.get(key) for key in ("id", "status", "n", "started_at", "finished_at", "by")}
                       | {"summary": (exp.get("report") or {}).get("summary")})
    return out


def plan_kills(kills: int, first_sec: float, every_sec: float) -> list[float]:
    """실험 시작부터 몇 초 뒤에 워커를 죽일지."""
    return [round(first_sec + i * every_sec, 1) for i in range(kills)]


def start(r, n: int, kills: int, first_sec: float, every_sec: float, by: str) -> dict:
    if r.get(CURRENT):
        raise ValueError("이미 진행 중인 테스트가 있습니다. 끝나거나 중단한 뒤 다시 시작하세요")
    if not 0 <= kills <= MAX_KILLS:
        raise ValueError(f"워커 장애 횟수는 0에서 {MAX_KILLS} 사이여야 합니다")
    if not (1 <= first_sec <= 600 and 1 <= every_sec <= 600):
        raise ValueError("장애 시점과 간격은 1초에서 600초 사이여야 합니다")
    run = loadtest.start(r, n, by)   # n 범위는 여기서 확인한다
    exp = {
        "id": time.strftime("%m%d-%H%M%S") + "-" + secrets.token_hex(2),
        "run": run, "n": n, "by": by, "status": "running", "started_at": time.time(), "finished_at": None,
        "plan": plan_kills(kills, first_sec, every_sec), "kills": [], "samples": [], "report": None,
    }
    save(r, exp)
    r.set(CURRENT, exp["id"], ex=MAX_SEC + 600)
    r.lpush(LIST, exp["id"])
    r.ltrim(LIST, 0, KEEP - 1)
    loadtest.add_event(r, "chaos", f"장애 복구 테스트 시작 ({n}개, 장애 {kills}번)")
    return exp


def stop(r, by: str) -> dict | None:
    exp = current(r)
    if not exp:
        return None
    r.set(k(exp["run"], "aborted"), f"chaos experiment stopped by {by}", nx=True)
    _finish(r, exp, "stopped")
    return exp


def _remaining(r, run: str) -> int | None:
    total = r.get(k(run, "total"))
    return None if total is None else max(0, int(total) - r.hlen(k(run, "results")))


def _busy_pod(r, run: str) -> str:
    """가장 최근에 항목을 가져갔고 아직 그 항목을 끝내지 않은 워커의 Pod 이름. 없으면 빈 문자열(아무 워커나)."""
    done = set(r.hkeys(k(run, "results")))
    for raw in reversed(r.lrange(k(run, "events"), -200, -1)):
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if ev.get("event") == "start" and ev.get("leaf_id") not in done and ev.get("worker"):
            return _pod_of(ev["worker"])
    return ""


def tick(r, kill_fn: Callable[[str], str], workers_fn: Callable[[], dict], now: float | None = None) -> dict | None:
    """실험을 한 걸음 진행한다: 기록, 예정된 워커 종료, 끝났으면 리포트. 진행 중인 실험이 없으면 None."""
    if not r.set(LOCK, "1", nx=True, ex=5):   # 다른 웹 Pod가 이번 tick을 하고 있다
        return None
    try:
        exp = current(r)
        if not exp or exp.get("status") != "running":
            return exp
        now = time.time() if now is None else now
        elapsed = now - exp["started_at"]
        sample = {"t": round(now, 2), "remaining": _remaining(r, exp["run"])}
        try:
            w = workers_fn()
            sample["ready"], sample["want"] = w.get("ready"), w.get("want")
        except Exception as e:  # 쿠버네티스를 못 읽어도 실험은 계속한다
            sample["error"] = str(e)[:120]
        exp["samples"] = (exp["samples"] + [sample])[-MAX_SAMPLES:]

        done_kills = len(exp["kills"])
        if done_kills < len(exp["plan"]) and elapsed >= exp["plan"][done_kills]:
            try:
                target = _busy_pod(r, exp["run"])
                try:
                    pod = kill_fn(target)
                except LookupError:
                    if not target:
                        raise
                    pod = kill_fn("")        # 그 Pod가 이미 없으면 아무 워커나
                exp["kills"].append({"t": now, "pod": pod})
                loadtest.add_event(r, "kill", f"장애 {done_kills + 1}: 워커 강제 종료")
            except Exception as e:
                exp["kills"].append({"t": now, "pod": None, "error": str(e)[:200]})

        all_killed = len(exp["kills"]) >= len(exp["plan"])
        if (all_killed and sample["remaining"] == 0) or sample["remaining"] is None:
            _finish(r, exp, "finished", now)
        elif elapsed > MAX_SEC:
            r.set(k(exp["run"], "aborted"), "chaos experiment timed out", nx=True)
            _finish(r, exp, "timeout", now)
        else:
            save(r, exp)
        return exp
    finally:
        r.delete(LOCK)


def _finish(r, exp: dict, status: str, now: float | None = None) -> None:
    exp["status"] = status
    exp["finished_at"] = time.time() if now is None else now
    exp["report"] = report(r, exp)
    save(r, exp)
    if r.get(CURRENT) == exp["id"]:
        r.delete(CURRENT)
    loadtest.add_event(r, "chaos", "장애 복구 테스트 완료" if status == "finished" else "장애 복구 테스트 중단")


def _results(r, run: str) -> dict[str, dict]:
    out = {}
    for leaf_id, raw in r.hgetall(k(run, "results")).items():
        try:
            out[leaf_id] = json.loads(raw)
        except ValueError:
            continue
    return out


def _events(r, run: str) -> list[dict]:
    out = []
    for raw in r.lrange(k(run, "events"), 0, -1):
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def _pod_of(consumer: str | None) -> str:
    """워커 이름(<Pod 이름>-<pid>)에서 Pod 이름."""
    return (consumer or "").rsplit("-", 1)[0]


def report(r, exp: dict) -> dict:
    """실험 리포트. Redis의 run 기록(결과, 시작/끝 이벤트)에서 계산한다."""
    run, t0 = exp["run"], exp["started_at"]
    end = exp.get("finished_at") or time.time()
    results, events = _results(r, run), _events(r, run)
    total = exp["n"]
    ok = {lid: res for lid, res in results.items() if "error" not in res}
    errors = len(results) - len(ok)
    lost = total - len(results) if exp.get("status") in ("finished", "timeout") else None   # 멈춘 실험은 셀 수 없다

    starts: dict[str, list[dict]] = {}
    for ev in events:
        if ev.get("event") == "start":
            starts.setdefault(ev["leaf_id"], []).append(ev)
    duplicates = sum(max(0, len(v) - 1) for v in starts.values())

    # 죽은 워커가 들고 있던 항목: 그 Pod에서 시작했지만 그 Pod가 끝내지 못한 항목
    kills = []
    for kill in exp.get("kills", []):
        pod, kt = kill.get("pod"), kill["t"]
        orphans = []
        if pod:
            for lid, evs in starts.items():
                held = [e for e in evs if _pod_of(e.get("worker")) == pod and e["t"] <= kt]
                res = results.get(lid)
                if not held or (res and res.get("finished_at", 0) <= kt):   # 종료 요청 전에 이미 끝난 항목(누가 끝냈든)
                    continue
                by = (_pod_of(res.get("worker")) or None) if res else None
                sec = round(res["finished_at"] - kt, 1) if res and res.get("finished_at") else None
                handover = sec is not None and by is not None and by != pod
                orphans.append({"leaf_id": lid, "by": by, "self_finished": sec is not None and by == pod,
                                "recovery_sec": sec if handover else None, "finished_sec": sec})
        done = [o for o in orphans if o["finished_sec"] is not None]
        handed = [o["recovery_sec"] for o in done if o["recovery_sec"] is not None]   # 끝낸 워커를 모르면 인계로 세지 않는다
        kills.append({"at_sec": round(kt - t0, 1), "pod": pod, "error": kill.get("error"),
                      "orphans": len(orphans), "recovered": len(done),
                      "handed_over": len(handed), "self_finished": sum(o["self_finished"] for o in done),
                      "recovery_max_sec": max(handed) if handed else None,
                      "items": orphans[:20]})

    finished_at = sorted(res["finished_at"] - t0 for res in ok.values() if res.get("finished_at"))
    makespan = round(finished_at[-1], 1) if finished_at else None
    buckets = [0] * (int(max(end - t0, makespan or 0) // BUCKET_SEC) + 1)
    for f in finished_at:
        buckets[min(len(buckets) - 1, int(f // BUCKET_SEC))] += 1
    workers = [{"sec": round(s["t"] - t0, 1), "ready": s.get("ready"), "remaining": s.get("remaining")}
               for s in exp.get("samples", [])]

    all_recov = [kl["recovery_max_sec"] for kl in kills if kl["recovery_max_sec"] is not None]
    unrecovered = sum(kl["orphans"] - kl["recovered"] for kl in kills)
    passed = exp.get("status") == "finished" and lost == 0 and errors == 0 and unrecovered == 0
    return {
        "summary": {
            "total": total, "done": len(ok), "errors": errors, "lost": lost,
            "duplicates": duplicates, "retries": int(r.get(k(run, "retries")) or 0),
            "kills": len([kl for kl in kills if kl["pod"]]),
            "orphans": sum(kl["orphans"] for kl in kills), "unrecovered": unrecovered,
            "handed_over": sum(kl["handed_over"] for kl in kills),
            "self_finished": sum(kl["self_finished"] for kl in kills),
            "recovery_max_sec": max(all_recov) if all_recov else None,
            "makespan_sec": makespan,
            "throughput_per_min": round(len(ok) / makespan * 60, 1) if makespan else None,
            "peak_workers": max((s.get("ready") or 0 for s in exp.get("samples", [])), default=None),
            "passed": passed,
        },
        "kills": kills,
        "bucket_sec": BUCKET_SEC,
        "completions": buckets,
        "workers": workers,
    }
