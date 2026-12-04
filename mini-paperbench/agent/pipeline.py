"""에이전트 P1~P5: 논문을 읽고 재현 코드를 쓴다(실행하지 않음, Code-Dev 방식).

P1 분석 → analysis.md
P2 설계 → plan.json (만들 파일 목록, JSON 스키마 출력)
P3 작성 → 파일마다 호출 1회, 코드 블록 1개만 받아 저장
P4 점검 → py_compile 문법 검사. 오류 파일은 다시 만들고, 참조됐지만 없는 모듈은 새로 만든다
P5 마무리 → requirements.txt, reproduce.sh, README.md

모든 중간 결과는 run 폴더에 저장한다. 다시 실행하면 이미 있는 결과는 건너뛴다.
모든 호출에서 논문(과 addendum)을 system 메시지에 둔다. claude-bridge는 system만 프롬프트 캐시에 걸리므로
첫 호출 뒤로는 논문을 캐시에서 읽는다. 호출마다 바뀌는 분석·설계·지금까지 쓴 파일·지시는 user 메시지 하나로 보낸다(agent/llm.py).
답 형식(JSON 스키마)이 있는 호출(P2, 수정 계획)은 형식이 프롬프트 맨 앞에 들어가서 그 호출만 캐시를 따로 쓴다.

사용: python -m agent.pipeline --run-id a1
"""
import argparse
import ast
import json
import py_compile
import re
import tempfile
import time
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field

from agent.llm import LLM, MAX_CALLS
from agent.run_check import add_missing_requirements
from safety.untrusted import CODE_NOTE, PAPER_NOTE, clean_text

SYSTEM = """You are an expert ML research engineer. Your job is to reproduce a research paper by writing a complete, runnable codebase.
You cannot run code or browse the web. You only have the paper (and its addendum, if given).
Write real, working implementations, not placeholders or TODOs. Follow the paper's details exactly (datasets, models, prompts, hyperparameters, metrics).

""" + PAPER_NOTE + "\n" + CODE_NOTE

MAX_FILES = 12  # P2가 제안할 수 있는 src 파일 수 상한
MAX_FIX_ROUNDS = 2  # P4 반복 횟수

PROFILE_RULES = {
    "pytorch-gpu": {
        "system_note": "",
        "plan_hint": "List the Python source files to write, at most {max_files}, all under src/.",
        "exts": (".py",),
        "root_files": (),
        "quick_hint": (
            "Keep the paper's exact defaults for full runs, and for any training/evaluation entrypoint also support "
            "a fast reduced-budget option (e.g., --quick or env QUICK=1) with tiny step/epoch counts and 1 seed, "
            "using vectorized PyTorch ops where equivalent so that the full suite in QUICK=1 finishes in 3 to 8 minutes on one GPU."
        ),
    },
    "cpp-rust-java": {
        "system_note": (
            "\n\nTarget execution environment (isolated offline CPU container — NO GPU, NO Internet):\n"
            "- Preinstalled toolchains: gcc/g++, clang, llvm, cmake, ninja, make, rustc/cargo (offline), default-jdk (javac/java), "
            "python3 (with numpy, scipy, matplotlib, pandas, pytest).\n"
            "- Write self-contained C/C++/Rust/Java/LLVM source and build files (e.g. CMakeLists.txt, Makefile, Cargo.toml, src/*) "
            "that compile and run completely offline without downloading external crates/jars/packages."
        ),
        "plan_hint": (
            "List the source and build files to write (at most {max_files}): build files at root if needed "
            "(CMakeLists.txt, Makefile, Cargo.toml) and implementation/test files under src/ "
            "(.c, .cc, .cpp, .cxx, .h, .hpp, .rs, .java, .py)."
        ),
        "exts": (".c", ".cc", ".cpp", ".cxx", ".h", ".hpp", ".rs", ".java", ".py", ".sh"),
        "root_files": ("CMakeLists.txt", "Makefile", "Cargo.toml", "build.gradle", "pom.xml"),
        "quick_hint": (
            "Ensure everything compiles cleanly offline with the preinstalled toolchain (cmake/make/g++/clang/cargo/javac) "
            "and supports QUICK=1 for a fast verification run (under 5 minutes on CPU)."
        ),
    },
    "formal-proof": {
        "system_note": (
            "\n\nTarget execution environment (isolated offline CPU container — NO GPU, NO Internet):\n"
            "- Preinstalled verification tools: Lean 4 (lean/lake), Coq (coqc), Z3 (z3 CLI + Python z3-solver), "
            "python3 (with numpy, scipy, matplotlib, pandas, pytest).\n"
            "- Write self-contained formalization/verification files (e.g. lakefile.lean, _CoqProject, Makefile, src/*.lean, src/*.v, src/*.smt2, src/*.py) "
            "that verify completely offline without fetching external packages from the network."
        ),
        "plan_hint": (
            "List the formal proof / solver and build files to write (at most {max_files}): project files at root if needed "
            "(lakefile.lean, lakefile.toml, _CoqProject, Makefile) and source/proof files under src/ "
            "(.lean, .v, .smt2, .py)."
        ),
        "exts": (".lean", ".v", ".smt2", ".py", ".sh"),
        "root_files": ("lakefile.lean", "lakefile.toml", "lean-toolchain", "_CoqProject", "Makefile"),
        "quick_hint": (
            "Ensure every theorem, lemma, or SMT check verifies cleanly offline with lean/lake, coqc, or z3 "
            "without downloading external libraries (avoid sorry/Admitted unless explicitly documented), and finishes within 5 minutes."
        ),
    },
}


