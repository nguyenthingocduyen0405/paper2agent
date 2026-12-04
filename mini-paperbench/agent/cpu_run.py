"""격리된 오프라인 CPU 컨테이너 실행기 (C++/Rust/Java/LLVM, 형식 검증 Lean 4/Coq/Z3).

표준 라이브러리만 사용하므로 agent/requirements.txt 없이 경량 런타임 이미지 안에서 바로 돈다.
출력 형식(status.json, result.json, judged/)은 agent/gpu_run.py와 동일하게 맞춰
web/gpu.py, web/views.py, 실행·결과 검증(exec_judge) 파이프라인과 그대로 연동된다.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

SKIP_DIRS = (".git", "__pycache__", ".venv", "venv", "node_modules", "target", ".lake", "CMakeFiles")
MAX_OUTPUT_FILES = 500


def _file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot(root: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for p in root.rglob("*"):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            if any(part in SKIP_DIRS for part in Path(rel).parts):
                continue
            try:
                snap[rel] = _file_digest(p)
            except OSError:
                pass
    return snap


def _check_manifest(code_dir: Path) -> tuple[bool, str]:
    """선택적 실행 계약 파일(manifest.json)이 있으면 실패한 필수 실험이 없는지 검증한다.

    반환: (ok, reason)
    """
    for rel in ("results/manifest.json", "manifest.json"):
        p = code_dir / rel
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except ValueError as e:
            return False, f"{rel} 형식이 올바른 JSON이 아닙니다: {e}"
        exps = data.get("experiments") if isinstance(data, dict) else None
        if isinstance(exps, list):
            failed = [
                str(x.get("name") or f"#{i + 1}")
                for i, x in enumerate(exps)
                if isinstance(x, dict) and str(x.get("status", "")).lower() in ("failed", "error")
            ]
            if failed:
                return False, f"{rel}에 실패한 실험이 기록되어 있습니다: {', '.join(failed[:5])}"
    return True, ""


def run_cpu_job(
    *,
    run_id: str,
    submission_dir: Path,
    minutes: int,
    profile: str,
    data_dir: Path | None = None,
    command: list[str] | None = None,
) -> int:
    root_data = data_dir or Path("data")
    base = root_data / "agent_runs" / run_id / "gpu"
    code = base / "code"
    judged = base / "judged"
    base.mkdir(parents=True, exist_ok=True)
    for stale in ("cancel", "result.json"):
        try:
            (base / stale).unlink(missing_ok=True)
        except OSError:
            pass

    started_at = time.time()
    status = {
        "state": "preparing",
        "attempt": 1,
        "attempts": [],
        "started_at": started_at,
        "tier": profile,
        "profile": profile,
        "minutes": minutes,
        "quick": False,
        "updated_at": started_at,
    }

    def save_status(**updates) -> None:
        status.update(updates, updated_at=time.time())
        (base / "status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")

    def finish(final: str, message: str, attempt: dict | None, outputs: list[str], judged_ok: bool) -> int:
        res = {
            "final": final,
            "message": message,
            "attempts": [attempt] if attempt else [],
            "changed_files": [],
            "outputs": outputs[:MAX_OUTPUT_FILES],
            "tier": profile,
            "profile": profile,
            "minutes": minutes,
            "quick": status["quick"],
            "finished_at": time.time(),
            "judged_dir": judged.as_posix() if judged_ok else None,
        }
        (base / "result.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        save_status(state="done", attempts=res["attempts"])
        print(f"[cpu-run] done: {final} ({message})", flush=True)
        return 0

    save_status(state="preparing")
    if (base / "cancel").exists():
        return finish("cancelled", "사용자가 실행을 취소했습니다.", None, [], False)

    shutil.rmtree(code, ignore_errors=True)
    shutil.rmtree(judged, ignore_errors=True)
    if not submission_dir.is_dir():
        return finish("error", f"제출물 경로를 찾을 수 없습니다: {submission_dir}", None, [], False)
    shutil.copytree(submission_dir, code, ignore=shutil.ignore_patterns(*SKIP_DIRS))

    script = code / "reproduce.sh"
    if command is None and not script.is_file():
        return finish("error", "reproduce.sh가 없어 실행할 수 없습니다.", None, [], False)

    quick = script.is_file() and ("QUICK" in script.read_text(encoding="utf-8", errors="replace"))
    status["quick"] = quick
    before = _snapshot(code)

    env = os.environ.copy()
    env.update({
        "PAPERAGENT_PROFILE": profile,
        "OFFLINE": "1",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "PIP_NO_INDEX": "1",
    })
    if quick:
        env["QUICK"] = "1"

    cmd = command if command is not None else ["bash", "-e", "-o", "pipefail", "reproduce.sh"]
    t_sub = time.time()
    rec = {
        "n": 1,
        "jpushare_id": None,
        "state": "RUNNING",
        "submitted_at": t_sub,
        "started_at": t_sub,
        "finished_at": None,
        "exit_code": None,
        "time_limit": False,
        "packages": [],
        "unavailable": [],
        "error": None,
        "fix": None,
    }
    save_status(state="running", attempts=[rec])

    log_path = base / "reproduce.log"
    limit_sec = max(1, int(minutes * 60))
    cancelled = False
    timed_out = False

    try:
        with log_path.open("wb") as lf:
            proc = subprocess.Popen(cmd, cwd=code, env=env, stdout=lf, stderr=subprocess.STDOUT)
            while True:
                rc = proc.poll()
                if rc is not None:
                    break
                if (base / "cancel").exists():
                    cancelled = True
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    break
                if time.time() - t_sub >= limit_sec:
                    timed_out = True
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    lf.write(f"\n[paperagent] stopped: time limit ({minutes}m)\n".encode("utf-8"))
                    break
                time.sleep(0.5)
            exit_code = proc.returncode
    except OSError as e:
        rec["state"] = "FAILED_RUNTIME"
        rec["finished_at"] = time.time()
        rec["error"] = str(e)[:400]
        return finish("error", f"실행 프로세스를 시작하지 못했습니다: {e}", rec, [], False)

    rec["finished_at"] = time.time()
    rec["exit_code"] = exit_code
    rec["time_limit"] = timed_out

    with log_path.open("ab") as lf:
        lf.write(f"\n[paperagent] reproduce.sh exit code {exit_code}\n".encode("utf-8"))

    # 새로 생기거나 바뀐 결과 파일을 attempts/1/(웹 보기용)와 judged/(검증용)에 모두 남긴다
    after = _snapshot(code)
    outputs = sorted(rel for rel, dig in after.items() if before.get(rel) != dig)
    attempt_dir = base / "attempts" / "1"
    attempt_files = attempt_dir / "files"
    shutil.rmtree(attempt_dir, ignore_errors=True)
    attempt_files.mkdir(parents=True, exist_ok=True)
    judged.mkdir(parents=True, exist_ok=True)
    shutil.copy2(log_path, attempt_dir / "reproduce.log")
    shutil.copy2(log_path, judged / "reproduce.log")
    (attempt_dir / "exit_code.txt").write_text(f"{exit_code}\n", encoding="utf-8")
    (judged / "exit_code.txt").write_text(f"{exit_code}\n", encoding="utf-8")
    for rel in outputs[:MAX_OUTPUT_FILES]:
        for target_root in (attempt_files, judged):
            dst = target_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(code / rel, dst)
            except OSError:
                pass

    if cancelled:
        rec["state"] = "CANCELLED"
        return finish("cancelled", "사용자가 실행을 취소했습니다.", rec, outputs, True)

    if timed_out:
        rec["state"] = "TIMED_OUT"
        return finish("time_limit", f"{minutes}분 시간 제한에 걸려 실행을 멈췄습니다. 그때까지의 로그와 결과로 검증합니다.", rec, outputs, True)

    if exit_code != 0:
        rec["state"] = "FAILED_RUNTIME"
        rec["error"] = f"종료 코드 {exit_code}(으)로 끝났습니다."
        return finish("failed", f"격리 CPU 실행 중 오류가 발생했습니다(종료 코드 {exit_code}).", rec, outputs, True)

    manifest_ok, manifest_err = _check_manifest(code)
    if not manifest_ok:
        rec["state"] = "FAILED_RUNTIME"
        rec["error"] = manifest_err
        return finish("failed", f"종료 코드는 0이었지만 실행 계약 검증에 실패했습니다: {manifest_err}", rec, outputs, True)

    rec["state"] = "SUCCEEDED"
    return finish("succeeded", f"격리 CPU({profile})에서 끝까지 실행했습니다.", rec, outputs, True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Isolated offline CPU runtime runner for PaperAgent")
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--submission-dir", required=True)
    ap.add_argument("--minutes", type=int, default=15)
    ap.add_argument("--profile", default="cpp-rust-java")
    ap.add_argument("--data-dir", default="data")
    args = ap.parse_args(argv)
    return run_cpu_job(
        run_id=args.run_id,
        submission_dir=Path(args.submission_dir),
        minutes=args.minutes,
        profile=args.profile,
        data_dir=Path(args.data_dir),
    )


if __name__ == "__main__":
    sys.exit(main())
