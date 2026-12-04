from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from agent import cpu_run
from web import app as web_app
from web import auth, gpu, k8s, preflight, runtime_profiles, store, usage_limit


def test_runtime_profile_resolution_and_recommendation():
    assert runtime_profiles.resolve(None).id == "pytorch-gpu"
    assert runtime_profiles.resolve("nonexistent").id == "pytorch-gpu"
    assert runtime_profiles.resolve("cpp-rust-java").kind == "cpu"
    assert runtime_profiles.resolve("formal-proof").kind == "cpu"
    assert runtime_profiles.is_valid("formal-proof")
    assert not runtime_profiles.is_valid("arbitrary-image")

    assert runtime_profiles.recommend("Formalized in Lean 4 with mathlib and Z3 SMT solver") == "formal-proof"
    assert runtime_profiles.recommend("LLVM backend compiler pass and CMakeLists.txt build") == "cpp-rust-java"
    assert runtime_profiles.recommend("We train a PyTorch ResNet on CIFAR-10") == "pytorch-gpu"


def test_preflight_item7_full_coverage():
    cases = [
        ("java_jvm", "We optimize Java bytecode in a JVM compiler using Maven and OpenJDK.", "cpp-rust-java"),
        ("cpp_cmake", "Our C++20 library uses CMakeLists.txt and OpenMP parallel loops.", "cpp-rust-java"),
        ("z3_smt", "We encode verification conditions for the Z3 SMT solver in SMT-LIB format.", "formal-proof"),
        ("video_diff", "We propose a text-to-video generation video diffusion model with decord.", "pytorch-gpu"),
    ]
    for name, lead, expected_profile in cases:
        body = f"# Test {name}\n\n{lead}\n" + ("Evaluation details on standard workloads. " * 60)
        res = preflight.analyze_paper(body.encode("utf-8"), f"{name}.md")
        assert res["status"] == "warn", name
        assert any(f["code"] == "non_python_or_custom_cuda" and f["category"] == "environment" for f in res["findings"]), name
        assert res["recommended_profile"] == expected_profile, name


def test_cpu_run_success_manifest_contract_and_failure(tmp_path: Path):
    data_dir = tmp_path / "data"

    # 1) Normal success with generated output file
    sub_ok = tmp_path / "sub_ok"
    sub_ok.mkdir()
    (sub_ok / "reproduce.sh").write_text("#!/usr/bin/env bash\n# QUICK=1\n", encoding="utf-8")
    (sub_ok / "run.py").write_text(
        "from pathlib import Path\n"
        "Path('results').mkdir(exist_ok=True)\n"
        "Path('results/metrics.json').write_text('{\"ok\": true, \"runtime_sec\": 0.12}')\n"
        "print('cpu-run ok')\n",
        encoding="utf-8",
    )
    rc = cpu_run.run_cpu_job(
        run_id="jobok",
        submission_dir=sub_ok,
        minutes=2,
        profile="cpp-rust-java",
        data_dir=data_dir,
        command=[sys.executable, "run.py"],
    )
    assert rc == 0
    res_ok = json.loads((data_dir / "agent_runs" / "jobok" / "gpu" / "result.json").read_text(encoding="utf-8"))
    assert res_ok["final"] == "succeeded"
    assert res_ok["profile"] == "cpp-rust-java"
    assert "results/metrics.json" in res_ok["outputs"]
    assert (data_dir / "agent_runs" / "jobok" / "gpu" / "attempts" / "1" / "files" / "results" / "metrics.json").is_file()
    assert (data_dir / "agent_runs" / "jobok" / "gpu" / "judged" / "reproduce.log").is_file()

    # 2) Fake exit 0 caught by manifest.json contract
    sub_fake = tmp_path / "sub_fake"
    sub_fake.mkdir()
    (sub_fake / "reproduce.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (sub_fake / "run.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "Path('results').mkdir(exist_ok=True)\n"
        "Path('results/manifest.json').write_text(json.dumps({'experiments': [{'name': 'bench1', 'status': 'failed'}]}))\n",
        encoding="utf-8",
    )
    cpu_run.run_cpu_job(
        run_id="jobfake",
        submission_dir=sub_fake,
        minutes=2,
        profile="formal-proof",
        data_dir=data_dir,
        command=[sys.executable, "run.py"],
    )
    res_fake = json.loads((data_dir / "agent_runs" / "jobfake" / "gpu" / "result.json").read_text(encoding="utf-8"))
    assert res_fake["final"] == "failed"
    assert "bench1" in res_fake["message"]

    # 3) Non-zero exit code -> failed
    sub_err = tmp_path / "sub_err"
    sub_err.mkdir()
    (sub_err / "reproduce.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    cpu_run.run_cpu_job(
        run_id="joberr",
        submission_dir=sub_err,
        minutes=2,
        profile="cpp-rust-java",
        data_dir=data_dir,
        command=[sys.executable, "-c", "import sys; sys.exit(2)"],
    )
    res_err = json.loads((data_dir / "agent_runs" / "joberr" / "gpu" / "result.json").read_text(encoding="utf-8"))
    assert res_err["final"] == "failed"
    assert res_err["attempts"][0]["exit_code"] == 2


