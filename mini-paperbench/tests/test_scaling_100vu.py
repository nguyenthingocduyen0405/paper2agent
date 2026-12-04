"""Tests for 100-concurrent-user scaling & stability configurations."""
from __future__ import annotations

import asyncio
import fnmatch
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from web import app as web_app
from web import auth, db, orchestrator, store


class _FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def get(self, k: str):
        return self.kv.get(k)

    def mget(self, keys: list[str]):
        return [self.kv.get(k) for k in keys]

    def setex(self, k: str, ttl: int, val: str):
        self.kv[k] = val
        self.ttls[k] = ttl

    def delete(self, *keys: str):
        for k in keys:
            self.kv.pop(k, None)

    def incr(self, k: str):
        v = int(self.kv.get(k, "0")) + 1
        self.kv[k] = str(v)
        return v

    def scan_iter(self, match: str = "*", count: int = 50):
        for k in list(self.kv.keys()):
            if fnmatch.fnmatch(k, match):
                yield k

    def pipeline(self):
        return _FakePipe(self)


class _FakePipe:
    def __init__(self, r: _FakeRedis) -> None:
        self.r = r
        self.ops: list[tuple] = []

    def incr(self, k: str):
        self.ops.append(("incr", k))
        return self

    def expire(self, k: str, ttl: int):
        self.ops.append(("expire", k, ttl))
        return self

    def execute(self):
        for op in self.ops:
            if op[0] == "incr":
                k = op[1]
                self.r.kv[k] = str(int(self.r.kv.get(k, "0")) + 1)
            elif op[0] == "expire":
                self.r.ttls[op[1]] = op[2]
        return []


@pytest.fixture()
def temp_db(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'scale.db').as_posix()}")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(auth, "_redis_client", None)
    monkeypatch.setattr(web_app, "_cache_client", None)
    db.reset()
    db.engine()
    yield tmp_path
    db.reset()


