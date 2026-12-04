from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from agent import gpu_run, pipeline


def test_pipeline_extract_block():
    assert pipeline.extract_block("```python\nprint(1)\n```\n") == "print(1)\n"
    assert pipeline.extract_block("Here:\n```bash\necho hi\n```\nDone") == "echo hi\n"
    assert pipeline.extract_block("plain text") == "plain text\n"


def test_llm_merges_consecutive_user_messages():
    from agent.llm import merge_user_messages

    msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "a"}, {"role": "user", "content": "b"},
            {"role": "assistant", "content": "x"}, {"role": "user", "content": "c"}]
    assert merge_user_messages(msgs) == [{"role": "system", "content": "S"}, {"role": "user", "content": "a\n\nb"},
                                         {"role": "assistant", "content": "x"}, {"role": "user", "content": "c"}]
    assert msgs[1] == {"role": "user", "content": "a"}  # 원래 목록은 바꾸지 않는다


def test_repair_edit_blocks_apply_minimal_changes():
    from agent.repair import EDIT_RE, apply_edits

    src = "import os\n\ndef f(x):\n    return x + 1\n\ndef g(y):\n    return y * 2   \n"
    reply = ("Here:\n```\n<<<<<<< SEARCH\ndef f(x):\n    return x + 1\n=======\ndef f(x):\n    return x + 2\n>>>>>>> REPLACE\n```\n"
             "<<<<<<< SEARCH\ndef g(y):\n    return y * 2\n=======\ndef g(y):\n    return y * 3\n>>>>>>> REPLACE\n"
             "<<<<<<< SEARCH\nimport os\n=======\n>>>>>>> REPLACE\n")
    edits = EDIT_RE.findall(reply)
    assert len(edits) == 3
    # 줄 끝 공백만 다른 SEARCH도 한 곳이면 맞추고, 빈 REPLACE는 지운다
    assert apply_edits(src, edits) == ("\ndef f(x):\n    return x + 2\n\ndef g(y):\n    return y * 3\n", [])
    same, problems = apply_edits(src, [("nothere\n", "x\n"), ("    return", "r"), ("", "z")])
    assert same == src
    assert problems == ["block 1: SEARCH not found", "block 2: SEARCH matches 2 places", "block 3: empty SEARCH"]


def test_repair_falls_back_to_rewrite_when_blocks_do_not_match(tmp_path: Path, monkeypatch):
    from agent import repair

    for k, v in (("LLM_BASE_URL", "http://127.0.0.1:9/v1"), ("LLM_API_KEY", "x"), ("LLM_MODEL", "m")):
        monkeypatch.setenv(k, v)
    agent = pipeline.Agent(tmp_path, "PAPER", None)  # 분석(analysis.md) 없이도 맥락을 만든다
    (agent.sub / "src").mkdir()
    (agent.sub / "src" / "a.py").write_text("x = 1\ny = 2\n")
    replies = iter(["<<<<<<< SEARCH\ny = 2\n=======\ny = 3\n>>>>>>> REPLACE\n",
                    "<<<<<<< SEARCH\nz = 9\n=======\nz = 0\n>>>>>>> REPLACE\n", "```python\nx = 5\n```"])
    monkeypatch.setattr(agent.llm, "chat", lambda step, messages, **kw: next(replies))
    assert repair.edit_file(agent, "src/a.py", "change it") == "patch"
    assert (agent.sub / "src" / "a.py").read_text() == "x = 1\ny = 3\n"
    assert repair.edit_file(agent, "src/a.py", "change it") == "rewrite"
    assert (agent.sub / "src" / "a.py").read_text() == "x = 5\n"