class PlannedFile(BaseModel):
    path: str = Field(description="Path relative to the submission root (e.g. under src/, or a root build file when using a non-Python profile)")
    purpose: str = Field(description="What this file implements, with the concrete paper details it must follow")


class Plan(BaseModel):
    files: list[PlannedFile]


def extract_block(text: str) -> str:
    """응답에서 파일 내용을 꺼낸다. 전체가 ``` 로 감싸져 있으면 바깥 울타리만 벗긴다(README 안의 코드 블록 보호)."""
    s = text.strip()
    if s.startswith("```"):
        body = s.split("\n", 1)[1] if "\n" in s else ""
        end = body.rfind("```")
        return (body[:end] if end != -1 else body).rstrip() + "\n"
    m = re.search(r"```[^\n]*\n(.*?)```", s, re.S)
    return (m.group(1) if m else s).rstrip() + "\n"


class Agent:
    def __init__(self, run_dir: Path, paper_md: str, addendum: str | None, profile: str = "pytorch-gpu"):
        self.run_dir = run_dir
        self.sub = run_dir / "submission"
        self.sub.mkdir(parents=True, exist_ok=True)
        self.paper_md = clean_text(paper_md)[0]  # 안 보이는 문자를 지운다(safety/untrusted.py)
        self.addendum = clean_text(addendum)[0] if addendum else addendum
        self.profile = profile if profile in PROFILE_RULES else "pytorch-gpu"
        self.rules = PROFILE_RULES[self.profile]
        self.llm = LLM(run_dir)

    # 모든 호출의 앞부분: system 하나에 지시 + 논문 + addendum (호출마다 같아서 캐시에서 읽는다)
    def _prefix(self) -> list[dict]:
        text = f"{SYSTEM}{self.rules['system_note']}\n\nThe paper is below:\n<paper>\n{self.paper_md}\n</paper>"
        if self.addendum:
            text += f"\n\nThe addendum below clarifies the paper and the scope of the reproduction. Follow it:\n<addendum>\n{self.addendum}\n</addendum>"
        return [{"role": "system", "content": text}]

    def _context(self) -> list[dict]:
        """P2 이후 호출의 공통 맥락: 분석 + 설계 + 지금까지 쓴 파일. 분석이 없으면(에이전트가 쓰지 않은 제출물을 고칠 때) 뺀다."""
        msgs = []
        if (self.run_dir / "analysis.md").exists():
            msgs.append({"role": "user", "content": f"Your analysis of the paper:\n<analysis>\n{(self.run_dir / 'analysis.md').read_text()}\n</analysis>"})
        plan_path = self.run_dir / "plan.json"
        if plan_path.exists():
            msgs.append({"role": "user", "content": f"The planned files:\n<plan>\n{plan_path.read_text()}\n</plan>"})
        files = sorted(p for p in self.sub.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
        if files:
            body = "\n\n".join(f"<FILE:{p.relative_to(self.sub)}>\n{p.read_text()}\n</FILE:{p.relative_to(self.sub)}>" for p in files)
            msgs.append({"role": "user", "content": f"Files written so far:\n<files>\n{body}\n</files>"})
        return msgs

    def log(self, msg: str) -> None:
        print(f"[{self.llm.calls_so_far():2d}/{MAX_CALLS} calls] {msg}", flush=True)

    # ---------- P1 ----------
    def p1_analyze(self) -> None:
        out = self.run_dir / "analysis.md"
        if out.exists():
            return self.log("P1 skip (analysis.md exists)")
        text = self.llm.chat("P1", self._prefix() + [{"role": "user", "content": """Analyze the paper for reproduction. Write a markdown document with these sections:
1. Core contributions (what must be reproduced)
2. Methods: each method/algorithm step by step, with exact formulas and parameters
3. Experimental setup: datasets (names, splits, sizes), models, prompts, sampling settings, hyperparameters
4. Evaluation: metrics and how results are computed and reported (which tables/figures)
5. Components of a codebase that reproduces this
Be concrete and complete. Output only the markdown."""}])
        out.write_text(text)
        self.log("P1 done → analysis.md")

    # ---------- P2 ----------
    def p2_plan(self) -> None:
        out = self.run_dir / "plan.json"
        if out.exists():
            return self.log("P2 skip (plan.json exists)")
        plan_hint = self.rules["plan_hint"].format(max_files=MAX_FILES)
        text = self.llm.chat("P2", self._prefix() + self._context() + [{"role": "user", "content": f"""Design the codebase. {plan_hint}
Each file's purpose must name the concrete details it implements (datasets, models, parameters, methods, proofs, or build targets).
Do not include README.md, reproduce.sh or requirements.txt; they are written later.
Order the files so that a file comes after the files it imports."""}],
            response_format={"type": "json_schema", "json_schema": {"name": "plan", "schema": Plan.model_json_schema()}})
        (self.run_dir / "plan_raw.json").write_text(text)
        plan = Plan.model_validate_json(text)
        root_allowed = set(self.rules["root_files"])
        exts = self.rules["exts"]
        files = []
        for f in plan.files:
            f.path = f.path.strip().lstrip("./")
            if f.path not in root_allowed and not f.path.startswith("src/"):
                f.path = "src/" + f.path
            parts = PurePosixPath(f.path).parts
            if ".." in parts or "\\" in f.path:  # 제출물 폴더 밖으로 나가는 경로는 버린다
                continue
            if f.path in root_allowed or f.path.endswith(exts):
                files.append(f)
        files = files[:MAX_FILES]
        if not files:
            raise RuntimeError(f"P2 produced no usable files; see {self.run_dir / 'plan_raw.json'}")
        out.write_text(json.dumps({"files": [f.model_dump() for f in files]}, indent=1))
        self.log(f"P2 done → plan.json ({len(files)} files)")

    # ---------- P3 ----------
    def _write_file(self, step: str, path: str, instruction: str) -> None:
        text = self.llm.chat(step, self._prefix() + self._context() + [{"role": "user", "content": f"""{instruction}

Write the complete file `{path}`.
Respond with exactly ONE fenced code block containing the whole file, and nothing else."""}])
        target = self.sub / path
        if not target.resolve().is_relative_to(self.sub.resolve()):
            raise RuntimeError(f"refusing to write outside the submission folder: {path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(extract_block(text))

    def p3_write(self) -> None:
        plan = json.loads((self.run_dir / "plan.json").read_text())
        quick_hint = self.rules["quick_hint"]
        for f in plan["files"]:
            if (self.sub / f["path"]).exists():
                continue
            self._write_file("P3", f["path"], f"Purpose of this file: {f['purpose']}\n\n{quick_hint}")
            self.log(f"P3 wrote {f['path']}")

    # ---------- P4 ----------
    def _compile_errors(self) -> dict[str, str]:
        """py_compile로 문법 검사. .pyc는 임시 파일에 써서 제출물에 __pycache__가 생기지 않게 한다."""
        errors = {}
        with tempfile.TemporaryDirectory() as tmp:
            for p in sorted(self.sub.rglob("*.py")):
                try:
                    py_compile.compile(str(p), cfile=str(Path(tmp) / "x.pyc"), doraise=True)
                except py_compile.PyCompileError as e:
                    errors[str(p.relative_to(self.sub))] = str(e)[-1500:]
        return errors

    def _missing_modules(self) -> dict[str, str]:
        """src 안에서 import했는데 파일이 없는 로컬 모듈 → {경로: 참조한 파일}."""
        existing = {str(p.relative_to(self.sub)) for p in self.sub.rglob("*.py")}
        local_stems = {Path(p).stem for p in existing} | {
            Path(f["path"]).stem for f in json.loads((self.run_dir / "plan.json").read_text())["files"]}
        missing = {}
        for p in self.sub.rglob("*.py"):
            try:
                tree = ast.parse(p.read_text())
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.ImportFrom) and node.module == "src":
                    names += [a.name for a in node.names]  # from src import x
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.level > 0 or node.module.split(".")[0] in ("src", *local_stems):
                        names.append(node.module.removeprefix("src."))
                elif isinstance(node, ast.Import):
                    names += [a.name.removeprefix("src.") for a in node.names if a.name.split(".")[0] == "src"]
                for name in names:
                    path = "src/" + name.replace(".", "/") + ".py"
                    if name and path not in existing and not (self.sub / path).with_suffix("").is_dir():
                        missing.setdefault(path, str(p.relative_to(self.sub)))
        return missing

    def p4_check(self) -> dict:
        report = {"rounds": []}
        for _ in range(MAX_FIX_ROUNDS):
            errors, missing = self._compile_errors(), self._missing_modules()
            report["rounds"].append({"compile_errors": list(errors), "missing": list(missing)})
            if not errors and not missing:
                break
            for path, err in errors.items():
                self._write_file("P4", path, f"The current version of `{path}` fails `python -m py_compile` with:\n{err}\nFix it. Keep everything else the same.")
                self.log(f"P4 fixed {path}")
            for path, ref in missing.items():
                self._write_file("P4", path, f"`{ref}` imports from `{path}`, but this file does not exist. Implement it, providing every name that the other files import from it.")
                self.log(f"P4 added {path}")
        final = self._compile_errors()
        report["final_compile_errors"] = list(final)
        report["final_missing"] = list(self._missing_modules())
        self.log(f"P4 done: compile errors={len(final)}, missing={len(report['final_missing'])}")
        return report

    # ---------- P5 ----------
    def p5_finish(self) -> None:
        manifest_rule = (
            "Start the script with `set -euo pipefail` and do NOT silently swallow failures with `|| true` on core experiments. "
            "Write all result tables, figures, and verification logs under results/, and write results/manifest.json "
            "as `{\"experiments\": [{\"name\": ..., \"status\": \"ok\"|\"failed\", \"artifacts\": [...]}]}`."
        )
        if self.profile == "cpp-rust-java":
            repro_instr = (
                "Write a bash script that builds and runs the full C++/Rust/Java/LLVM reproduction completely offline "
                "(using preinstalled cmake/make/g++/clang/cargo/javac — do NOT invoke pip or network downloads). "
                "Support QUICK=1 for a fast verification run (under 5 minutes on CPU). " + manifest_rule
            )
            tasks = [("reproduce.sh", repro_instr), ("README.md", "Write a README: what the paper is, how the codebase is organized, how to build and run reproduce.sh offline, and which results each target reproduces.")]
        elif self.profile == "formal-proof":
            repro_instr = (
                "Write a bash script that checks all formal proofs / SMT verification tasks completely offline "
                "(using preinstalled lean/lake, coqc, or z3 — do NOT invoke pip or network downloads). "
                "Support QUICK=1 if applicable and finish within 5 minutes on CPU. " + manifest_rule
            )
            tasks = [("reproduce.sh", repro_instr), ("README.md", "Write a README: what the paper is, which theorems/properties are formalized, how to run reproduce.sh offline, and what verification output is produced.")]
        else:
            tasks = [
                ("requirements.txt", "List the pip packages (with versions where important) needed by the code in src/."),
                ("reproduce.sh", "Write a bash script that installs requirements and runs the full reproduction end to end, producing all results (tables) in the paper. It must use the code in src/. Assume API keys are provided as environment variables. "
                                 "Also support a reduced-budget mode when the environment variable QUICK=1 is set: run every experiment and produce all expected output files, "
                                 "but use tiny budgets (1 seed, very few steps/epochs, minimal sweep grids) so that the ENTIRE script finishes strictly in 3 to 8 minutes total on a single GPU (never close to 30 minutes). "
                                 + manifest_rule),
                ("README.md", "Write a README: what the paper is, how the code is organized (each file in src/), how to run reproduce.sh, and which paper results each part reproduces."),
            ]
        for path, instruction in tasks:
            if (self.sub / path).exists():
                continue
            self._write_file("P5", path, instruction)
            self.log(f"P5 wrote {path}")
        if self.profile not in ("cpp-rust-java", "formal-proof"):
            # LLM이 쓴 requirements.txt를 코드의 import와 맞춘다(빠진 패키지는 오프라인 GPU 실행에서 실패한다)
            added = add_missing_requirements(self.sub)
            if added:
                self.log(f"P5 requirements.txt: added packages imported by the code but not listed: {added}")
        (self.sub / "reproduce.sh").chmod(0o755)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--paper-dir", default="data/papers/semantic-self-consistency")
    ap.add_argument("--profile", default="pytorch-gpu")
    args = ap.parse_args()

    run_dir = Path("data/agent_runs") / args.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    # PaperBench와 같이 addendum.md는 에이전트에게 준다. judge.addendum.md는 judge 전용이라 주지 않는다.
    paper_dir = Path(args.paper_dir)
    addendum = (paper_dir / "addendum.md").read_text() if (paper_dir / "addendum.md").exists() else None
    agent = Agent(run_dir, (paper_dir / "paper.md").read_text(), addendum, profile=args.profile)

    t = time.time()
    agent.p1_analyze()
    agent.p2_plan()
    agent.p3_write()
    p4 = agent.p4_check()
    agent.p5_finish()
    elapsed = time.time() - t

    # 기록: 재시작해도 calls.jsonl은 누적되므로 호출·토큰은 전체 run 기준이다
    calls = [json.loads(l) for l in (run_dir / "calls.jsonl").open()] if (run_dir / "calls.jsonl").exists() else []
    by_step: dict[str, dict] = {}
    for c in calls:
        s = by_step.setdefault(c["step"], {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "sec": 0.0})
        for key in ("input_tokens", "output_tokens", "cached_tokens", "sec"):
            s[key] += c[key]
        s["calls"] += 1
    result = {
        "run_id": args.run_id,
        "model": agent.llm.model,
        "paper_dir": str(paper_dir),
        "used_addendum": addendum is not None,
        "calls": len(calls),
        "call_limit": MAX_CALLS,
        "input_tokens": sum(c["input_tokens"] for c in calls),
        "output_tokens": sum(c["output_tokens"] for c in calls),
        "cached_tokens": sum(c["cached_tokens"] for c in calls),
        "llm_sec": round(sum(c["sec"] for c in calls), 1),
        "wall_sec_last_invocation": round(elapsed, 1),
        "by_step": by_step,
        "truncated_outputs": sum(1 for c in calls if c["finish_reason"] == "length"),
        "p4": p4,
        "submission_dir": str(agent.sub),
        "files": sorted(str(p.relative_to(agent.sub)) for p in agent.sub.rglob("*") if p.is_file() and "__pycache__" not in p.parts),
    }
    out = Path("results") / f"agent_run_{args.run_id}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    print(json.dumps({k: v for k, v in result.items() if k not in ("by_step", "p4")}, ensure_ascii=False, indent=1))
    print(f"saved {out}")


if __name__ == "__main__":
    main()
