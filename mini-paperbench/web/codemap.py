"""코드 지도: 에이전트가 만든 코드(제출물 폴더)의 구조를 읽어 그림으로 그릴 자료를 만든다.

- 코드는 실행하지 않는다. Python은 ast로 읽기만 하고, 그 밖의 언어는 줄 수와 #include만 본다.
- 만든 코드는 믿을 수 없는 입력이라 분석은 별도 프로세스에서 시간·메모리 한도를 걸고 돌린다(analyze_job).
- 화살표 방향은 '가져다 쓰는 파일 → 쓰이는 파일'. reproduce.sh 같은 시작점이 왼쪽에 온다.
- LLM을 부르지 않는다. 파일 역할 설명은 에이전트가 설계 단계(P2)에서 남긴 plan.json을 그대로 보여 준다.
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import stat
import threading
import tokenize
from collections import OrderedDict
from pathlib import Path, PurePosixPath

MAX_FILES = 300                 # 이보다 많으면 앞에서부터 자르고 truncated로 알린다
MAX_FILE_BYTES = 512 * 1024     # 파일 하나
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_SYMBOLS = 200               # 파일 하나에서 모을 함수·클래스 수
MAX_TOTAL_SYMBOLS = 3000        # 전체(화면과 캐시가 너무 커지지 않게)
MAX_EDGES = 2000
MAX_DIRS = 2000                 # 폴더를 이보다 많이 돌지 않는다
MAX_OUTPUT_BYTES = 6 * 1024 * 1024
TIMEOUT_SEC = 20
MAX_PARALLEL = int(os.environ.get("CODEMAP_PARALLEL", "2"))   # 웹 Pod 하나에서 동시에 도는 분석 수
CODE_EXTS = {".py": "Python", ".sh": "Shell", ".c": "C", ".h": "C", ".cc": "C++", ".cpp": "C++", ".hpp": "C++",
             ".cu": "CUDA", ".rs": "Rust", ".java": "Java", ".lean": "Lean", ".v": "Coq", ".smt2": "SMT",
             ".js": "JavaScript", ".ts": "TypeScript", ".go": "Go", ".jl": "Julia", ".r": "R", ".m": "MATLAB"}
OTHER_EXTS = {".md": "Markdown", ".txt": "Text", ".toml": "TOML", ".cfg": "Config", ".ini": "Config",
              ".yaml": "YAML", ".yml": "YAML", ".json": "JSON"}
ENTRY_NAMES = {"reproduce.sh", "run.sh", "main.py", "__main__.py", "Makefile", "CMakeLists.txt"}
_RUN_PY = re.compile(r"\bpython[0-9.]*\s+(?:-[uOB]+\s+)*(?:-m\s+([A-Za-z_][\w.]*)|([\w./-]+\.py))")
_INCLUDE = re.compile(r'^\s*#\s*include\s+"([^"]+)"', re.M)


def _shown(rel: PurePosixPath) -> bool:
    return not any(part.startswith(".") or part == "__pycache__" for part in rel.parts)


def _lang(name: str) -> tuple[str, bool]:
    if name in ("Makefile", "CMakeLists.txt"):
        return "Build", True
    ext = os.path.splitext(name)[1].lower()
    if ext in CODE_EXTS:
        return CODE_EXTS[ext], True
    return OTHER_EXTS.get(ext, "기타"), False


def list_files(sub: Path) -> tuple[list[tuple[str, Path, int]], bool]:
    """보여 줄 일반 파일만(심볼릭 링크·숨김 파일 제외, 폴더 밖으로 나가는 경로 제외). (상대 경로, 실제 경로, 크기)"""
    root = sub.resolve()
    out: list[tuple[str, Path, int]] = []
    truncated = False
    ndirs = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        ndirs += 1
        if ndirs > MAX_DIRS:
            truncated = True
            break
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "__pycache__"
                             and not os.path.islink(os.path.join(dirpath, d)))
        for name in sorted(filenames):
            p = Path(dirpath) / name
            rel = PurePosixPath(p.relative_to(root).as_posix())
            if not _shown(rel) or p.is_symlink():
                continue
            try:
                st = p.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):   # 링크, 장치, 파이프 등은 건너뛴다
                continue
            if len(out) >= MAX_FILES:
                truncated = True
                break
            out.append((rel.as_posix(), p, st.st_size))
        if truncated:
            break
    out.sort(key=lambda t: t[0])
    return out, truncated


def fingerprint(sub: Path, plan_path: Path | None) -> str:
    """캐시 열쇠: 파일 경로·크기·수정 시각을 모두 넣는다(지운 파일, 오래된 파일 수정도 알아챈다)."""
    h = hashlib.sha256()
    files, _ = list_files(sub)
    for rel, p, size in files:
        try:
            h.update(f"{rel}\0{size}\0{p.lstat().st_mtime_ns}\n".encode())
        except OSError:
            pass
    h.update(_read_plan_bytes(plan_path))
    return h.hexdigest()


def _read_plan_bytes(plan_path: Path | None) -> bytes:
    """plan.json은 정해진 크기까지만 읽는다. 없거나 링크이거나 못 읽으면 빈 값."""
    try:
        if plan_path and stat.S_ISREG(plan_path.lstat().st_mode):
            with open(plan_path, "rb") as f:
                return f.read(MAX_FILE_BYTES)
    except OSError:
        pass
    return b""


def _purposes(plan_path: Path | None) -> dict[str, str]:
    """에이전트 설계(plan.json)의 파일별 역할. 형식이 틀리면 없는 것으로 본다."""
    try:
        doc = json.loads(_read_plan_bytes(plan_path) or b"{}")
    except (ValueError, RecursionError):
        return {}
    files = doc.get("files") if isinstance(doc, dict) else None
    if not isinstance(files, list):
        return {}
    out = {}
    for f in files[:MAX_FILES]:
        if isinstance(f, dict) and isinstance(f.get("path"), str) and isinstance(f.get("purpose"), str):
            path = f["path"].strip()
            while path.startswith("./"):
                path = path[2:]
            out[path] = f["purpose"][:600]
    return out


# ---------------- Python ----------------

def _module_names(rel: str, roots: list[str]) -> list[str]:
    """src/models/net.py → ['src.models.net', 'models.net'] (src/가 sys.path에 들어가는 경우까지)."""
    parts = list(PurePosixPath(rel).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    names = []
    for root in roots:
        rp = list(PurePosixPath(root).parts) if root else []
        if parts[:len(rp)] == rp and len(parts) > len(rp):
            names.append(".".join(parts[len(rp):]))
    return names


class _PyFile:
    def __init__(self, rel: str, tree: ast.Module):
        self.rel, self.tree = rel, tree
        self.doc = (ast.get_docstring(tree) or "").strip().split("\n")[0][:200]
        self.main = False
        self.imports: list[tuple[str, int, str | None]] = []   # (모듈, 상대 수준, 가져온 이름)
        self.symbols: list[dict] = []
        self.alias: dict[str, tuple[str, int, str | None]] = {}  # 이 파일에서 쓰는 이름 → 가져온 곳


def _parse_py(rel: str, data: bytes) -> _PyFile:
    enc = tokenize.detect_encoding(io.BytesIO(data).readline)[0]   # PEP 263 인코딩 선언을 따른다
    text = data.decode(enc, errors="replace")
    tree = ast.parse(text, filename=rel)
    pf = _PyFile(rel, tree)

    def note_import(node: ast.AST, alias: dict) -> None:
        if isinstance(node, ast.Import):
            for a in node.names:
                pf.imports.append((a.name, 0, None))
                if a.asname:                      # import a.b as m → m은 a.b
                    alias[a.asname] = (a.name, 0, None)
                else:                             # import a.b → 이 파일에서 쓰는 이름은 a
                    top = a.name.split(".")[0]
                    alias[top] = (top, 0, None)
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name == "*":
                    pf.imports.append((node.module or "", node.level, None))
                    continue
                pf.imports.append((node.module or "", node.level, a.name))
                alias[a.asname or a.name] = (node.module or "", node.level, a.name)

    def own_nodes(root: ast.AST):
        """root 안의 노드. 안쪽 함수·클래스 정의 속으로는 들어가지 않는다."""
        stack = list(ast.iter_child_nodes(root))
        while stack:
            n = stack.pop()
            yield n
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                stack.extend(ast.iter_child_nodes(n))

    for node in own_nodes(tree):                  # 모듈 수준 import(if/try 안 포함)
        note_import(node, pf.alias)
        if isinstance(node, ast.If) and _is_main_guard(node.test):
            pf.main = True
    for node in ast.walk(tree):                   # 함수 안 import도 파일 사이 연결로는 센다
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for n in own_nodes(node):
                note_import(n, {})

    def calls_in(fn: ast.AST) -> list[tuple[str, dict]]:
        local: dict = {}
        names = []
        for n in own_nodes(fn):
            note_import(n, local) if isinstance(n, (ast.Import, ast.ImportFrom)) else None
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Name):
                    names.append(f.id)
                elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                    names.append(f"{f.value.id}.{f.attr}")
        return [(c, local) for c in dict.fromkeys(names)][:60]

    def add(node: ast.AST, kind: str, owner: str = "") -> None:
        if len(pf.symbols) >= MAX_SYMBOLS:
            return
        args = [a.arg for a in node.args.args] if hasattr(node, "args") and isinstance(node.args, ast.arguments) else []
        if owner and args[:1] in (["self"], ["cls"]):
            args = args[1:]
        pf.symbols.append({"name": f"{owner}.{node.name}" if owner else node.name, "kind": kind,
                           "line": node.lineno, "args": args[:8],
                           "doc": (ast.get_docstring(node) or "").strip().split("\n")[0][:160],
                           "raw_calls": calls_in(node) if kind != "class" else []})

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add(node, "function")
        elif isinstance(node, ast.ClassDef):
            add(node, "class")
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    add(sub, "method", node.name)
    return pf


def _is_main_guard(test: ast.AST) -> bool:
    return (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and test.left.id == "__name__"
            and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
            and isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value == "__main__")


def _resolve_py(pf: _PyFile, module: str, level: int, name: str | None,
                index: dict[str, set[str]], paths: set[str]) -> str | None:
    """import를 프로젝트 파일 하나로 푼다. 후보가 둘 이상이면(이름이 겹치면) 풀지 않는다."""
    if level:
        base = list(PurePosixPath(pf.rel).parent.parts)
        if level > 1:
            if level - 1 > len(base):
                return None
            base = base[:len(base) - (level - 1)]
        parts = base + (module.split(".") if module else [])
        cands = []
        if name:
            cands.append(parts + [name])
        cands.append(parts)
        for c in cands:
            for p in ("/".join(c) + ".py", "/".join(c + ["__init__.py"])):
                if c and p in paths:
                    return p
        return None
    full = [f"{module}.{name}"] if name else []   # from a import b: 하위 모듈 a.b가 있으면 그것, 아니면 a
    full.append(module)
    for dotted in full:                           # 이름이 정확히 맞는 모듈만(없는 a.missing을 a로 잇지 않는다)
        hit = index.get(dotted)
        if hit:
            return next(iter(hit)) if len(hit) == 1 else None
    return None


# ---------------- 분석 ----------------

def analyze(sub: Path, plan_path: Path | None = None) -> dict:
    sub = sub.resolve()
    files, truncated = list_files(sub)
    purposes = _purposes(plan_path)
    paths = {rel for rel, _, _ in files}
    roots = [""] + (["src"] if any(r.startswith("src/") for r in paths) else [])
    index: dict[str, set[str]] = {}
    for rel in paths:
        if rel.endswith(".py"):
            for m in _module_names(rel, roots):
                index.setdefault(m, set()).add(rel)

    nodes, py, raw = [], {}, {}
    budget = MAX_TOTAL_BYTES
    for rel, p, size in files:
        lang, is_code = _lang(PurePosixPath(rel).name)
        node = {"path": rel, "lang": lang, "code": is_code, "lines": 0, "doc": "", "purpose": purposes.get(rel, ""),
                "status": "ok", "entry": PurePosixPath(rel).name in ENTRY_NAMES, "symbols": []}
        nodes.append(node)
        if size > MAX_FILE_BYTES or size > budget:
            node["status"] = "too_big"
            continue
        try:
            with open(p, "rb") as fh:           # 연 뒤에도 목록을 만들 때 본 그 일반 파일인지 다시 본다
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode) or not os.path.samestat(st, os.lstat(p)):
                    node["status"] = "skipped"
                    continue
                data = fh.read(MAX_FILE_BYTES + 1)
        except OSError:
            node["status"] = "skipped"
            continue
        budget -= len(data)
        node["lines"] = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        raw[rel] = data
        if rel.endswith(".py"):
            try:
                pf = _parse_py(rel, data)
            except (SyntaxError, ValueError, RecursionError, MemoryError, UnicodeError, LookupError):
                node["status"] = "parse_failed"
                continue
            py[rel] = pf
            node["doc"], node["entry"] = pf.doc, node["entry"] or pf.main
        elif is_code and lang not in ("Shell", "Build", "C", "C++", "CUDA"):
            node["status"] = "unsupported"

    edges: dict[tuple[str, str], str] = {}
    for rel, pf in py.items():
        for module, level, name in pf.imports:
            t = _resolve_py(pf, module, level, name, index, paths)
            if t and t != rel:
                edges[(rel, t)] = "import"
    for rel, data in raw.items():
        name = PurePosixPath(rel).name
        if rel.endswith(".sh") or name == "Makefile":
            for m in _RUN_PY.finditer(data.decode("utf-8", "replace")):
                t = None
                if m.group(1):
                    hit = index.get(m.group(1)) or set()
                    if len(hit) == 1 and next(iter(hit)).endswith("__init__.py"):   # python -m pkg → pkg/__main__.py
                        main = next(iter(hit))[: -len("__init__.py")] + "__main__.py"
                        hit = {main} if main in paths else hit
                    t = next(iter(hit)) if len(hit) == 1 else None
                else:
                    cand = m.group(2).lstrip("./")
                    base = str(PurePosixPath(rel).parent)
                    for c in (cand, f"{base}/{cand}" if base != "." else cand, f"src/{cand}"):
                        if c in paths:
                            t = c
                            break
                if t and t != rel:
                    edges[(rel, t)] = "run"
        elif PurePosixPath(rel).suffix.lower() in (".c", ".h", ".cc", ".cpp", ".hpp", ".cu"):
            for inc in _INCLUDE.findall(data.decode("utf-8", "replace")):
                base = PurePosixPath(rel).parent
                for c in (str(base / inc), inc, f"include/{inc}", f"src/{inc}"):
                    c = os.path.normpath(c).replace("\\", "/")
                    if c in paths and c != rel:
                        edges[(rel, c)] = "include"
                        break

    # 함수가 부르는 프로젝트 함수(확실히 알 수 있는 것만: 같은 파일, from x import f, import x as m → m.f)
    defined = {rel: {s["name"] for s in pf.symbols} for rel, pf in py.items()}
    by_path = {n["path"]: n for n in nodes}
    nsym = 0
    for rel, pf in py.items():
        if nsym + len(pf.symbols) > MAX_TOTAL_SYMBOLS:
            pf.symbols = pf.symbols[: max(0, MAX_TOTAL_SYMBOLS - nsym)]
            truncated = True
        nsym += len(pf.symbols)
        for s in pf.symbols:
            found = []
            for c, local in s.pop("raw_calls"):
                head, _, attr = c.partition(".")
                if not attr and c not in local and c in defined[rel] and c != s["name"]:
                    found.append({"file": rel, "name": c})
                    continue
                src = local.get(head) or pf.alias.get(head)
                if not src:
                    continue
                target = _resolve_py(pf, *src, index, paths)
                fn = attr if attr else src[2]
                if target and target in defined and fn and fn in defined[target]:
                    found.append({"file": target, "name": fn})
            s["calls"] = found[:30]
        by_path[rel]["symbols"] = pf.symbols

    code_paths = {n["path"] for n in nodes if n["code"]}
    edge_list = [{"s": s, "t": t, "kind": k} for (s, t), k in sorted(edges.items())
                 if s in code_paths and t in code_paths][:MAX_EDGES]
    code = [n for n in nodes if n["code"]]
    langs: dict[str, int] = {}
    for n in code:
        langs[n["lang"]] = langs.get(n["lang"], 0) + n["lines"]
    total = sum(langs.values()) or 1
    stats = {"files": len(nodes), "code_files": len(code), "lines": sum(n["lines"] for n in code),
             "symbols": sum(len(n["symbols"]) for n in nodes),
             "calls": sum(len(s.get("calls", [])) for n in nodes for s in n["symbols"]),
             "edges": len(edge_list), "entries": sum(1 for n in code if n["entry"]),
             "langs": " · ".join(f"{k} {round(100 * v / total)}%" for k, v in sorted(langs.items(), key=lambda kv: -kv[1])[:3])}
    return {"files": nodes, "edges": edge_list, "truncated": truncated, "stats": stats,
            "layout": layout(nodes, edge_list), "order": reading_order(nodes, edge_list)}


# ---------------- 배치 ----------------

def _scc(names: list[str], succ: dict[str, list[str]]) -> dict[str, int]:
    """강하게 연결된 묶음(서로 import하는 파일들)을 하나로 본다(Tarjan, 반복 버전)."""
    index, low, comp, stack, on = {}, {}, {}, [], set()
    counter, ncomp = 0, 0
    for root in names:
        if root in index:
            continue
        work = [(root, 0)]
        while work:
            v, i = work.pop()
            if i == 0:
                index[v] = low[v] = counter
                counter += 1
                stack.append(v)
                on.add(v)
            nxt = succ.get(v, [])
            if i < len(nxt):
                work.append((v, i + 1))
                w = nxt[i]
                if w not in index:
                    work.append((w, 0))
                elif w in on:
                    low[v] = min(low[v], index[w])
                continue
            if low[v] == index[v]:
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp[w] = ncomp
                    if w == v:
                        break
                ncomp += 1
            if work:
                u = work[-1][0]
                low[u] = min(low[u], low[v])
    return comp


NODE_W, NODE_H, GAP_X, GAP_Y = 210, 50, 90, 16


def layout(nodes: list[dict], edges: list[dict]) -> dict:
    """왼쪽 → 오른쪽 층 배치. 시작점(아무도 부르지 않는 파일)이 왼쪽, 바탕 코드가 오른쪽."""
    names = [n["path"] for n in nodes if n["code"]]
    keep = set(names)
    succ: dict[str, list[str]] = {n: [] for n in names}
    for e in edges:
        if e["s"] in keep and e["t"] in keep:
            succ[e["s"]].append(e["t"])
    comp = _scc(names, succ)
    csucc: dict[int, set[int]] = {}
    cin: dict[int, int] = {c: 0 for c in comp.values()}
    for s, ts in succ.items():
        for t in ts:
            a, b = comp[s], comp[t]
            if a != b and b not in csucc.setdefault(a, set()):
                csucc[a].add(b)
                cin[b] += 1
    level = {c: 0 for c in cin}
    queue = [c for c, d in cin.items() if d == 0]
    while queue:                                  # 가장 긴 경로로 층을 정한다(묶음 그래프는 순환이 없다)
        c = queue.pop()
        for d in csucc.get(c, ()):
            level[d] = max(level[d], level[c] + 1)
            cin[d] -= 1
            if cin[d] == 0:
                queue.append(d)
    connected = {e["s"] for e in edges} | {e["t"] for e in edges}
    entry = {n["path"] for n in nodes if n["entry"]}
    cols: dict[int, list[str]] = {}
    lone = []
    for n in names:
        if n in connected or n in entry:
            cols.setdefault(level[comp[n]], []).append(n)
        else:
            lone.append(n)
    if lone:
        cols[(max(cols) + 1) if cols else 0] = lone
    pos: dict[str, float] = {}
    preds: dict[str, list[str]] = {}
    for s, ts in succ.items():
        for t in ts:
            preds.setdefault(t, []).append(s)
    for c in sorted(cols):                       # 앞 층에서 부르는 파일들 높이의 평균 순으로 놓아 선이 덜 꼬이게
        col = cols[c]
        col.sort(key=lambda n: (sum(pos[p] for p in preds.get(n, []) if p in pos) /
                                max(1, len([p for p in preds.get(n, []) if p in pos])) if any(p in pos for p in preds.get(n, [])) else 1e9, n))
        for i, n in enumerate(col):
            pos[n] = i
    out, height = {}, 0
    for c, col in cols.items():
        for i, n in enumerate(col):
            out[n] = {"x": 20 + c * (NODE_W + GAP_X), "y": 20 + i * (NODE_H + GAP_Y)}
        height = max(height, 20 + len(col) * (NODE_H + GAP_Y))
    width = 20 + len(cols) * (NODE_W + GAP_X)
    return {"pos": out, "w": max(width, 400), "h": max(height + 10, 200), "node_w": NODE_W, "node_h": NODE_H,
            "lone_col": (max(cols) if lone else None)}


def reading_order(nodes: list[dict], edges: list[dict]) -> list[str]:
    """추천 읽기 순서: 시작점에서 출발해 부르는 순서대로(넓이 우선), 나머지는 줄 수가 많은 순."""
    succ: dict[str, list[str]] = {}
    for e in edges:
        succ.setdefault(e["s"], []).append(e["t"])
    code = [n for n in nodes if n["code"]]
    starts = [n["path"] for n in code if n["entry"]] or [n["path"] for n in code if not any(e["t"] == n["path"] for e in edges)][:3]
    seen, out, queue = set(), [], list(starts)
    while queue and len(out) < 12:
        n = queue.pop(0)
        if n in seen:
            continue
        seen.add(n)
        out.append(n)
        queue.extend(sorted(succ.get(n, [])))
    rest = sorted((n for n in code if n["path"] not in seen), key=lambda n: -n["lines"])
    return out + [n["path"] for n in rest][: max(0, 12 - len(out))]


# ---------------- 별도 프로세스에서 돌리기 + 캐시 ----------------

_CACHE: OrderedDict[str, dict] = OrderedDict()
_CACHE_MAX = 32
_cache_lock = threading.Lock()
_key_locks: dict[str, threading.Lock] = {}
_slots = threading.BoundedSemaphore(max(1, MAX_PARALLEL))


def _limits() -> None:  # pragma: no cover - 리눅스 자식 프로세스에서만 부른다
    try:
        import resource
    except ImportError:
        return
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (TIMEOUT_SEC, TIMEOUT_SEC + 1))


def analyze_job(sub: Path, plan_path: Path | None) -> dict:
    """캐시를 먼저 보고, 없으면 별도 프로세스(메모리·CPU·시간 한도)에서 분석한다. 실패하면 {'error': ...}."""
    if not sub.is_dir():
        return {"error": "아직 만든 코드가 없습니다"}
    sub = sub.resolve()
    plan_path = plan_path.resolve() if plan_path else None
    key = f"{sub}|{fingerprint(sub, plan_path)}"
    with _cache_lock:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
        lock = _key_locks.setdefault(key, threading.Lock())
    with lock:                                    # 같은 코드를 여러 요청이 동시에 분석하지 않는다
        with _cache_lock:
            if key in _CACHE:
                return _CACHE[key]
        data = _run_child(sub, plan_path)
        with _cache_lock:
            _key_locks.pop(key, None)
            if "error" not in data:
                _CACHE[key] = data
                while len(_CACHE) > _CACHE_MAX:
                    _CACHE.popitem(last=False)
    return data


def _run_child(sub: Path, plan_path: Path | None) -> dict:
    if not _slots.acquire(timeout=TIMEOUT_SEC):   # 다른 분석이 밀려 있으면 기다리다 포기한다(Pod 메모리 보호)
        return {"error": "다른 코드 지도를 만드는 중입니다. 잠시 뒤 다시 열어 주세요"}
    try:
        cmd = [sys.executable, "-I", str(Path(__file__).resolve()), str(sub)] + ([str(plan_path)] if plan_path else [])
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=TIMEOUT_SEC + 5, stdin=subprocess.DEVNULL,
                                 cwd=str(Path(__file__).resolve().parent), check=False)
        except subprocess.TimeoutExpired:
            return {"error": "코드가 너무 커서 정해진 시간 안에 분석하지 못했습니다"}
    finally:
        _slots.release()
    if res.returncode != 0 or len(res.stdout) > MAX_OUTPUT_BYTES:
        return {"error": "코드 구조를 분석하지 못했습니다"}
    try:
        return json.loads(res.stdout)
    except ValueError:
        return {"error": "코드 구조를 분석하지 못했습니다"}


if __name__ == "__main__":
    if os.name == "posix":
        _limits()        # 메모리·CPU 한도는 자식 프로세스 안에서 건다(멀티스레드 웹 프로세스에서 preexec_fn은 위험하다)
    sys.setrecursionlimit(3000)
    plan = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    sys.stdout.write(json.dumps(analyze(Path(sys.argv[1]), plan), ensure_ascii=False))