def test_agent_calls_share_one_system_message_with_the_paper(tmp_path: Path, monkeypatch):
    """P1~P5의 모든 호출이 같은 system(지시 + 논문 + addendum)을 쓰고, 바뀌는 부분은 user 하나에 간다(캐시)."""
    from agent.llm import merge_user_messages

    for k, v in (("LLM_BASE_URL", "http://127.0.0.1:9/v1"), ("LLM_API_KEY", "x"), ("LLM_MODEL", "m")):
        monkeypatch.setenv(k, v)
    agent = pipeline.Agent(tmp_path, "PAPER BODY", "ADDENDUM BODY")
    sent: list[list[dict]] = []

    def fake_chat(step, messages, **kw):
        sent.append(merge_user_messages(messages))
        if step == "P2":
            return '{"files": [{"path": "src/model.py", "purpose": "the model"}]}'
        return "```python\nx = 1\n```" if step != "P1" else "# analysis"

    monkeypatch.setattr(agent.llm, "chat", fake_chat)
    agent.p1_analyze()
    agent.p2_plan()
    agent.p3_write()
    agent.p5_finish()
    assert len(sent) == 6
    systems = {m[0]["content"] for m in sent}
    assert len(systems) == 1
    system = systems.pop()
    assert system.startswith(pipeline.SYSTEM) and "PAPER BODY" in system and "ADDENDUM BODY" in system
    for m in sent:
        assert [x["role"] for x in m] == ["system", "user"] and "PAPER BODY" not in m[1]["content"]


def test_gpu_run_split_requirements_and_preinstalled():
    assert gpu_run.is_preinstalled("torch")
    assert gpu_run.is_preinstalled("NVIDIA_cublas_cu12")
    assert not gpu_run.is_preinstalled("scipy")
    # nvidia-ml-py(pynvml)는 CUDA 런타임이 아니라 일반 패키지라 wheel로 가져가야 한다
    assert not gpu_run.is_preinstalled("nvidia-ml-py") and not gpu_run.is_cuda_protected("nvidia_ml_py")
    assert gpu_run.split_requirements("nvidia-ml-py>=11.470\n")[0] == ["nvidia-ml-py>=11.470"]

    req = """
    # comment
    torch>=2.0
    numpy==2.1.0
    scipy>=1.11
    scikit-learn
    -e git+https://example.com/repo.git
    """
    keep, dropped, unsupported = gpu_run.split_requirements(req)
    assert keep == ["scipy>=1.11", "scikit-learn"]
    assert dropped == ["torch>=2.0", "numpy==2.1.0"]
    assert len(unsupported) == 1