def test_k8s_cpu_job_template_and_network_policy_yaml():
    root = Path(__file__).resolve().parents[1]
    raw = (root / "k8s" / "jobs" / "cpu-run.yaml").read_text(encoding="utf-8")
    rendered = (
        raw.replace("__NAME__", "cpu-abc-1")
        .replace("__IMAGE__", "paperbench/runtime-cpp-rust-java")
        .replace("__TAG__", "v1")
        .replace("__RUN_ID__", "abc")
        .replace("__ARGS__", json.dumps(["--run-id", "abc"]))
    )
    doc = yaml.safe_load(rendered)
    assert doc["kind"] == "Job"
    pod_spec = doc["spec"]["template"]["spec"]
    assert pod_spec["automountServiceAccountToken"] is False
    assert pod_spec["securityContext"]["runAsNonRoot"] is True
    assert doc["spec"]["template"]["metadata"]["labels"]["paperagent/offline"] == "true"
    c = pod_spec["containers"][0]
    assert c["image"] == "paperbench/runtime-cpp-rust-java:v1"
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert "envFrom" not in c  # no secrets mounted in isolated CPU runner
    vm = c["volumeMounts"][0]
    assert vm["subPath"] == "agent_runs/abc"
    assert vm["mountPath"] == "/app/data/agent_runs/abc"

    np_doc = yaml.safe_load((root / "k8s" / "46-cpu-run-network.yaml").read_text(encoding="utf-8"))
    assert np_doc["kind"] == "NetworkPolicy"
    assert np_doc["spec"]["podSelector"]["matchLabels"] == {"paperagent/offline": "true"}
    assert np_doc["spec"]["policyTypes"] == ["Egress"]
    assert np_doc["spec"]["egress"] == []

    # 45-network.yaml must NOT select paperagent/offline=true pods (NetworkPolicy rules union/OR!)
    np_meta = yaml.safe_load((root / "k8s" / "45-network.yaml").read_text(encoding="utf-8"))
    exprs = np_meta["spec"]["podSelector"]["matchExpressions"]
    assert any(
        e.get("key") == "paperagent/offline" and e.get("operator") == "NotIn" and "true" in (e.get("values") or [])
        for e in exprs
    )


