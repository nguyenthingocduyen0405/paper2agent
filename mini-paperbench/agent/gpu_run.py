"""GPU 실행: 에이전트가 만든 코드를 학교 공용 GPU(JPUShare)에서 reproduce.sh로 실행하고, 오류가 나면 LLM이 고쳐 다시 실행한다.

사용자가 작업 화면에서 실행을 고르면 웹(web/gpu.py)이 쿠버네티스 Job(k8s/jobs/gpu-run.yaml)으로 띄운다.
  1 준비  제출물을 gpu/code/에 복사한다. requirements.txt에서 JPUShare에 이미 있는 패키지(torch, numpy 등)를 빼고
          나머지를 Python 3.12 linux용 wheel로 받는다. JPUShare 작업 안에서는 인터넷을 쓸 수 없기 때문이다.
  2 실행  코드 + wheel + 실행 스크립트(.paperagent/run.sh)를 ZIP으로 묶어 제출하고 끝날 때까지 기다린다.
  3 수정  오류로 끝나면 로그와 관련 파일을 LLM에게 주고 고친 파일을 받아 다시 실행한다(최대 --max-fixes번).
          시간 제한에 걸렸거나 인터넷이 없어 데이터를 못 받은 경우는 고치지 않는다(실험을 바꾸게 되므로).
  4 정리  마지막 실행의 reproduce.log와 결과 파일을 코드와 함께 gpu/judged/에 모은다. 웹이 이 폴더로 실행·결과 항목을 검증한다.
진행 상황은 gpu/status.json, 결과는 gpu/result.json에 남는다. 웹이 gpu/cancel 파일을 만들면 JPUShare 작업을 취소한다.
API 키(JPUSHARE_API_KEY)는 이 Job에만 들어간다(Secret jpushare).

사용: python -m agent.gpu_run --run-id <작업 id> --submission-dir data/agent_runs/<id>/submission [--minutes 30]
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

from pydantic import BaseModel, Field

from agent.llm import LLM
from agent.run_check import add_missing_requirements, check_outputs

JPU_URL = os.environ.get("JPUSHARE_URL", "https://share.jedutools.io").rstrip("/")
POLL_SEC = 15
# JPUShare 실행 환경에 이미 있는 패키지(2026-11 확인: Python 3.12, torch 2.14.1+cu126, torchvision 0.29.1, numpy 2.5.3)와
# torch·requests가 끌어오는 의존성. 이것들은 wheel을 받지 않는다(같은 이름을 다시 깔면 CUDA용 torch가 바뀔 수 있다).
PREINSTALLED = {
    "torch", "torchvision", "torchaudio", "numpy", "pillow", "pyyaml", "requests", "filelock", "typing-extensions",
    "sympy", "mpmath", "networkx", "jinja2", "markupsafe", "fsspec", "setuptools", "triton", "idna", "urllib3",
    "certifi", "charset-normalizer", "pip", "wheel",
}
# CUDA/핵심 런타임 패키지: 이것만 wheel 다운로드를 건너뛰어 JPUShare의 CUDA torch/numpy를 보호한다.
# fsspec 같은 일반 순수 Python 전이 의존성은 datasets 등의 버전 제약과 충돌할 수 있으므로 해석된 wheel을 함께 챙긴다.
CUDA_PROTECTED = {
    "torch", "torchvision", "torchaudio", "numpy", "triton", "pip", "wheel", "setuptools",
}
CONSTRAINTS = "torch==2.14.1\ntorchvision==0.29.1\nnumpy==2.5.3\n"
MAX_WHEELS_BYTES = 420 * 1024 * 1024        # 코드 ZIP 한도는 500 MiB
MAX_ZIP_BYTES = 470 * 1024 * 1024           # wheel + dataset + code 합계 상한(500 MiB 미만 유지)
MAX_CODE_FILE = 50 * 1024 * 1024
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".ipynb_checkpoints", "wandb"}
TERMINAL = {"SUCCEEDED", "FAILED_RUNTIME", "FAILED_ENV", "FAILED_OOM_CONFIRMED", "FAILED_OOM_SUSPECT", "TIMED_OUT",
            "CANCELLED", "KILLED_BY_ADMIN", "FAILED_SUBMISSION", "UPLOAD_FAILED"}
FIXABLE = {"FAILED_RUNTIME", "FAILED_OOM_CONFIRMED", "FAILED_OOM_SUSPECT"}
LOG_HEAD_LINES, LOG_TAIL_LINES, LOG_MAX_CHARS = 200, 800, 80_000
TEXT_OUTPUT_MAX = 100_000


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# nvidia-로 시작해도 CUDA 런타임 라이브러리가 아닌 일반 패키지. 예전에는 'nvidia-'로 시작하는 이름을 모두 JPUShare에 있다고
# 보고 빼서, pynvml을 주는 nvidia-ml-py가 오프라인 실행 환경에 깔리지 않았다(2026-12-04 GPU 재실행에서 확인).
NOT_CUDA_RUNTIME = {"nvidia-ml-py", "nvidia-ml-py3"}


def _is_cuda_runtime(n: str) -> bool:
    """torch가 끌어오는 CUDA 런타임 wheel(nvidia-cublas-cu12, nvidia-cudnn-cu13, cuda-bindings 등)."""
    return (n.startswith("nvidia-") and n not in NOT_CUDA_RUNTIME) or n.startswith("cuda-")


def is_preinstalled(name: str) -> bool:
    n = norm(name)
    return n in PREINSTALLED or _is_cuda_runtime(n)


def is_cuda_protected(name: str) -> bool:
    n = norm(name)
    return n in CUDA_PROTECTED or _is_cuda_runtime(n)


# ---------------------------------------------------------------- JPUShare API

class JPU:
    def __init__(self, key: str):
        self.key = key

    def _call(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None,
              raw: bool = False, tries: int = 5):
        h = {"Authorization": f"Bearer {self.key}", **(headers or {})}
        for i in range(tries):
            req = urllib.request.Request(JPU_URL + path, data=body, method=method, headers=h)
            try:
                with urllib.request.urlopen(req, timeout=300) as r:
                    data = r.read()
                    return data if raw else json.loads(data or b"null")
            except urllib.error.HTTPError as e:
                text = e.read().decode(errors="replace")[:500]
                if e.code < 500 or i == tries - 1:
                    raise RuntimeError(f"JPUShare {method} {path}: HTTP {e.code} {text}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if i == tries - 1:
                    raise RuntimeError(f"JPUShare {method} {path}: {e}") from None
            time.sleep(min(60, 5 * 2 ** i))

    def submit(self, zip_bytes: bytes, command: str, name: str, description: str, tier: str, timeout_sec: int,
               env: dict) -> str:
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in (("command", command), ("name", name), ("description", description), ("tier", tier),
                     ("timeout_seconds", str(timeout_sec)), ("work_type", "training"), ("result_location", "private"),
                     ("env", json.dumps(env) if env else None)):
            if v is None:
                continue
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"artifact\"; filename=\"code.zip\"\r\n"
                     f"Content-Type: application/zip\r\n\r\n".encode() + zip_bytes + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        d = self._call("POST", "/v1/jobs", b"".join(parts), {"Content-Type": f"multipart/form-data; boundary={boundary}"},
                       tries=2)
        return d["job_id"] if isinstance(d, dict) and "job_id" in d else d["id"]

    def job(self, job_id: str) -> dict:
        return self._call("GET", f"/v1/jobs/{job_id}")

    def cancel(self, job_id: str) -> None:
        self._call("POST", f"/v1/jobs/{job_id}/cancel", b"", tries=2)

    def results_zip(self, job_id: str) -> bytes:
        return self._call("GET", f"/v1/jobs/{job_id}/results-zip", raw=True)


# ---------------------------------------------------------------- 준비: requirements → wheel

def split_requirements(text: str) -> tuple[list[str], list[str], list[str]]:
    """(받을 줄, 이미 있어 뺀 이름, 받을 수 없는 줄)"""
    keep, dropped, unsupported = [], [], []
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-", "git+", "http:", "https:", "file:")) or " @ " in line:
            unsupported.append(line)
            continue
        m = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)", line)
        if not m:
            unsupported.append(line)
            continue
        (dropped if is_preinstalled(m.group(1)) else keep).append(line)
    return keep, dropped, unsupported


def _pip_report(lines: list[str], work: Path, constraints: bool) -> list[dict]:
    req = work / "req.txt"
    req.write_text("\n".join(lines) + "\n")
    report = work / "report.json"
    cmd = [sys.executable, "-m", "pip", "install", "--dry-run", "--ignore-installed", "--quiet", "--report", str(report),
           "--only-binary=:all:", "--python-version", "3.12", "--implementation", "cp",
           "--abi", "cp312", "--abi", "abi3", "--abi", "none",
           "--platform", "manylinux_2_28_x86_64", "--platform", "manylinux_2_17_x86_64",
           "--platform", "manylinux2014_x86_64", "--target", str(work / "target"), "-r", str(req)]
    if constraints:
        (work / "c.txt").write_text(CONSTRAINTS)
        cmd += ["-c", str(work / "c.txt")]
    try:
        # pip 24.0은 다른 플랫폼용 해석에서 멈춘 적이 있다(이미지는 25.1.1). 그래도 오래 걸리면 다음 방법으로 넘어간다
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    except subprocess.TimeoutExpired:
        raise RuntimeError("pip resolve timed out after 300 s") from None
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout)[-1500:])
    return json.loads(report.read_text(encoding="utf-8")).get("install", [])


def resolve(lines: list[str], log) -> tuple[list[dict], list[str]]:
    """받을 wheel 목록과 받지 못한 줄. 전체가 안 풀리면 줄마다 따로 푼다."""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for constraints in (True, False):
            try:
                return _pip_report(lines, work, constraints), []
            except RuntimeError as e:
                log(f"pip resolve ({'with' if constraints else 'without'} constraints) failed: {str(e)[-300:]}")
        items, failed = {}, []
        for line in lines:
            try:
                for it in _pip_report([line], work, False):
                    items[norm(it["metadata"]["name"])] = it
            except RuntimeError:
                failed.append(line)
        return list(items.values()), failed


def fetch_wheels(lines: list[str], cache_root: Path, log) -> tuple[Path | None, list[str], list[str]]:
    """wheel 폴더, 받은 패키지 이름, 받지 못한 줄. 같은 requirements면 캐시를 다시 쓴다."""
    if not lines:
        return None, [], []
    # 버전 태그를 키에 포함해 fsspec 등 전이 의존성까지 포함된 새 캐시와 예전 캐시를 구분한다
    key = hashlib.sha256(("v2\n" + "\n".join(sorted(lines))).encode()).hexdigest()[:16]
    dest = cache_root / key
    manifest = dest / "manifest.json"
    if manifest.exists():
        m = json.loads(manifest.read_text(encoding="utf-8"))
        log(f"wheels: cache hit {key} ({len(m['names'])} packages)")
        return dest, m["names"], m["failed"]
    items, failed = resolve(lines, log)
    # 모든 k8s Job 컨테이너는 PID가 1이므로 uuid를 붙여 동시 실행 충돌(PermissionError/Directory not empty)을 막는다.
    # 공유 cache_root에 쓰기 권한이 없으면 작업 전용 임시 디렉터리로 안전하게 fallback한다.
    use_shared_cache = True
    tmp = cache_root / f".{key}.{uuid.uuid4().hex[:8]}"
    try:
        tmp.mkdir(parents=True, exist_ok=True)
    except OSError:
        use_shared_cache = False
        tmp = Path(tempfile.mkdtemp(prefix=f"wheels-{key}-"))
    names, total = [], 0
    for it in items:
        name = it["metadata"]["name"]
        if is_cuda_protected(name):
            continue
        info = it.get("download_info") or {}
        url = info.get("url")
        if not url:
            failed.append(name)
            continue
        fname = url.rsplit("/", 1)[-1].split("#", 1)[0].split("?", 1)[0]
        with urllib.request.urlopen(url, timeout=300) as r:
            data = r.read()
        want = ((info.get("archive_info") or {}).get("hashes") or {}).get("sha256")
        if want and hashlib.sha256(data).hexdigest() != want:
            raise RuntimeError(f"hash mismatch for {fname}")
        total += len(data)
        if total > MAX_WHEELS_BYTES:
            raise RuntimeError(f"wheels too large (> {MAX_WHEELS_BYTES >> 20} MB)")
        (tmp / fname).write_bytes(data)
        names.append(name)
    (tmp / "manifest.json").write_text(json.dumps({"names": names, "failed": failed}))
    out_dir = tmp
    if use_shared_cache:
        try:
            tmp.rename(dest)
            out_dir = dest
        except OSError:
            if manifest.exists():
                shutil.rmtree(tmp, ignore_errors=True)
                out_dir = dest
            else:
                out_dir = tmp
    log(f"wheels: {len(names)} packages, {total / 1e6:.1f} MB" + (f", not available: {failed}" if failed else ""))
    return out_dir, names, failed


# ---------------------------------------------------------------- 표준 데이터셋 오프라인 준비(MNIST / FashionMNIST / CIFAR-10 / CIFAR-100)

DATASET_SPECS = {
    "mnist": {
        "pattern": re.compile(r"\b(?:datasets\.)?MNIST\s*\("),
        "kind": "idx_gz",
        "subdir": "MNIST/raw",
        "mirrors": (
            "https://ossci-datasets.s3.amazonaws.com/mnist/",
            "https://storage.googleapis.com/cvdf-datasets/mnist/",
        ),
        "files": (
            "train-images-idx3-ubyte.gz",
            "train-labels-idx1-ubyte.gz",
            "t10k-images-idx3-ubyte.gz",
            "t10k-labels-idx1-ubyte.gz",
        ),
    },
    "fashion_mnist": {
        "pattern": re.compile(r"\b(?:datasets\.)?FashionMNIST\s*\("),
        "kind": "idx_gz",
        "subdir": "FashionMNIST/raw",
        "mirrors": ("https://github.com/zalandoresearch/fashion-mnist/raw/master/data/fashion/",),
        "files": (
            "train-images-idx3-ubyte.gz",
            "train-labels-idx1-ubyte.gz",
            "t10k-images-idx3-ubyte.gz",
            "t10k-labels-idx1-ubyte.gz",
        ),
    },
    "cifar10": {
        "pattern": re.compile(r"\b(?:datasets\.)?CIFAR10\s*\("),
        "kind": "tar_gz",
        "subdir": "cifar-10-batches-py",
        "urls": ("https://www.cs.toronto.edu/~kriz/cifar-10-python.tar.gz",),
    },
    "cifar100": {
        "pattern": re.compile(r"\b(?:datasets\.)?CIFAR100\s*\("),
        "kind": "tar_gz",
        "subdir": "cifar-100-python",
        "urls": ("https://www.cs.toronto.edu/~kriz/cifar-100-python.tar.gz",),
    },
}
BUNDLED_DATASET_NAMES = "MNIST, FashionMNIST, CIFAR10, CIFAR100 (torchvision)"
# torchvision에서 내려받지 않는 클래스(로컬 폴더를 읽거나 가짜 데이터를 만든다)
_LOCAL_TV = {"ImageFolder", "DatasetFolder", "VisionDataset", "FakeData"}
_TV_CALL = re.compile(r"\b(?:torchvision\.)?datasets\.([A-Z][A-Za-z0-9_]*)\s*\(")
_HF_CALL = re.compile(r"\bload_dataset\s*\(\s*['\"]([^'\"]+)['\"]")


def _code_text(code: Path) -> str:
    texts = []
    for p in sorted(code.rglob("*.py")):
        if any(part in SKIP_DIRS for part in p.relative_to(code).parts):
            continue
        try:
            texts.append(p.read_text(errors="replace"))
        except OSError:
            continue
    return "\n".join(texts)


def detect_datasets(code: Path) -> list[str]:
    """제출물 코드에서 미리 넣어 줄 수 있는 torchvision 표준 데이터셋(DATASET_SPECS) 사용을 감지한다."""
    blob = _code_text(code)
    return [name for name, spec in DATASET_SPECS.items() if spec["pattern"].search(blob)]


def detect_unbundled_datasets(code: Path) -> list[str]:
    """미리 넣어 줄 수 없어 인터넷 없는 GPU에서 실패할 데이터셋(다른 torchvision 데이터셋, Hugging Face load_dataset)."""
    blob = _code_text(code)
    bundled = {"MNIST", "FashionMNIST", "CIFAR10", "CIFAR100"}
    names = sorted({m for m in _TV_CALL.findall(blob) if m not in bundled and m not in _LOCAL_TV})
    names += sorted({f"Hugging Face: {m}" for m in _HF_CALL.findall(blob)})
    return names


def _download_bytes(urls: tuple[str, ...], timeout: int = 120) -> bytes:
    last_err: Exception | None = None
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "PaperAgent/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
    raise RuntimeError(f"download failed ({urls}): {last_err}")


def prepare_datasets(names: list[str], cache_root: Path, log) -> list[tuple[str, Path]]:
    """감지된 표준 데이터셋을 VM 캐시(data/gpu_datasets/)에 한 번만 받아 두고 경로 목록을 돌려준다."""
    ready: list[tuple[str, Path]] = []
    if not names:
        return ready
    cache_root.mkdir(parents=True, exist_ok=True)
    for name in names:
        spec = DATASET_SPECS.get(name)
        if not spec:
            continue
        dest = cache_root / name
        marker = dest / ".ready"
        if marker.is_file():
            log(f"dataset {name}: cache hit")
            ready.append((name, dest))
            continue
        tmp = cache_root / f".tmp-{name}-{os.getpid()}"
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            if spec["kind"] == "idx_gz":
                raw_dir = tmp / spec["subdir"]
                raw_dir.mkdir(parents=True, exist_ok=True)
                for fname in spec["files"]:
                    gz_data = _download_bytes(tuple(m + fname for m in spec["mirrors"]))
                    (raw_dir / fname[:-3]).write_bytes(gzip.decompress(gz_data))
            elif spec["kind"] == "tar_gz":
                tmp.mkdir(parents=True, exist_ok=True)
                tar_data = _download_bytes(spec["urls"], timeout=240)
                with tarfile.open(fileobj=io.BytesIO(tar_data), mode="r:gz") as tf:
                    for member in tf.getmembers():
                        target = (tmp / member.name).resolve()
                        if not target.is_relative_to(tmp.resolve()):
                            continue
                        if member.isfile():
                            target.parent.mkdir(parents=True, exist_ok=True)
                            src = tf.extractfile(member)
                            if src is not None:
                                target.write_bytes(src.read())
            (tmp / ".ready").write_text("ok\n")
            shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)
            size_mb = sum(p.stat().st_size for p in dest.rglob("*") if p.is_file()) / 1e6
            log(f"dataset {name}: cached ({size_mb:.1f} MB)")
            ready.append((name, dest))
        except Exception as e:
            shutil.rmtree(tmp, ignore_errors=True)
            log(f"dataset {name}: prepare failed (skipping): {str(e)[:200]}")
    return ready


SITE_CUSTOMIZE_PY = r'''"""PaperAgent offline dataset hook: seeds bundled torchvision datasets into any root dir."""
import os
import shutil
from pathlib import Path

_DS_ROOT = os.environ.get("PAPERAGENT_DATASETS_DIR", "")
_MAP = {
    "MNIST": "MNIST",
    "FashionMNIST": "FashionMNIST",
    "CIFAR10": "cifar-10-batches-py",
    "CIFAR100": "cifar-100-python",
}


def _seed(root, folder):
    if not _DS_ROOT or not root:
        return
    src = Path(_DS_ROOT) / folder
    dst = Path(os.path.expanduser(str(root))) / folder
    if not src.is_dir():
        return
    if dst.is_symlink() and not dst.exists():
        dst.unlink(missing_ok=True)
    elif dst.is_dir() and not any(dst.iterdir()):
        dst.rmdir()
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.symlink(src, dst)
        except OSError:
            shutil.copytree(src, dst, dirs_exist_ok=True)


def _install():
    if not _DS_ROOT or not Path(_DS_ROOT).is_dir():
        return
    try:
        from torchvision import datasets as _tvd
    except Exception:
        return
    for cls_name, folder in _MAP.items():
        cls = getattr(_tvd, cls_name, None)
        if cls is None or "_paperagent_wrapped" in cls.__dict__:
            continue
        orig = cls.__init__
        if getattr(orig, "_paperagent_init", False):
            cls._paperagent_wrapped = True
            continue

        def _make(orig_init, default_folder):
            def _wrapped(self, *args, **kwargs):
                root = args[0] if args else kwargs.get("root")
                resolved = next((_MAP[c.__name__] for c in type(self).__mro__ if c.__name__ in _MAP), default_folder)
                _seed(root, resolved)
                return orig_init(self, *args, **kwargs)
            _wrapped._paperagent_init = True
            return _wrapped

        cls.__init__ = _make(orig, folder)
        cls._paperagent_wrapped = True


_install()
'''


RUN_SH = r"""#!/usr/bin/env bash
# PaperAgent가 JPUShare에서 reproduce.sh를 실행하는 스크립트(자동 생성). 인터넷 없이 미리 받은 wheel·데이터셋으로 실행한다.
W="$(cd "$(dirname "$0")/.." && pwd)"
cd "$W"
OUT="${JOB_OUTPUT_DIR:-/output}"
mkdir -p "$OUT/files"
export PATH="$W/.paperagent/bin:$HOME/.local/bin:$PATH"
export PYTHONPATH="$W/.paperagent/py:${PYTHONPATH:-}"
export PAPERAGENT_DATASETS_DIR="$W/.paperagent/datasets"
export PIP_NO_INDEX=1 PIP_FIND_LINKS="$W/.paperagent/wheels" PIP_DISABLE_PIP_VERSION_CHECK=1
export PIP_BREAK_SYSTEM_PACKAGES=1 PIP_USER=1
export MPLBACKEND=Agg PYTHONUNBUFFERED=1 PAPERAGENT_GPU_RUN=1
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_DATASETS_OFFLINE=1 WANDB_MODE=disabled
{
  echo "[paperagent] start $(date -u +%FT%TZ) on $(hostname)"
  nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>&1 | head -8
  python3 --version
} 2>&1 | tee "$OUT/env.log"
if [ -d "$W/.paperagent/datasets" ]; then
  mkdir -p "$W/data"
  for ds in "$W/.paperagent/datasets"/*; do
    [ -e "$ds" ] || continue
    base=$(basename "$ds")
    [ -e "$W/data/$base" ] || ln -s "$ds" "$W/data/$base"
  done
  echo "[paperagent] offline datasets ready: $(ls "$W/.paperagent/datasets" | tr '\n' ' ')" | tee -a "$OUT/env.log"
fi
if compgen -G ".paperagent/wheels/*.whl" > /dev/null; then
  if python3 -m pip install --no-deps .paperagent/wheels/*.whl > "$OUT/pip.log" 2>&1; then
    echo "[paperagent] installed $(ls .paperagent/wheels/*.whl | wc -l) packages from wheels" | tee -a "$OUT/env.log"
  else
    echo "[paperagent] wheel install failed (see pip.log)" | tee -a "$OUT/env.log"
  fi
fi
touch .paperagent/.started
set -o pipefail
timeout --signal=INT --kill-after=60 __RUN_SEC__ bash reproduce.sh 2>&1 | tee "$OUT/reproduce.log"
code=${PIPESTATUS[0]}
if [ "$code" = 124 ]; then
  echo "[paperagent] stopped: time limit of __RUN_MIN__ minutes reached" | tee -a "$OUT/reproduce.log"
fi
echo "[paperagent] reproduce.sh exit code $code" | tee -a "$OUT/reproduce.log"
# 실행하면서 생기거나 바뀐 파일(결과 표, 그림, 로그)을 /output/files로 모은다
find . -type f -newer .paperagent/.started ! -path './.paperagent/*' ! -path '*/__pycache__/*' -size -20M -print0 2>/dev/null \
  | head -z -n 500 | while IFS= read -r -d '' f; do mkdir -p "$OUT/files/$(dirname "$f")"; cp -p "$f" "$OUT/files/$f"; done
exit $code
"""


def pack(code: Path, wheels: Path | None, wheel_names: list[str], run_sec: int,
         datasets: list[tuple[str, Path]] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(code.rglob("*")):
            rel = p.relative_to(code)
            if not p.is_file() or any(part in SKIP_DIRS for part in rel.parts) or p.stat().st_size > MAX_CODE_FILE:
                continue
            if rel.as_posix() == "requirements.txt":
                continue
            z.write(p, rel.as_posix())
        # reproduce.sh가 `pip install -r requirements.txt`를 부르면 미리 받은 wheel만으로 끝나게 한다
        z.writestr("requirements.txt", "".join(f"{n}\n" for n in wheel_names))
        if (code / "requirements.txt").exists():
            z.write(code / "requirements.txt", ".paperagent/requirements.original.txt")
        run_sh = RUN_SH.replace("__RUN_SEC__", str(run_sec)).replace("__RUN_MIN__", str(run_sec // 60))
        z.writestr(".paperagent/py/sitecustomize.py", SITE_CUSTOMIZE_PY)
        for name, body in ((".paperagent/run.sh", run_sh),
                           (".paperagent/bin/pip", '#!/usr/bin/env bash\nexec python3 -m pip "$@"\n'),
                           (".paperagent/bin/pip3", '#!/usr/bin/env bash\nexec python3 -m pip "$@"\n'),
                           (".paperagent/bin/python", '#!/usr/bin/env bash\nexec python3 "$@"\n')):
            info = zipfile.ZipInfo(name)
            info.external_attr = 0o755 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, body)
        if wheels:
            for w in sorted(wheels.glob("*.whl")):
                z.write(w, f".paperagent/wheels/{w.name}", compress_type=zipfile.ZIP_STORED)
        for _ds_name, ds_dir in datasets or []:
            ds_files = [p for p in sorted(ds_dir.rglob("*")) if p.is_file() and p.name != ".ready"]
            # 전체 데이터셋을 넣었을 때 ZIP 상한을 넘으면 반쪽짜리 손상 데이터셋 대신 통째로 건너뛴다
            ds_raw_size = sum(p.stat().st_size for p in ds_files)
            if buf.tell() + ds_raw_size > MAX_ZIP_BYTES:
                continue
            for p in ds_files:
                rel = p.relative_to(ds_dir).as_posix()
                z.write(p, f".paperagent/datasets/{rel}", compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


# ---------------------------------------------------------------- 수정(LLM)

class FileChange(BaseModel):
    path: str = Field(description="path relative to the codebase root, e.g. src/train.py")
    content: str = Field(description="the complete new content of the file")


class FixOutput(BaseModel):
    diagnosis: str = Field(description="what went wrong and what you changed, 1-2 short sentences in Korean")
    fixable: bool = Field(description="false if the failure cannot be fixed by editing code (e.g. data or model "
                                      "must be downloaded from the internet)")
    changes: list[FileChange] = Field(default_factory=list, max_length=6)


FIX_SYSTEM = """You fix a research-paper reproduction codebase that failed when its reproduce.sh was run on a GPU server.
Environment of the run: Linux x86_64, Python 3.12, PyTorch 2.14 with CUDA on NVIDIA TITAN Xp GPUs (12 GB each),
numpy 2.5. There is NO internet access: nothing can be downloaded (datasets, pretrained weights, pip packages
beyond the ones already installed). The run has a time limit of {minutes} minutes.
Bundled offline datasets: {datasets}. They are pre-seeded into whatever root the code passes, so torchvision calls
like datasets.CIFAR10(root, download=True) work without internet; a failure while loading one of these is a code
problem you can fix (e.g. a wrong root or split argument), not a missing download.

Rules:
- Make the smallest change that fixes the error. Keep the experiment faithful to the paper: do not remove experiments,
  do not fake or hard-code results, do not replace real data with made-up data.
- If the failure needs internet (downloading a dataset or a model) or is not caused by the code, set fixable=false
  and return no changes.
- The run may have exited with code 0 while experiments failed inside (an exception caught and skipped, empty result
  files). Then fix the cause of that failure, and make sure failures stop the script instead of being swallowed.
- For an out-of-memory error you may reduce the batch size or use gradient accumulation.
- Return the complete new content of each file you change (at most 6 files). Paths are relative to the codebase root.
  Never touch files under .paperagent/.
- Write the diagnosis in Korean, 1-2 short sentences, for a researcher who will read it on the result page."""


def _tail(text: str, lines: int, chars: int) -> str:
    out = "\n".join(text.splitlines()[-lines:])
    return out[-chars:]


def fix_with_llm(llm: LLM, code: Path, attempt_dir: Path, minutes: int, state: str, reason: str = "") -> dict:
    """reason: 종료 코드는 0이었지만 결과 확인(agent/run_check.py)에 실패한 이유. 있으면 LLM에게 그대로 알린다."""
    log_text = read_text(attempt_dir / "reproduce.log") or read_text(attempt_dir / "logs" / "stdout.log")
    err_text = read_text(attempt_dir / "logs" / "stderr.log")
    pip_text = read_text(attempt_dir / "pip.log")
    tree = "\n".join(f"{p.relative_to(code).as_posix()} ({p.stat().st_size} B)" for p in sorted(code.rglob("*"))
                     if p.is_file() and not any(part in SKIP_DIRS for part in p.relative_to(code).parts))[:6000]
    mentioned = []
    for m in re.finditer(r'File "(?:/workspace/)?([^"]+\.py)", line \d+', log_text + "\n" + err_text):
        rel = m.group(1).lstrip("./")
        if rel not in mentioned and (code / rel).is_file():
            mentioned.append(rel)
    for rel in ("reproduce.sh",):
        if (code / rel).is_file() and rel not in mentioned:
            mentioned.append(rel)
    from_traceback = any(m.endswith(".py") for m in mentioned)
    if not from_traceback:
        # 실패를 삼킨 실행은 Traceback이 없어 어느 파일인지 알 수 없다. 그때는 소스 파일을 작은 것부터 넣어
        # 고치는 LLM이 reproduce.sh만 보고 고치지 않게 한다(2026-12-04: "소스 파일 내용을 볼 수 없어 reproduce.sh만 수정")
        srcs = sorted((p for p in code.rglob("*.py") if not any(part in SKIP_DIRS for part in p.relative_to(code).parts)),
                      key=lambda p: p.stat().st_size)
        mentioned = [p.relative_to(code).as_posix() for p in srcs][:12] + mentioned
    files, total = [], 0
    for rel in (mentioned[-6:] if from_traceback else mentioned):
        body = read_text(code / rel)[:40_000]
        total += len(body)
        if total > 120_000:
            break
        files.append(f"<FILE:{rel}>\n{body}\n</FILE:{rel}>")
    orig_req = read_text(code / "requirements.txt")
    messages = [
        {"role": "system", "content": FIX_SYSTEM.format(minutes=minutes, datasets=BUNDLED_DATASET_NAMES)},
        {"role": "user", "content": f"JPUShare final state: {state}\n"
                                    + (f"The script exited with code 0, but PaperAgent's check of the outputs failed: {reason}\n"
                                       if reason else "")
                                    + f"\nFiles in the codebase:\n{tree}\n\nrequirements.txt:\n{orig_req[:3000]}"},
        {"role": "user", "content": f"End of the run log (stdout and stderr of reproduce.sh):\n<log>\n"
                                    f"{_tail(log_text, 200, 15_000)}\n</log>"
                                    + (f"\n\nstderr:\n<stderr>\n{_tail(err_text, 80, 6000)}\n</stderr>" if err_text.strip() else "")
                                    + (f"\n\npip install log:\n<pip>\n{_tail(pip_text, 40, 3000)}\n</pip>"
                                       if "ERROR" in pip_text else "")},
        {"role": "user", "content": "Relevant files (from the traceback):\n" + "\n\n".join(files)},
        {"role": "user", "content": "Diagnose the failure and fix it following the rules."},
    ]
    text = llm.chat("fix", messages, response_format={
        "type": "json_schema", "json_schema": {"name": "fix", "schema": FixOutput.model_json_schema()}})
    out = FixOutput.model_validate_json(text)
    changed = []
    if out.fixable:
        root = code.resolve()
        for ch in out.changes:
            target = (code / ch.path.lstrip("/")).resolve()
            rel = target.relative_to(root).as_posix() if target.is_relative_to(root) else None
            if rel is None or rel.startswith(".paperagent") or any(part in SKIP_DIRS for part in Path(rel).parts):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(ch.content, encoding="utf-8")
            changed.append(rel)
    return {"diagnosis": out.diagnosis.strip(), "fixable": out.fixable and bool(changed), "files": changed}


# ---------------------------------------------------------------- 공통

def read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def write_json(p: Path, data: dict) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def extract_results(data: bytes, dest: Path) -> None:
    root = dest.resolve()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            target = (dest / info.filename).resolve()
            if info.is_dir() or not target.is_relative_to(root):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(z.read(info))


def shorten_log(text: str) -> str:
    """judge에게 줄 reproduce.log: 앞 200줄 + 뒤 800줄, 최대 8만 자(학습 로그가 수 MB여도 토큰이 터지지 않게)."""
    lines = text.splitlines()
    if len(lines) > LOG_HEAD_LINES + LOG_TAIL_LINES:
        lines = lines[:LOG_HEAD_LINES] + [f"... ({len(lines) - LOG_HEAD_LINES - LOG_TAIL_LINES} lines omitted) ..."] \
            + lines[-LOG_TAIL_LINES:]
    out = "\n".join(lines)
    if len(out) > LOG_MAX_CHARS:
        out = out[:LOG_MAX_CHARS // 4] + "\n... (truncated) ...\n" + out[-LOG_MAX_CHARS * 3 // 4:]
    return out


def build_judged(code: Path, attempt_dir: Path | None, judged: Path) -> list[str]:
    """judge가 볼 폴더: 고친 코드 + reproduce.log + 실행 중 생긴 파일(같은 경로에). PaperBench의 실행 후 제출물과 같은 모양."""
    shutil.rmtree(judged, ignore_errors=True)
    shutil.copytree(code, judged, ignore=shutil.ignore_patterns(*SKIP_DIRS))
    outputs = []
    if attempt_dir is not None:
        files = attempt_dir / "files"
        if files.is_dir():
            for p in sorted(files.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(files)
                target = judged / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                if p.suffix.lower() in (".json", ".jsonl", ".csv", ".tsv", ".txt", ".md", ".log", ".yaml", ".yml") \
                        and p.stat().st_size > TEXT_OUTPUT_MAX:
                    target.write_text(read_text(p)[:TEXT_OUTPUT_MAX] + "\n... (truncated by PaperAgent) ...\n")
                else:
                    shutil.copyfile(p, target)
                outputs.append(rel.as_posix())
        log_text = read_text(attempt_dir / "reproduce.log") or read_text(attempt_dir / "logs" / "stdout.log")
        (judged / "reproduce.log").write_text(shorten_log(log_text), encoding="utf-8")
    return outputs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--submission-dir", required=True)
    ap.add_argument("--minutes", type=int, default=30)
    ap.add_argument("--max-fixes", type=int, default=2)
    ap.add_argument("--tier", default="jpu-48-edu")
    args = ap.parse_args()

    base = Path("data/agent_runs") / args.run_id / "gpu"
    base.mkdir(parents=True, exist_ok=True)
    code, attempts_dir, judged = base / "code", base / "attempts", base / "judged"
    status = {"state": "preparing", "attempt": 0, "attempts": [], "started_at": time.time(), "tier": args.tier,
              "minutes": args.minutes}
    result: dict = {"final": "error", "message": "", "attempts": status["attempts"], "changed_files": [],
                    "outputs": [], "tier": args.tier, "minutes": args.minutes}

    def log(msg: str) -> None:
        print(f"[gpu-run] {msg}", flush=True)

    def save_status(**kw) -> None:
        status.update(kw, updated_at=time.time())
        write_json(base / "status.json", status)

    original: dict[str, bytes] = {}

    def finish(final: str, message: str, attempt_dir: Path | None) -> int:
        result.update(final=final, message=message, finished_at=time.time(),
                      outputs=build_judged(code, attempt_dir, judged) if code.is_dir() else [])
        if code.is_dir() and original:
            result["changed_files"] = sorted(p.relative_to(code).as_posix() for p in code.rglob("*") if p.is_file()
                                             and original.get(p.relative_to(code).as_posix()) != p.read_bytes())
        result["judged_dir"] = judged.as_posix() if attempt_dir is not None else None
        write_json(base / "result.json", result)
        save_status(state="done")
        log(f"done: {final} ({message})")
        return 0

    key = os.environ.get("JPUSHARE_API_KEY", "").strip()
    if not key:
        return finish("error", "JPUShare API 키가 설정되지 않았습니다(Secret jpushare).", None)
    jpu = JPU(key)
    (base / "result.json").unlink(missing_ok=True)
    (base / "cancel").unlink(missing_ok=True)
    shutil.rmtree(code, ignore_errors=True)
    shutil.rmtree(attempts_dir, ignore_errors=True)
    shutil.copytree(args.submission_dir, code, ignore=shutil.ignore_patterns(*SKIP_DIRS))
    if not (code / "reproduce.sh").is_file():
        return finish("error", "reproduce.sh가 없어 실행할 수 없습니다.", None)
    original.update({p.relative_to(code).as_posix(): p.read_bytes() for p in code.rglob("*") if p.is_file()})
    llm = LLM(base)
    # 공용 GPU라 시간을 아낀다: reproduce.sh가 빠른 모드(QUICK=1)를 지원하면 그 모드로 돌린다(에이전트 P5가 만들게 되어 있다)
    quick = "QUICK" in read_text(code / "reproduce.sh")
    run_env = {"QUICK": "1"} if quick else {}
    result["quick"] = status["quick"] = quick
    run_sec = args.minutes * 60
    attempt_dir = None

    for n in range(1, args.max_fixes + 2):
        save_status(state="preparing", attempt=n)
        if (base / "cancel").exists():
            return finish("cancelled", "사용자가 실행을 취소했습니다.", attempt_dir)
        # requirements.txt를 코드의 import와 맞춘다(LLM이 쓴 목록에 빠진 패키지가 있으면 오프라인 실행이 실패한다)
        added = add_missing_requirements(code)
        if added:
            log(f"requirements.txt: added packages imported by the code but not listed: {added}")
        req_text = read_text(code / "requirements.txt")
        keep, dropped, unsupported = split_requirements(req_text)
        try:
            wheels, names, failed = fetch_wheels(keep, Path("data/gpu_wheels"), log)
        except Exception as e:
            return finish("error", f"필요한 패키지를 준비하지 못했습니다: {str(e)[-300:]}", attempt_dir)
        bundled_ds = prepare_datasets(detect_datasets(code), Path("data/gpu_datasets"), log)
        missing_ds = detect_unbundled_datasets(code)
        if missing_ds:
            log(f"datasets not bundled (need internet, will likely fail): {missing_ds}")
        result["datasets_missing"] = missing_ds
        art = pack(code, wheels, names, run_sec, datasets=bundled_ds)
        ds_msg = f", datasets {[d for d, _ in bundled_ds]}" if bundled_ds else ""
        log(f"attempt {n}: zip {len(art) / 1e6:.1f} MB, wheels {len(names)}, preinstalled {len(dropped)}, "
            f"not available {failed + unsupported}{ds_msg}")
        try:
            jid = jpu.submit(art, "bash .paperagent/run.sh", f"paperagent-{args.run_id}-{n}",
                             f"PaperAgent: run reproduce.sh of job {args.run_id} (attempt {n}) for paper reproduction",
                             args.tier, run_sec + 900, run_env)
        except Exception as e:
            return finish("error", f"JPUShare에 제출하지 못했습니다: {str(e)[-300:]}", attempt_dir)
        rec = {"n": n, "jpushare_id": jid, "state": "SUBMITTED", "submitted_at": time.time(), "started_at": None,
               "finished_at": None, "packages": names, "unavailable": failed + unsupported, "fix": None,
               "requirements_added": added}
        status["attempts"].append(rec)
        save_status(state="queued")
        log(f"attempt {n}: submitted {jid}")

        cancel_sent = False
        while True:
            time.sleep(POLL_SEC)
            if (base / "cancel").exists() and not cancel_sent:
                log("cancel requested by the user")
                try:
                    jpu.cancel(jid)
                except Exception as e:
                    log(f"cancel failed: {e}")
                cancel_sent = True
            try:
                d = jpu.job(jid)
            except Exception as e:
                log(f"poll failed: {e}")
                continue
            state = d.get("state", "?")
            if state != rec["state"]:
                log(f"attempt {n}: {state}")
            rec["state"] = state
            if state == "RUNNING" and not rec["started_at"]:
                rec["started_at"] = time.time()
            if d.get("last_error_message"):
                rec["error"] = str(d["last_error_message"])[:500]
            save_status(state="running" if state in ("RUNNING", "ASSIGNED") else
                        "cancelling" if cancel_sent else "queued")
            if state in TERMINAL:
                rec["finished_at"] = time.time()
                break

        attempt_dir = attempts_dir / str(n)
        attempt_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(8):  # 결과 업로드가 조금 늦게 끝날 수 있다
            try:
                extract_results(jpu.results_zip(jid), attempt_dir)
            except Exception as e:
                log(f"results not ready: {str(e)[:200]}")
            if (attempt_dir / "logs" / "stdout.log").exists() or (attempt_dir / "reproduce.log").exists():
                break
            time.sleep(15)
        exit_text = read_text(attempt_dir / "exit_code.txt").strip()
        rec["exit_code"] = int(exit_text) if exit_text.lstrip("-").isdigit() else None
        log_text = read_text(attempt_dir / "reproduce.log")
        rec["time_limit"] = "[paperagent] stopped: time limit" in log_text or state == "TIMED_OUT"
        save_status(state="checking")

        if state == "SUCCEEDED":
            # 종료 코드 0을 그대로 믿지 않는다: 결과 파일, 삼킨 오류, manifest를 밖에서 확인한다(agent/run_check.py).
            # 통과하지 못하면 오류로 끝난 실행처럼 고치기 단계로 보낸다.
            outputs_ok, why = check_outputs(attempt_dir / "files", log_text)
            if outputs_ok:
                return finish("succeeded", f"{n}번째 실행에서 끝까지 실행했고 결과 파일을 확인했습니다.", attempt_dir)
            rec["state"] = "FAILED_RUNTIME"
            rec["error"] = f"종료 코드는 0이었지만 결과 확인에 실패했습니다: {why}"
            rec["silent_failure"] = True
            state = "FAILED_RUNTIME"
            log(f"attempt {n}: exit 0 rejected by the output check ({why})")
        if state == "CANCELLED":
            return finish("cancelled", "사용자가 실행을 취소했습니다.", attempt_dir)
        if rec["time_limit"]:
            return finish("time_limit", f"{args.minutes}분 시간 제한에 걸려 실행을 멈췄습니다. 그때까지의 로그와 결과로 검증합니다.",
                          attempt_dir)
        if state not in FIXABLE:
            return finish("failed", f"JPUShare 작업이 {state}로 끝났습니다. {rec.get('error', '')}".strip(), attempt_dir)
        if n > args.max_fixes:
            return finish("failed", f"{n}번 실행했지만 오류가 남았습니다."
                          + (f" {rec['error']}" if rec.get("silent_failure") else ""), attempt_dir)
        save_status(state="fixing")
        try:
            fix = fix_with_llm(llm, code, attempt_dir, args.minutes, state,
                               reason=rec.get("error", "") if rec.get("silent_failure") else "")
        except Exception as e:
            return finish("failed", f"오류를 고치지 못했습니다(LLM 호출 실패: {str(e)[:200]}).", attempt_dir)
        rec["fix"] = fix
        log(f"fix: {fix['diagnosis']} files={fix['files']}")
        save_status(state="fixing")
        if not fix["fixable"]:
            return finish("failed", f"코드를 고쳐서 해결할 수 없는 오류입니다: {fix['diagnosis']}", attempt_dir)
    return finish("failed", "실행을 끝내지 못했습니다.", attempt_dir)


if __name__ == "__main__":
    sys.exit(main())
