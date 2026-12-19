"""코드 지도(web/codemap.py, /jobs/{id}/map): 에이전트가 만든 코드를 실행하지 않고 구조만 읽는다."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from web import app as web_app, codemap, shares, store
from tests.test_shares import _login, share_env  # noqa: F401  (pytest fixture)


def _project(root: Path) -> Path:
    sub = root / "submission"
    (sub / "src" / "models").mkdir(parents=True)
    files = {
        "reproduce.sh": "#!/bin/bash\npip install -r requirements.txt\npython -m src.train --epochs 3\npython src/evaluate.py\n",
        "requirements.txt": "torch\n",
        "README.md": "# demo\n",
        "src/__init__.py": "",
        "src/models/__init__.py": "from .net import Net\n",
        "src/models/net.py": '"""The CNN from section 3."""\nfrom ..utils import seed_all\n\nclass Net:\n    def forward(self, x):\n        return helper(x)\n\ndef helper(x):\n    seed_all(1)\n    return x\n',
        "src/utils.py": '"""Utilities."""\ndef seed_all(s):\n    return s\n',
        "src/train.py": '"""Training loop."""\nfrom src.models import Net\nfrom src import utils as U\nimport src.data\n\ndef main():\n    U.seed_all(0)\n    Net()\n\nif __name__ == "__main__":\n    main()\n',
        "src/data.py": "def load():\n    from src.train import main\n    return main\n",
        "src/evaluate.py": "from src.models.net import Net, helper\n\ndef run():\n    return helper(Net())\n\nif __name__ == '__main__':\n    run()\n",
        "src/bad.py": "def broken(:\n",
        "src/lonely.py": "x = 1\n",
        ".hidden.py": "import os\n",
    }
    for rel, text in files.items():
        (sub / rel).write_text(text, encoding="utf-8")
    return sub


def _edges(r: dict) -> set[tuple[str, str, str]]:
    return {(e["s"], e["t"], e["kind"]) for e in r["edges"]}


def test_structure_imports_runs_and_calls(tmp_path):
    r = codemap.analyze(_project(tmp_path))
    edges = _edges(r)
    assert ("reproduce.sh", "src/train.py", "run") in edges          # python -m src.train
    assert ("reproduce.sh", "src/evaluate.py", "run") in edges       # python src/evaluate.py
    assert ("src/models/net.py", "src/utils.py", "import") in edges  # from ..utils import
    assert ("src/models/__init__.py", "src/models/net.py", "import") in edges
    assert ("src/train.py", "src/utils.py", "import") in edges       # from src import utils (하위 모듈)
    assert ("src/data.py", "src/train.py", "import") in edges and ("src/train.py", "src/data.py", "import") in edges
    files = {f["path"]: f for f in r["files"]}
    assert ".hidden.py" not in files
    assert files["src/bad.py"]["status"] == "parse_failed"
    assert files["reproduce.sh"]["entry"] and files["src/train.py"]["entry"] and not files["src/utils.py"]["entry"]
    assert files["src/models/net.py"]["doc"] == "The CNN from section 3."
    calls = {s["name"]: s["calls"] for s in files["src/train.py"]["symbols"]}
    assert {"file": "src/utils.py", "name": "seed_all"} in calls["main"]       # U.seed_all
    net = {s["name"]: s for s in files["src/models/net.py"]["symbols"]}
    assert net["Net.forward"]["calls"] == [{"file": "src/models/net.py", "name": "helper"}]
    assert r["order"][0] == "reproduce.sh"
    assert r["stats"]["code_files"] == 10 and r["stats"]["entries"] == 3


def test_layout_handles_cycles_and_lone_files(tmp_path):
    r = codemap.analyze(_project(tmp_path))
    pos = r["layout"]["pos"]
    code = [f["path"] for f in r["files"] if f["code"]]
    assert set(pos) == set(code)                                   # 모든 코드 파일이 자리를 받는다
    assert pos["reproduce.sh"]["x"] < pos["src/train.py"]["x"] < pos["src/utils.py"]["x"]
    assert pos["src/lonely.py"]["x"] == max(p["x"] for p in pos.values())   # 연결 없는 파일은 맨 오른쪽 칸
    assert len({(p["x"], p["y"]) for p in pos.values()}) == len(pos)        # 겹치지 않는다


def test_main_guards_package_main_and_missing_modules(tmp_path):
    sub = tmp_path / "s"
    (sub / "pkg").mkdir(parents=True)
    (sub / "pkg" / "__init__.py").write_text("")
    (sub / "pkg" / "__main__.py").write_text("from pkg import core\ncore.go()\n")
    (sub / "pkg" / "core.py").write_text("def go():\n    pass\n")
    (sub / "neg.py").write_text("import pkg.missing\nif __name__ != '__main__':\n    pass\n")
    (sub / "run.sh").write_text("python -m pkg\n")
    r = codemap.analyze(sub)
    edges = _edges(r)
    assert ("run.sh", "pkg/__main__.py", "run") in edges          # python -m pkg는 pkg/__main__.py를 실행한다
    assert ("pkg/__main__.py", "pkg/core.py", "import") in edges
    assert not [e for e in r["edges"] if e["s"] == "neg.py"]       # 없는 pkg.missing을 pkg로 잇지 않는다
    files = {f["path"]: f for f in r["files"]}
    assert not files["neg.py"]["entry"]                            # != "__main__"은 시작점이 아니다


def test_nested_scopes_and_bad_plan(tmp_path):
    sub = tmp_path / "s"
    sub.mkdir()
    (sub / "a.py").write_text("def f():\n    pass\n")
    (sub / "b.py").write_text("from a import f\n\ndef g():\n    def inner():\n        f()\n    return inner\n\ndef h():\n    from a import f as k\n    k()\n")
    plan = tmp_path / "plan.json"
    for bad in ('{"files": null}', "[1, 2]", "[" * 5000, '{"files": [{"path": 3, "purpose": "x"}]}'):
        plan.write_text(bad)
        r = codemap.analyze(sub, plan)
        assert all(f["purpose"] == "" for f in r["files"])
    syms = {s["name"]: s for s in {f["path"]: f for f in r["files"]}["b.py"]["symbols"]}
    assert syms["g"]["calls"] == []                                # 안쪽 함수의 호출은 g의 호출로 세지 않는다
    assert syms["h"]["calls"] == [{"file": "a.py", "name": "f"}]   # 함수 안에서 가져온 이름도 푼다


def test_ambiguous_module_names_stay_unresolved(tmp_path):
    sub = tmp_path / "s"
    (sub / "src").mkdir(parents=True)
    (sub / "utils.py").write_text("def f():\n    pass\n")
    (sub / "src" / "utils.py").write_text("def f():\n    pass\n")
    (sub / "src" / "main.py").write_text("import utils\nutils.f()\n")
    r = codemap.analyze(sub)
    assert not [e for e in r["edges"] if e["s"] == "src/main.py"]   # 어느 utils인지 모르면 잇지 않는다


def test_plan_purposes_and_limits(tmp_path, monkeypatch):
    sub = _project(tmp_path)
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"files": [{"path": "./src/train.py", "purpose": "SGD lr=0.1 for 3 epochs"}, {"bad": 1}]}))
    (sub / "src" / "huge.py").write_text("x = 1\n" * 50)
    monkeypatch.setattr(codemap, "MAX_FILE_BYTES", 200)
    r = codemap.analyze(sub, plan)
    files = {f["path"]: f for f in r["files"]}
    assert files["src/train.py"]["purpose"] == "SGD lr=0.1 for 3 epochs"
    assert files["src/huge.py"]["status"] == "too_big"
    monkeypatch.setattr(codemap, "MAX_FILES", 3)
    assert codemap.analyze(sub)["truncated"] is True


@pytest.mark.skipif(os.name == "nt", reason="심볼릭 링크 권한")
def test_symlinks_outside_are_ignored(tmp_path):
    secret = tmp_path / "secret.py"
    secret.write_text("PASSWORD = 'x'\n")
    sub = _project(tmp_path)
    (sub / "src" / "leak.py").symlink_to(secret)
    (sub / "linkdir").symlink_to(tmp_path, target_is_directory=True)
    r = codemap.analyze(sub)
    paths = {f["path"] for f in r["files"]}
    assert "src/leak.py" not in paths and not any(p.startswith("linkdir") for p in paths)


def test_analyze_job_runs_in_subprocess_and_caches(tmp_path, monkeypatch):
    sub = _project(tmp_path)
    codemap._CACHE.clear()
    r1 = codemap.analyze_job(sub, None)
    assert "error" not in r1 and r1["stats"]["code_files"] == 10
    calls = []
    monkeypatch.setattr(codemap.subprocess, "run", lambda *a, **k: calls.append(1))
    assert codemap.analyze_job(sub, None) is r1 and not calls           # 바뀐 것이 없으면 다시 분석하지 않는다
    monkeypatch.undo()
    import threading
    codemap._CACHE.clear()
    runs = []
    real = codemap._run_child
    monkeypatch.setattr(codemap, "_run_child", lambda *a: (runs.append(1), real(*a))[1])
    ts = [threading.Thread(target=codemap.analyze_job, args=(sub, None)) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(runs) == 1                                               # 동시에 와도 한 번만 분석한다
    assert codemap.analyze_job(sub, None) is codemap.analyze_job(sub, None)
    (sub / "src" / "utils.py").unlink()                                  # 파일을 지우면 캐시 열쇠가 바뀐다
    assert codemap.fingerprint(sub, None) not in "".join(codemap._CACHE)
    assert codemap.analyze_job(tmp_path / "nope", None) == {"error": "아직 만든 코드가 없습니다"}


def test_analyze_job_reports_failures(tmp_path, monkeypatch):
    sub = _project(tmp_path)
    codemap._CACHE.clear()

    def boom(*a, **k):
        raise codemap.subprocess.TimeoutExpired("x", 1)
    monkeypatch.setattr(codemap.subprocess, "run", boom)
    assert "시간" in codemap.analyze_job(sub, None)["error"]


def test_map_page_owner_share_and_escaping(share_env):
    sub = Path(share_env["job"]["submission_dir"])
    (sub / "src" / "util.py").write_text('"""</script><script>alert(1)</script>"""\ndef f():\n    pass\n', encoding="utf-8")
    (sub / "src" / "main.py").write_text("from src.util import f\nf()\n", encoding="utf-8")
    plan = store.DATA / "agent_runs" / "w5a0001" / "plan.json"
    plan.write_text(json.dumps({"files": [{"path": "src/main.py", "purpose": "<b>entry</b> of the demo"}]}))
    codemap._CACHE.clear()
    with TestClient(web_app.app, base_url="http://testserver") as client:
        _login(client, "bob", "bob-pass-1234")
        assert client.get("/jobs/w5a0001/map").status_code == 404      # 남의 작업은 못 본다
        client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        _login(client, "alice", "alice-pass-1234")
        r = client.get("/jobs/w5a0001/map")
        assert r.status_code == 200 and "코드 지도" in r.text
        assert "<script>alert(1)" not in r.text and "<b>entry</b>" not in r.text   # 코드 속 글은 그대로 넣지 않는다
        data = r.text.split('id="cm-data">', 1)[1].split("</script>", 1)[0]
        cm = json.loads(data)
        assert ("src/main.py", "src/util.py") in {(e["s"], e["t"]) for e in cm["edges"]}
        assert any(f["purpose"] == "<b>entry</b> of the demo" for f in cm["files"])
        assert '/map">코드 지도 보기' in client.get("/jobs/w5a0001").text
        assert client.post("/jobs/w5a0001/share", data={"action": "create", "expiry": "30d"},
                           headers={"Origin": "http://testserver"}, follow_redirects=False).status_code == 303
        token = shares.active_for_job("w5a0001")["token"]
        client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        _login(client, "bob", "bob-pass-1234")
        rs = client.get(f"/s/{token}/map")
        assert rs.status_code == 200 and f'"/s/{token}"' in rs.text          # 공유 화면의 링크는 /s/ 안에 머문다
        assert "/jobs/w5a0001" not in rs.text