def test_cpu_profile_dispatch_and_new_form_validation(temp_db, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(store, "DATA", tmp_path / "data")
    sub = tmp_path / "data" / "agent_runs" / "jcpu" / "submission"
    sub.mkdir(parents=True)
    (sub / "reproduce.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")

    user = auth.create_user("tester", "test-pass-123", role="user")
    job = {
        "id": "jcpu",
        "title": "LLVM Pass",
        "status": "done",
        "stage": "done",
        "created_at": 1000.0,
        "user_id": user["id"],
        "submission_dir": sub.as_posix(),
        "paper_dir": (tmp_path / "paper").as_posix(),
        "runtime_profile": "cpp-rust-java",
        "events": [],
    }
    store.save(job)
    gpu.request(job, user)
    assert job["gpu"]["profile"] == "cpp-rust-java"
    assert job["gpu"]["kind"] == "cpu"

    created: list[tuple] = []
    monkeypatch.setattr(k8s, "create_job", lambda tpl, name, args, image=None, run_id=None: created.append((tpl, name, args, image, run_id)))

    # Even when GPU slots are full AND Claude quota gate is closed, isolated CPU run starts!
    closed_gate = {**usage_limit.OPEN, "start": False, "reason": "quota full", "until": 9999999999}
    busy = {"gpu": 99, "cpu": 0, "judge": 0, "llm": closed_gate}
    gpu.step(job, busy)
    assert job["gpu"]["status"] == "running"
    assert busy["cpu"] == 1
    assert busy["gpu"] == 99
    assert len(created) == 1
    tpl, name, args, image, run_id = created[0]
    assert tpl == "cpu-run"
    assert name.startswith("cpu-")
    assert image == "paperbench/runtime-cpp-rust-java"
    assert run_id == "jcpu"
    assert "--profile" in args and "cpp-rust-java" in args

    # Web form exposes profile selector and rejects invalid profile with 400
    async def _noop():
        web_app._ready.set()

    monkeypatch.setattr(web_app, "_orchestrate", _noop)
    with TestClient(web_app.app, base_url="http://testserver") as client:
        web_app._ready.set()
        client.post(
            "/login",
            data={"username": "tester", "password": "test-pass-123"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        rn = client.get("/new")
        assert rn.status_code == 200
        assert 'name="runtime_profile"' in rn.text
        assert "cpp-rust-java" in rn.text
        assert "formal-proof" in rn.text

        rbad = client.post(
            "/jobs",
            data={"runtime_profile": "evil-profile"},
            headers={"Origin": "http://testserver"},
        )
        assert rbad.status_code == 400
        assert "지원하지 않는 실행 환경 프로필" in rbad.text


def test_agent_pipeline_supports_non_python_profiles(tmp_path: Path, monkeypatch):
    from agent import pipeline

    for k, v in (("LLM_BASE_URL", "http://127.0.0.1:9/v1"), ("LLM_API_KEY", "x"), ("LLM_MODEL", "m")):
        monkeypatch.setenv(k, v)

    # 1) cpp-rust-java profile allows CMakeLists.txt + src/main.cpp and skips requirements.txt
    a_cpp = pipeline.Agent(tmp_path / "cpp", "LLVM PAPER", None, profile="cpp-rust-java")
    assert "gcc/g++" in a_cpp._prefix()[0]["content"]
    replies_cpp = iter([
        "# analysis",
        '{"files": [{"path": "CMakeLists.txt", "purpose": "cmake build"}, {"path": "src/main.cpp", "purpose": "compiler pass"}]}',
        "```cmake\ncmake_minimum_required(VERSION 3.20)\n```",
        "```cpp\nint main() { return 0; }\n```",
        "```bash\n#!/usr/bin/env bash\nset -euo pipefail\ncmake -B build\n```",
        "```markdown\n# README\n```",
    ])
    monkeypatch.setattr(a_cpp.llm, "chat", lambda step, messages, **kw: next(replies_cpp))
    a_cpp.p1_analyze()
    a_cpp.p2_plan()
    a_cpp.p3_write()
    p4 = a_cpp.p4_check()
    a_cpp.p5_finish()
    assert p4["final_compile_errors"] == []
    assert (a_cpp.sub / "CMakeLists.txt").is_file()
    assert (a_cpp.sub / "src" / "main.cpp").is_file()
    assert (a_cpp.sub / "reproduce.sh").is_file()
    assert not (a_cpp.sub / "requirements.txt").exists()

    # 2) formal-proof profile allows lakefile.lean + src/Main.lean
    a_fm = pipeline.Agent(tmp_path / "fm", "LEAN PAPER", None, profile="formal-proof")
    assert "Lean 4" in a_fm._prefix()[0]["content"]
    replies_fm = iter([
        "# analysis",
        '{"files": [{"path": "lakefile.lean", "purpose": "lake config"}, {"path": "src/Main.lean", "purpose": "proof"}]}',
        "```lean\nimport Lake\n```",
        "```lean\ntheorem t : True := trivial\n```",
        "```bash\n#!/usr/bin/env bash\nset -euo pipefail\nlake build\n```",
        "```markdown\n# README\n```",
    ])
    monkeypatch.setattr(a_fm.llm, "chat", lambda step, messages, **kw: next(replies_fm))
    a_fm.p1_analyze()
    a_fm.p2_plan()
    a_fm.p3_write()
    a_fm.p4_check()
    a_fm.p5_finish()
    assert (a_fm.sub / "lakefile.lean").is_file()
    assert (a_fm.sub / "src" / "Main.lean").is_file()
    assert (a_fm.sub / "reproduce.sh").is_file()


def test_orchestrator_passes_profile_to_agent_run(temp_db, tmp_path: Path, monkeypatch):
    from web import orchestrator

    monkeypatch.setattr(store, "DATA", tmp_path / "data")
    created: list[tuple] = []
    monkeypatch.setattr(k8s, "create_job", lambda tpl, name, args, image=None: created.append((tpl, name, args)))
    job = {
        "id": "jfm1",
        "title": "Lean Proof",
        "status": "running",
        "stage": "queued",
        "created_at": 1000.0,
        "paper_dir": (tmp_path / "paper").as_posix(),
        "submission_dir": (tmp_path / "sub").as_posix(),
        "runtime_profile": "formal-proof",
        "events": [],
    }
    busy = {"prepare": 0, "agent": 0, "judge": 0, "gpu": 0, "cpu": 0, "llm": usage_limit.OPEN}
    orchestrator.step(job, busy)
    assert job["stage"] == "agent"
    assert created and created[0][0] == "agent-run"
    assert "--profile" in created[0][2] and "formal-proof" in created[0][2]


def test_fetch_wheels_keeps_fsspec_and_handles_unwritable_cache(tmp_path: Path, monkeypatch):
    import io
    from agent import gpu_run

    assert gpu_run.is_cuda_protected("torch")
    assert gpu_run.is_cuda_protected("numpy")
    assert not gpu_run.is_cuda_protected("fsspec")

    fake_whl = b"PK\x03\x04fake-fsspec-wheel"
    monkeypatch.setattr(
        gpu_run,
        "resolve",
        lambda lines, log: (
            [
                {"metadata": {"name": "torch"}, "download_info": {"url": "https://example/torch-2.14.1.whl"}},
                {"metadata": {"name": "fsspec"}, "download_info": {"url": "https://example/fsspec-2025.3.0-py3-none-any.whl"}},
            ],
            [],
        ),
    )

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(gpu_run.urllib.request, "urlopen", lambda url, timeout=300: _Resp(fake_whl))

    # Simulate unwritable shared cache_root raising PermissionError on mkdir
    ro_root = tmp_path / "readonly_cache"
    orig_mkdir = Path.mkdir

    def _deny_cache_mkdir(self, *a, **kw):
        if str(self).startswith(str(ro_root)):
            raise PermissionError("simulated cache permission denied")
        return orig_mkdir(self, *a, **kw)

    monkeypatch.setattr(Path, "mkdir", _deny_cache_mkdir)
    out_dir, names, failed = gpu_run.fetch_wheels(["datasets>=2.16"], ro_root, lambda m: None)
    assert failed == []
    assert names == ["fsspec"]  # torch skipped (CUDA protected), fsspec KEPT!
    assert out_dir is not None and (out_dir / "fsspec-2025.3.0-py3-none-any.whl").is_file()


def test_usage_limit_persists_snapshot_across_bridge_restart(monkeypatch):
    import time

    class _FakeRedis:
        def __init__(self):
            self.kv = {}
        def get(self, k):
            return self.kv.get(k)
        def set(self, k, v, ex=None):
            self.kv[k] = v
        def delete(self, *ks):
            for k in ks:
                self.kv.pop(k, None)

    r = _FakeRedis()
    now = time.time()
    high_usage = {
        "status": "allowed_warning",
        "updated_at": now,
        "windows": {
            "five_hour": {"utilization": 0.2, "status": "allowed", "resets_at": now + 3600},
            "seven_day": {"utilization": 0.95, "status": "allowed_warning", "resets_at": now + 86400},
        },
    }
    # 1) Live bridge reports 95% -> gate blocks AND persists snapshot to Redis
    monkeypatch.setattr(usage_limit, "fetch", lambda force=False: high_usage)
    g1 = usage_limit.gate(r)
    assert not g1["start"]
    assert usage_limit.REDIS_USAGE_KEY in r.kv

    # 2) Bridge restarts and temporarily returns None / empty -> gate STILL blocks from Redis snapshot!
    r.delete(usage_limit.LLM_PAUSE_REASON_KEY)
    monkeypatch.setattr(usage_limit, "llm_paused_until", lambda _r: None)
    monkeypatch.setattr(usage_limit, "fetch", lambda force=False: None)
    g2 = usage_limit.gate(r)
    assert not g2["start"]
    assert g2["windows"]["seven_day"]["utilization"] == 0.95