def test_k8s_manifests_100_user_architecture():
    root = Path(__file__).resolve().parents[1]

    web_docs = list(yaml.safe_load_all((root / "k8s" / "40-web.yaml").read_text(encoding="utf-8")))
    web_dep = next(d for d in web_docs if d and d.get("kind") == "Deployment")
    assert web_dep["spec"]["replicas"] == 2
    assert web_dep["spec"]["strategy"]["type"] == "RollingUpdate"
    web_env = {e["name"]: e["value"] for e in web_dep["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert web_env["RUN_ORCHESTRATOR"] == "0"
    assert web_env["SCRYPT_CONCURRENCY"] == "2"
    assert web_env["PREFLIGHT_CONCURRENCY"] == "4"
    assert web_env["LIVE_CACHE_TTL_SEC"] == "2"
    assert web_env["DB_POOL_SIZE"] == "5"
    assert web_env["DB_MAX_OVERFLOW"] == "5"
    assert web_env["MAX_CPU_RUNS"] == "1"

    orch_dep = yaml.safe_load((root / "k8s" / "41-orchestrator.yaml").read_text(encoding="utf-8"))
    assert orch_dep["kind"] == "Deployment"
    assert orch_dep["metadata"]["name"] == "orchestrator"
    assert orch_dep["spec"]["replicas"] == 1
    assert orch_dep["spec"]["strategy"]["type"] == "Recreate"
    assert orch_dep["spec"]["template"]["spec"]["serviceAccountName"] == "web"
    c = orch_dep["spec"]["template"]["spec"]["containers"][0]
    assert c["command"] == ["python", "-m", "web.orchestrator_worker"]
    assert "livenessProbe" in c

    np_meta = yaml.safe_load((root / "k8s" / "45-network.yaml").read_text(encoding="utf-8"))
    exprs = np_meta["spec"]["podSelector"]["matchExpressions"]
    app_excl = next(e for e in exprs if e.get("key") == "app")
    assert set(app_excl["values"]) >= {"web", "orchestrator", "hermes"}
    assert any(e.get("key") == "paperagent/offline" and "true" in (e.get("values") or []) for e in exprs)


def test_auth_shared_redis_rate_limit_across_replicas(temp_db, monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(auth, "_rate_redis", lambda: fake)
    auth.create_user("alice", "correct-pass-123", role="user")

    # 5 bad attempts lock out the user in shared Redis (visible to any replica)
    for _ in range(auth.LOCK_AFTER):
        user, err = auth.authenticate("alice", "wrong-pass", client_ip="10.0.0.5")
        assert user is None
        assert "맞지 않습니다" in err

    user, err = auth.authenticate("alice", "correct-pass-123", client_ip="10.0.0.9")
    assert user is None
    assert "여러 번 틀렸습니다" in err

    # Clearing Redis lockout allows login and clears user failure key
    fake.delete(auth._rate_key("u", "alice"))
    user, err = auth.authenticate("alice", "correct-pass-123", client_ip="10.0.0.9")
    assert user is not None and err == ""
    assert fake.get(auth._rate_key("u", "alice")) is None


def test_live_and_preflight_redis_cache_and_role_isolation(temp_db, tmp_path: Path, monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(web_app, "_cache_redis", lambda: fake)
    monkeypatch.setattr(web_app, "LIVE_CACHE_TTL_SEC", 2)
    monkeypatch.setattr(web_app, "PREFLIGHT_CACHE_TTL_SEC", 60)
    monkeypatch.setattr(store, "DATA", tmp_path / "data")

    admin_u = auth.create_user("boss", "boss-pass-123", role="admin")
    regular_u = auth.create_user("student", "stud-pass-123", role="user")

    job = {
        "id": "wca0001",
        "judge_run": "wca0001",
        "title": "Test Cache Job",
        "status": "running",
        "stage": "agent",
        "created_at": 1000.0,
        "user_id": regular_u["id"],
        "submission_dir": (tmp_path / "data" / "sub").as_posix(),
        "paper_dir": (tmp_path / "data" / "paper").as_posix(),
        "events": [],
    }
    store.save(job)

    async def _noop():
        web_app._ready.set()

    monkeypatch.setattr(web_app, "_orchestrate", _noop)
    calls = {"live_ctx": 0, "preflight": 0}
    orig_ctx = web_app._job_context

    def _counting_ctx(req, j):
        calls["live_ctx"] += 1
        return orig_ctx(req, j)

    monkeypatch.setattr(web_app, "_job_context", _counting_ctx)

    from web import preflight as pf_mod
    orig_analyze = pf_mod.analyze_paper

    def _counting_analyze(data, fn, *, scope_text=""):
        calls["preflight"] += 1
        return orig_analyze(data, fn, scope_text=scope_text)

    monkeypatch.setattr(pf_mod, "analyze_paper", _counting_analyze)

    with TestClient(web_app.app, base_url="http://testserver") as client:
        web_app._ready.set()
        client.post("/login", data={"username": "student", "password": "stud-pass-123"},
                    headers={"Origin": "http://testserver"}, follow_redirects=False)
        r1 = client.get("/jobs/wca0001/live")
        r2 = client.get("/jobs/wca0001/live")
        assert r1.status_code == 200 and r2.status_code == 200
        assert calls["live_ctx"] == 1  # second call served from Redis cache!

        # Preflight cache hit for identical upload
        md_bytes = ("# Paper\n\n" + "PyTorch CIFAR-10 training experiment details. " * 120).encode("utf-8")
        p1 = client.post("/api/preflight", files={"paper_file": ("p.md", md_bytes, "text/markdown")},
                         headers={"Origin": "http://testserver"})
        p2 = client.post("/api/preflight", files={"paper_file": ("p.md", md_bytes, "text/markdown")},
                         headers={"Origin": "http://testserver"})
        assert p1.status_code == 200 and p2.status_code == 200
        assert p1.json()["status"] == "ok"
        assert calls["preflight"] == 1  # second call served from Redis cache!

        # Admin gets separate cache key (no cross-user cache leak)
        client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        client.post("/login", data={"username": "boss", "password": "boss-pass-123"},
                    headers={"Origin": "http://testserver"}, follow_redirects=False)
        r_admin = client.get("/jobs/wca0001/live")
        assert r_admin.status_code == 200
        assert calls["live_ctx"] == 2
        assert web_app._live_cache_key("wca0001", admin_u) != web_app._live_cache_key("wca0001", regular_u)


def test_web_stateless_mode_skips_orchestrator_loop(temp_db, monkeypatch):
    monkeypatch.setattr(web_app, "RUN_ORCHESTRATOR", False)
    ticked = {"n": 0}
    monkeypatch.setattr(orchestrator, "tick", lambda: ticked.__setitem__("n", ticked["n"] + 1))
    web_app._ready.clear()
    asyncio.run(web_app._orchestrate())
    assert web_app._ready.is_set()
    assert ticked["n"] == 0


def test_session_redis_cache_and_instant_revocation(temp_db, monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(auth, "_rate_redis", lambda: fake)
    monkeypatch.setattr(auth, "SESSION_CACHE_TTL_SEC", 15)
    u = auth.create_user("bob", "bob-pass-1234", role="user")
    tok = auth.new_session(u["id"])
    assert auth.user_for_session(tok)["username"] == "bob"
    # Second lookup hits Redis cache
    assert any(k.startswith("pb:auth:sess:") for k in fake.kv)
    assert auth.user_for_session(tok)["username"] == "bob"
    # Disabling user bumps uver -> immediate revocation even before TTL expires
    auth.update_user(u["id"], disabled=True)
    assert auth.user_for_session(tok) is None