def test_gpu_run_pack_and_shorten_log(tmp_path: Path):
    code = tmp_path / "code"
    (code / "src").mkdir(parents=True)
    (code / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    (code / "requirements.txt").write_text("torch\nscipy\n", encoding="utf-8")
    (code / "reproduce.sh").write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    (wheels / "scipy-1.0.whl").write_bytes(b"fake-wheel")

    blob = gpu_run.pack(code, wheels, ["scipy"], run_sec=600)
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        names = set(z.namelist())
        assert "src/main.py" in names
        assert ".paperagent/run.sh" in names
        assert ".paperagent/wheels/scipy-1.0.whl" in names
        assert z.read("requirements.txt").decode() == "scipy\n"
        assert "timeout --signal=INT --kill-after=60 600" in z.read(".paperagent/run.sh").decode()

    long_log = "\n".join(f"line {i}" for i in range(2000))
    short = gpu_run.shorten_log(long_log)
    assert "line 0" in short and "line 1999" in short and "lines omitted" in short


def test_gpu_run_detect_and_pack_offline_datasets(tmp_path: Path):
    code = tmp_path / "code"
    (code / "src").mkdir(parents=True)
    (code / "src" / "data.py").write_text(
        "from torchvision import datasets\nds = datasets.MNIST('./d', download=True)\nc = datasets.CIFAR10('./d')\n",
        encoding="utf-8",
    )
    (code / "requirements.txt").write_text("torch\n", encoding="utf-8")
    (code / "reproduce.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    assert gpu_run.detect_datasets(code) == ["mnist", "cifar10"]

    ds_dir = tmp_path / "ds_mnist"
    (ds_dir / "MNIST" / "raw").mkdir(parents=True)
    (ds_dir / "MNIST" / "raw" / "train-images-idx3-ubyte").write_bytes(b"mnist-bytes")

    blob = gpu_run.pack(code, None, [], run_sec=300, datasets=[("mnist", ds_dir)])
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        names = set(z.namelist())
        assert ".paperagent/py/sitecustomize.py" in names
        assert ".paperagent/datasets/MNIST/raw/train-images-idx3-ubyte" in names
        assert "PAPERAGENT_DATASETS_DIR" in z.read(".paperagent/run.sh").decode()


def test_sitecustomize_wraps_fashion_mnist_subclass(tmp_path: Path, monkeypatch):
    import sys
    import types

    ds_root = tmp_path / "bundled"
    (ds_root / "MNIST" / "raw").mkdir(parents=True)
    (ds_root / "MNIST" / "raw" / "f").write_bytes(b"m")
    (ds_root / "FashionMNIST" / "raw").mkdir(parents=True)
    (ds_root / "FashionMNIST" / "raw" / "f").write_bytes(b"fm")

    class MNIST:
        def __init__(self, root, download=False):
            self.root = root

    class FashionMNIST(MNIST):
        pass

    tv = types.ModuleType("torchvision")
    tv_ds = types.ModuleType("torchvision.datasets")
    tv_ds.MNIST = MNIST
    tv_ds.FashionMNIST = FashionMNIST
    tv.datasets = tv_ds
    monkeypatch.setitem(sys.modules, "torchvision", tv)
    monkeypatch.setitem(sys.modules, "torchvision.datasets", tv_ds)
    monkeypatch.setenv("PAPERAGENT_DATASETS_DIR", str(ds_root))

    ns: dict = {}
    exec(compile(gpu_run.SITE_CUSTOMIZE_PY, "sitecustomize.py", "exec"), ns)

    out_root = tmp_path / "user_data"
    FashionMNIST(str(out_root), download=True)
    assert (out_root / "FashionMNIST" / "raw" / "f").read_bytes() == b"fm"
    assert not (out_root / "MNIST").exists()


def test_gpu_run_cifar100_bundled_and_unbundled_datasets_reported(tmp_path: Path):
    code = tmp_path / "code"
    code.mkdir()
    (code / "train.py").write_text(
        "from torchvision import datasets\n"
        "a = datasets.CIFAR100('./data', download=True)\n"
        "b = datasets.SVHN('./data', download=True)\n"
        "c = datasets.ImageFolder('./imgs')\n"
        "from datasets import load_dataset\n"
        "d = load_dataset('glue', 'sst2')\n", encoding="utf-8")
    assert gpu_run.detect_datasets(code) == ["cifar100"]  # CIFAR100( is not mistaken for CIFAR10(
    assert gpu_run.detect_unbundled_datasets(code) == ["SVHN", "Hugging Face: glue"]
    assert "CIFAR100" in gpu_run.SITE_CUSTOMIZE_PY
    prompt = gpu_run.FIX_SYSTEM.format(minutes=30, datasets=gpu_run.BUNDLED_DATASET_NAMES)
    assert "CIFAR100" in prompt and "not a missing download" in prompt


def test_fix_context_includes_sources_when_failures_were_swallowed(tmp_path: Path):
    """Traceback이 없는 실패(삼킨 오류)에도 고치는 LLM이 소스 파일을 본다."""
    code = tmp_path / "code"
    (code / "src").mkdir(parents=True)
    (code / "src" / "run.py").write_text("def main():\n    try:\n        1/0\n    except Exception:\n        pass\n", encoding="utf-8")
    (code / "reproduce.sh").write_text("python src/run.py\n", encoding="utf-8")
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    (attempt / "reproduce.log").write_text("FAILED: job A\n[paperagent] reproduce.sh exit code 0\n", encoding="utf-8")
    seen = {}

    class FakeLLM:
        def chat(self, step, messages, response_format=None):
            seen["text"] = "\n".join(m["content"] for m in messages)
            return json.dumps({"diagnosis": "x", "fixable": False, "changes": []})

    gpu_run.fix_with_llm(FakeLLM(), code, attempt, 30, "FAILED_RUNTIME", reason="로그에 오류 줄이 1개")
    assert "<FILE:src/run.py>" in seen["text"] and "<FILE:reproduce.sh>" in seen["text"]
    assert "PaperAgent's check of the outputs failed" in seen["text"]
