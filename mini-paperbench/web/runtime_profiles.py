"""실행 환경 프로필(Runtime Profile) 정의.

기존 Python·PyTorch 공용 GPU(JPUShare) 단일 경로를 확장해,
C++/Rust/Java/LLVM 및 형식 검증(Lean 4/Coq/Z3) 논문을
GPU 슬롯을 차지하지 않는 격리된 오프라인 CPU Job으로 실행할 수 있게 한다.
"""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class RuntimeProfile:
    id: str
    kind: str            # "gpu" | "cpu"
    label: str           # UI 표시 이름
    short_label: str     # 짧은 배지용
    description: str     # 사용자 안내 1줄
    template: str        # k8s/jobs/<template>.yaml
    image: str           # 컨테이너 이미지 이름 (태그 제외)
    default_minutes: int
    tools: tuple[str, ...]
    build_hint: str


DEFAULT_PROFILE = "pytorch-gpu"

PROFILES: dict[str, RuntimeProfile] = {
    "pytorch-gpu": RuntimeProfile(
        id="pytorch-gpu",
        kind="gpu",
        label="Python · PyTorch (공용 GPU · 기본)",
        short_label="공용 GPU",
        description="일반 ML/DL 논문용. 학교 공용 GPU(JPUShare)에서 오프라인으로 최대 30분 실행합니다.",
        template="gpu-run",
        image="paperbench/agent",
        default_minutes=int(os.environ.get("GPU_RUN_MINUTES", "30")),
        tools=("python3", "pytorch", "cuda", "pip"),
        build_hint="reproduce.sh에서 pip install -r requirements.txt 후 Python 학습·평가 스크립트를 실행합니다.",
    ),
    "cpp-rust-java": RuntimeProfile(
        id="cpp-rust-java",
        kind="cpu",
        label="C++ · Rust · Java · LLVM (격리 CPU)",
        short_label="격리 CPU (C++/Rust/Java)",
        description="컴파일러·시스템 도구·퍼징·비Python 논문용. 네트워크가 차단된 격리 CPU 컨테이너에서 빌드·테스트합니다.",
        template="cpu-run",
        image="paperbench/runtime-cpp-rust-java",
        default_minutes=int(os.environ.get("CPU_RUN_MINUTES", "15")),
        tools=("gcc/g++", "clang", "llvm", "cmake", "make", "rustc", "cargo", "javac/java", "python3"),
        build_hint="reproduce.sh에서 cmake --build && ctest, cargo test, javac/java 등을 바로 실행합니다.",
    ),
    "formal-proof": RuntimeProfile(
        id="formal-proof",
        kind="cpu",
        label="형식 검증 · Lean 4 / Coq / Z3 (격리 CPU)",
        short_label="격리 CPU (형식 검증)",
        description="정리 증명·SMT 검증 논문용. 네트워크가 차단된 격리 CPU 컨테이너에서 증명기와 솔버를 실행합니다.",
        template="cpu-run",
        image="paperbench/runtime-formal",
        default_minutes=int(os.environ.get("CPU_RUN_MINUTES", "15")),
        tools=("lean4/lake", "coqc", "z3", "python3"),
        build_hint="reproduce.sh에서 lake build, coqc, z3 등을 바로 실행합니다.",
    ),
}

_FORMAL_HINT_RE = re.compile(
    r"\b(?:lean\s*4|coq\s+proof\s+assistant|isabelle/hol|formalized\s+in\s+(?:lean|coq)|"
    r"proof\s+assistants?\s+(?:such\s+as\s+)?(?:lean|coq|isabelle)|lean(?:'s)?\s+math(?:\s+library|lib)|mathlib|"
    r"z3\s+(?:smt\s+)?solver|z3.{0,40}(?:formal|verif|smt|sat|solver)|(?:formal|verif|smt).{0,40}z3|"
    r"cvc[45]|smt[- ]?lib|sat/smt\s+solver)\b",
    re.I | re.S,
)
_CPP_RUST_JAVA_HINT_RE = re.compile(
    r"\b(?:llvm\s+(?:pass|ir|compiler|backend)|rust\s+compiler|coverage[- ]guided\s+fuzzing|afl\+\+|libfuzzer|"
    r"java\s+bytecode|jvm\s+(?:compiler|runtime|jit)|maven|gradle|javac|openjdk|"
    r"cmakelists\.txt|cmake\s+build|c\+\+(?:17|20|23)\s+(?:implementation|compiler|library|parallel|stl)|"
    r"c\+\+\s+parallel\s+stl|pstl|std::execution|openmp\s+parallel)\b",
    re.I,
)


def list_profiles() -> list[dict]:
    return [asdict(p) for p in PROFILES.values()]


def is_valid(profile_id: str | None) -> bool:
    return bool(profile_id and profile_id in PROFILES)


def resolve(profile_id: str | None) -> RuntimeProfile:
    if profile_id and profile_id in PROFILES:
        return PROFILES[profile_id]
    return PROFILES[DEFAULT_PROFILE]


def recommend(text: str = "", findings: list[dict] | None = None) -> str:
    """논문 본문/초록과 사전 점검 결과로 적합한 실행 프로필 ID를 추천한다."""
    sample = (text or "")[:25000]
    if _FORMAL_HINT_RE.search(sample):
        return "formal-proof"
    if _CPP_RUST_JAVA_HINT_RE.search(sample):
        return "cpp-rust-java"
    for f in findings or []:
        if f.get("code") == "non_python_or_custom_cuda":
            joined = " ".join(f.get("matched") or [])
            if "형식 검증" in joined or "Z3" in joined:
                return "formal-proof"
            if "컴파일러" in joined or "Java" in joined or "C++" in joined:
                return "cpp-rust-java"
    return DEFAULT_PROFILE
