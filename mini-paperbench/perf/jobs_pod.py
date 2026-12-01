"""성능 시험이 만든 작업을 웹 Pod 안에서 다룬다(run_all.sh가 복사해 넣고 부른다).

시험 작업 = start(유닉스 초) 이후에 만들어진, 모의 채점(mock)이면서 기존 제출물을 쓰는(skip_agent) 작업.
- wait <start> <timeout>: 시험 작업이 모두 끝날 때까지 기다린다(큐가 비는 데 걸린 시간을 적는다).
- export <start>: 작업마다 상태와 시각(만든 때, 검증 시작, 끝)을 JSON으로 낸다.
- delete <start>: 시험 작업을 지운다(디스크·S3·DB 모두, 관리 화면의 삭제와 같은 함수).
"""
import json
import sys
import time

from web import admin, store


def test_jobs(start: float) -> list[dict]:
    return [j for j in store.list_jobs() if (j.get("created_at") or 0) >= start and j.get("mock") and j.get("skip_agent")]


def main() -> None:
    cmd, start = sys.argv[1], float(sys.argv[2])
    if cmd == "wait":
        timeout = float(sys.argv[3])
        t0 = time.time()
        while time.time() - t0 < timeout:
            running = [j for j in test_jobs(start) if j["status"] == "running"]
            if not running:
                break
            time.sleep(10)
        left = [j["id"] for j in test_jobs(start) if j["status"] == "running"]
        print(json.dumps({"waited_sec": round(time.time() - t0, 1), "still_running": left}))
    elif cmd == "export":
        out = []
        for j in test_jobs(start):
            out.append({k: j.get(k) for k in ("id", "status", "stage", "created_at", "judge_started_at", "judge_finished_at",
                                               "finished_at", "error")} | {"judged": (j.get("score") or {}).get("judged")})
        print(json.dumps(out))
    elif cmd == "delete":
        n, errors = 0, []
        for j in test_jobs(start):
            if j["status"] == "running":
                errors.append(f"{j['id']} still running")
                continue
            err = admin.delete_job(j, "perf-test")
            if err:
                errors.append(f"{j['id']}: {err}")
            else:
                n += 1
        print(json.dumps({"deleted": n, "errors": errors}))


if __name__ == "__main__":
    main()
