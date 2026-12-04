"""Checks that do not trust the code to report on itself (no LLM).

1. missing_requirements / add_missing_requirements
   requirements.txt is written by the LLM (P5) and was often incomplete: the code imported a package that the file did
   not list (2026-12 measurement: pynvml, pycocotools), so the experiment failed on the GPU server, which has no internet.
   The imports of the code are the ground truth. Every top-level import that is not in the standard library, not a
   module of the codebase itself, not preinstalled on the GPU server and not already listed is added to requirements.txt.

2. check_outputs
   A run that ends with exit code 0 was taken as a success. In 3 of 9 measured papers the script caught the errors,
   kept going and exited 0 with empty results. The run is now checked from the outside: it must leave result files with
   numbers (or figures), its log must not contain uncaught-and-swallowed tracebacks, and if it wrote a manifest, the
   artifacts the manifest lists must exist. A failed check is handled like a crash: the fix loop gets the reason.
   Hard-coded numbers cannot be told from computed ones by looking at the outputs; that is left to the result judge,
   which reads the code (judge/judge.py).
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".ipynb_checkpoints", "wandb", ".paperagent"}

# import name -> pip distribution, where they differ (or where the pip name is ambiguous)
IMPORT_TO_DIST = {
    "PIL": "pillow", "cv2": "opencv-python-headless", "sklearn": "scikit-learn", "skimage": "scikit-image",
    "yaml": "pyyaml", "bs4": "beautifulsoup4", "Crypto": "pycryptodome", "dateutil": "python-dateutil",
    "attr": "attrs", "google": "protobuf", "pynvml": "nvidia-ml-py", "open_clip": "open_clip_torch",
    "faiss": "faiss-cpu", "tensorboardX": "tensorboardX", "dotenv": "python-dotenv", "jwt": "pyjwt",
    "magic": "python-magic", "serial": "pyserial", "usb": "pyusb", "Levenshtein": "python-Levenshtein",
    "sentencepiece": "sentencepiece", "lightning": "lightning", "pytorch_lightning": "pytorch-lightning",
    "gym": "gym", "gymnasium": "gymnasium", "mujoco": "mujoco", "jax": "jax", "flax": "flax", "optax": "optax",
    "torch_geometric": "torch-geometric", "torchmetrics": "torchmetrics", "timm": "timm", "einops": "einops",
    "transformers": "transformers", "datasets": "datasets", "accelerate": "accelerate", "peft": "peft",
    "huggingface_hub": "huggingface-hub", "tokenizers": "tokenizers", "safetensors": "safetensors",
    "nltk": "nltk", "spacy": "spacy", "sacrebleu": "sacrebleu", "rouge_score": "rouge-score",
    "matplotlib": "matplotlib", "seaborn": "seaborn", "pandas": "pandas", "scipy": "scipy", "tqdm": "tqdm",
    "wandb": "wandb", "omegaconf": "omegaconf", "hydra": "hydra-core", "lpips": "lpips",
    "pytorch_fid": "pytorch-fid", "torch_fidelity": "torch-fidelity", "clip": "openai-clip",
    "pycocotools": "pycocotools", "h5py": "h5py", "networkx": "networkx", "sympy": "sympy", "z3": "z3-solver",
}
# preinstalled on the GPU server (agent/gpu_run.py PREINSTALLED) by import name
PREINSTALLED_IMPORTS = {"torch", "torchvision", "torchaudio", "numpy", "PIL", "yaml", "requests", "filelock",
                        "typing_extensions", "sympy", "mpmath", "networkx", "jinja2", "markupsafe", "fsspec",
                        "setuptools", "triton", "idna", "urllib3", "certifi", "charset_normalizer", "pip", "wheel",
                        "pkg_resources", "_distutils_hack"}


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _py_files(code: Path):
    for p in sorted(code.rglob("*.py")):
        if not any(part in SKIP_DIRS for part in p.relative_to(code).parts):
            yield p


def _local_modules(code: Path) -> set[str]:
    out = set()
    for p in code.rglob("*"):
        if any(part in SKIP_DIRS for part in p.relative_to(code).parts):
            continue
        if p.suffix == ".py":
            out.add(p.stem)
        elif p.is_dir():
            out.add(p.name)
    return out


def _requirement_names(req_text: str) -> set[str]:
    names = set()
    for raw in req_text.splitlines():
        line = raw.split("#", 1)[0].strip()
        m = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)", line)
        if m and not line.startswith("-"):
            names.add(_norm(m.group(1)))
    return names


def missing_requirements(code: Path, req_text: str) -> list[tuple[str, str, str]]:
    """(pip name, import name, first file) for third-party imports that requirements.txt does not list."""
    stdlib = set(sys.stdlib_module_names)
    local = _local_modules(code)
    listed = _requirement_names(req_text)
    found: dict[str, tuple[str, str]] = {}
    for p in _py_files(code):
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            mods = []
            if isinstance(n, ast.Import):
                mods = [a.name.split(".")[0] for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                mods = [n.module.split(".")[0]]
            for m in mods:
                if m in stdlib or m in local or m in PREINSTALLED_IMPORTS or m.startswith("_") or m in found:
                    continue
                found[m] = (IMPORT_TO_DIST.get(m, m), p.relative_to(code).as_posix())
    out = []
    for imp, (dist, where) in sorted(found.items()):
        if _norm(dist) in listed or _norm(imp) in listed:
            continue
        out.append((dist, imp, where))
    return out


def add_missing_requirements(code: Path) -> list[str]:
    """Append the missing packages to requirements.txt. Returns the added pip names."""
    req = code / "requirements.txt"
    text = req.read_text(encoding="utf-8", errors="replace") if req.exists() else ""
    miss = missing_requirements(code, text)
    if not miss:
        return []
    lines = [f"{dist}  # added by PaperAgent: `import {imp}` in {where}" for dist, imp, where in miss]
    req.write_text(text.rstrip("\n") + ("\n" if text.strip() else "") + "\n".join(lines) + "\n", encoding="utf-8")
    return [d for d, _, _ in miss]


# ---------------------------------------------------------------- output check after a run that exited 0

TEXT_EXT = {".json", ".jsonl", ".csv", ".tsv", ".md", ".txt", ".tex", ".yaml", ".yml", ".html"}
FIGURE_EXT = {".png", ".jpg", ".jpeg", ".pdf", ".svg"}
CODE_EXT = {".py", ".sh", ".cfg", ".toml", ".ini", ".ipynb"}
_TRACEBACK = re.compile(r"^Traceback \(most recent call last\):", re.M)
_IGNORED = re.compile(r"Exception ignored in[^\n]*\n(?:[^\n]*\n){0,1}Traceback", re.M)
_EXC_LINE = re.compile(r"^\s*(?:[\w.]+\.)?[A-Z][A-Za-z0-9]*(?:Error|Exception):", re.M)
_FAILED_LINE = re.compile(r"^\s*(?:FAILED|\[FAILED\]|FAILED:)", re.M)
_EMPTY_MARK = re.compile(r"\bn/?a\b|no results|not available|_no results_", re.I)
_NUMBER = re.compile(r"(?<![\w.])-?\d+\.\d+|(?<![\w.])\d{2,}(?![\w.])")


def _has_numbers(text: str) -> bool:
    """Numbers that look like measurements, not just the empty markers or a run id."""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if data is not None:
        vals = []

        def walk(x):
            if isinstance(x, bool):
                return
            if isinstance(x, (int, float)):
                vals.append(x)
            elif isinstance(x, dict):
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
        walk(data)
        return bool(vals)
    cleaned = _EMPTY_MARK.sub(" ", text)
    return len(_NUMBER.findall(cleaned)) >= 1


def check_outputs(files_dir: Path, log_text: str, outputs: list[str] | None = None,
                  require_numbers: bool = True) -> tuple[bool, str]:
    """files_dir: the files the run created or changed (same paths as in the codebase).
    outputs: their relative paths (default: everything under files_dir). Returns (ok, reason in Korean).
    require_numbers=False for runs whose results are not measurements (formal proofs: 'unsat', 'verified')."""
    rels = outputs if outputs is not None else [p.relative_to(files_dir).as_posix() for p in files_dir.rglob("*")
                                                 if p.is_file()] if files_dir.is_dir() else []
    results = [r for r in rels if Path(r).suffix.lower() not in CODE_EXT and not r.endswith((".log", "exit_code.txt"))
               and Path(r).name not in ("requirements.txt", "README.md", "manifest.json")
               and not any(part in SKIP_DIRS for part in Path(r).parts)]
    figures = [r for r in results if Path(r).suffix.lower() in FIGURE_EXT]
    texts = [r for r in results if Path(r).suffix.lower() in TEXT_EXT]
    numeric = []
    for r in texts:
        try:
            body = (files_dir / r).read_text(encoding="utf-8", errors="replace")[:500_000]
        except OSError:
            continue
        if _has_numbers(body):
            numeric.append(r)
    tracebacks = len(_TRACEBACK.findall(log_text)) - len(_IGNORED.findall(log_text))
    exc_lines = _EXC_LINE.findall(log_text)
    failed_lines = _FAILED_LINE.findall(log_text)

    problems = []
    if not results:
        problems.append("결과 파일이 하나도 만들어지지 않았습니다")
    elif require_numbers and not numeric and not figures:
        problems.append(f"결과 파일 {len(results)}개에 측정값(숫자)이 없습니다(비어 있거나 n/a, no results)")
    if tracebacks > 0:
        first = _TRACEBACK.search(log_text)
        tail = log_text[first.start():first.start() + 1500].splitlines() if first else []
        last = next((ln for ln in tail if _EXC_LINE.match(ln)), tail[-1] if tail else "")
        problems.append(f"로그에 처리되지 않은 오류(Traceback) {tracebacks}개가 있는데 종료 코드는 0입니다(첫 오류: {last.strip()[:200]})")
    elif len(exc_lines) >= 2 or failed_lines:
        problems.append(f"로그에 오류 줄이 {len(exc_lines) + len(failed_lines)}개 있는데 종료 코드는 0입니다")

    manifest = next((files_dir / r for r in ("results/manifest.json", "manifest.json") if (files_dir / r).is_file()), None)
    if manifest is not None:
        try:
            exps = (json.loads(manifest.read_text(encoding="utf-8", errors="replace")) or {}).get("experiments") or []
        except (ValueError, AttributeError):
            exps = []
            problems.append(f"{manifest.relative_to(files_dir).as_posix()} 형식이 올바르지 않습니다")
        for x in exps if isinstance(exps, list) else []:
            if not isinstance(x, dict):
                continue
            name = str(x.get("name") or "?")
            if str(x.get("status", "")).lower() in ("failed", "error"):
                problems.append(f"manifest에 실패한 실험이 있습니다: {name}")
                continue
            for a in x.get("artifacts") or []:
                rel = str(a).lstrip("./")
                cands = [files_dir / rel, files_dir / "results" / rel, manifest.parent / rel]
                if not any(c.is_file() and c.stat().st_size > 0 for c in cands):
                    problems.append(f"manifest가 '{name}'의 결과로 적은 파일이 없거나 비어 있습니다: {a}")
                    break
    if problems:
        return False, "; ".join(problems[:4])
    return True, ""
