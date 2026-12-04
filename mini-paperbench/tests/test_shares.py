"""Unit & security integration tests for Method 3 authenticated read-only share links (/s/{token})."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from web import admin, app as web_app, auth, db, shares, store


class _FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}

    def get(self, k: str):
        return self.kv.get(k)

    def mget(self, keys: list[str]):
        return [self.kv.get(k) for k in keys]

    def setex(self, k: str, ttl: int, val: str):
        self.kv[k] = val

    def delete(self, *keys: str):
        for k in keys:
            self.kv.pop(k, None)

    def incr(self, k: str):
        v = int(self.kv.get(k, "0")) + 1
        self.kv[k] = str(v)
        return v

    def scan_iter(self, match: str = "*", count: int = 50):
        import fnmatch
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
                self.r.incr(op[1])
        return []


@pytest.fixture()
def share_env(tmp_path: Path, monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'shares.db').as_posix()}")
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setattr(auth, "_rate_redis", lambda: fake)
    monkeypatch.setattr(web_app, "_cache_redis", lambda: fake)
    monkeypatch.setattr(store, "DATA", tmp_path / "data")
    monkeypatch.setattr(store, "RESULTS", tmp_path / "results")
    monkeypatch.setattr(web_app, "LIVE_CACHE_TTL_SEC", 5)

    async def _noop():
        web_app._ready.set()

    monkeypatch.setattr(web_app, "_orchestrate", _noop)
    db.reset()
    db.engine()

    alice = auth.create_user("alice", "alice-pass-1234", role="user")
    bob = auth.create_user("bob", "bob-pass-1234", role="user")
    boss = auth.create_user("boss", "boss-pass-1234", role="admin")

    sub = tmp_path / "data" / "agent_runs" / "w5a0001" / "submission"
    (sub / "src").mkdir(parents=True)
    (sub / "src" / "main.py").write_text("print('hello shared')\n", encoding="utf-8")
    (sub / "reproduce.sh").write_text("#!/usr/bin/env bash\npython src/main.py\n", encoding="utf-8")
    paper_dir = tmp_path / "data" / "web" / "jobs" / "w5a0001" / "paper"
    paper_dir.mkdir(parents=True)
    (paper_dir / "rubric.json").write_text(json.dumps({
        "id": "root",
        "requirements": "Root",
        "weight": 1,
        "sub_tasks": [{
            "id": "t1",
            "requirements": "Implement main.py",
            "weight": 1,
            "task_category": "Code Development",
            "sub_tasks": [],
        }],
    }), encoding="utf-8")
    (tmp_path / "results").mkdir(parents=True)
    (tmp_path / "results" / "w5a0001.json").write_text(json.dumps({
        "run_id": "w5a0001",
        "summary": {"passed": 1, "judged": 1, "total": 1, "score": 1.0},
        "items": [{"leaf_id": "t1", "score": 1, "reason": "ok"}],
    }), encoding="utf-8")

    job = {
        "id": "w5a0001",
        "judge_run": "w5a0001",
        "title": "Shared Z3 Verification Paper",
        "status": "done",
        "stage": "done",
        "created_at": time.time() - 120,
        "finished_at": time.time() - 10,
        "user_id": alice["id"],
        "submission_dir": sub.as_posix(),
        "paper_dir": paper_dir.as_posix(),
        "source_label": "arXiv (2304.10558)",
        "events": [{"t": time.time() - 100, "text": "internal event secret"}],
        "score": {"passed": 1, "judged": 1, "weighted_pct": 100.0},
    }
    store.save(job)
    yield {"alice": alice, "bob": bob, "boss": boss, "job": job, "redis": fake}
    db.reset()


def _login(client: TestClient, username: str, password: str) -> None:
    r = client.post(
        "/login",
        data={"username": username, "password": password},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_share_full_lifecycle_security_and_isolation(share_env):
    with TestClient(web_app.app, base_url="http://testserver") as client:
        web_app._ready.set()

        # 1) Bob cannot access Alice's private job directly or create a share for it
        _login(client, "bob", "bob-pass-1234")
        assert client.get("/jobs/w5a0001").status_code == 404
        assert client.post(
            "/jobs/w5a0001/share",
            data={"action": "create", "expiry": "30d"},
            headers={"Origin": "http://testserver"},
        ).status_code == 404

        # 2) Alice creates a 30d share link
        client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        _login(client, "alice", "alice-pass-1234")
        r_create = client.post(
            "/jobs/w5a0001/share",
            data={"action": "create", "expiry": "30d"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert r_create.status_code == 303
        info = shares.active_for_job("w5a0001")
        assert info is not None
        token = info["token"]
        assert len(token) >= 32

        # Alice sees active share on /account
        r_acc = client.get("/account")
        assert r_acc.status_code == 200
        assert "Shared Z3 Verification Paper" in r_acc.text
        assert f"/s/{token}" in r_acc.text

        # 3) Unauthenticated visitor to /s/{token} is redirected to /login?next=/s/{token}
        client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        r_anon = client.get(f"/s/{token}", follow_redirects=False)
        assert r_anon.status_code == 303
        assert r_anon.headers["location"].startswith("/login?next=")
        assert token in r_anon.headers["location"]

        # 4) Logged-in colleague (Bob) opens /s/{token} read-only + sub-resources
        _login(client, "bob", "bob-pass-1234")
        r_view = client.get(f"/s/{token}")
        assert r_view.status_code == 200
        assert r_view.headers["referrer-policy"] == "no-referrer"
        assert "noindex" in r_view.headers["x-robots-tag"]
        assert "읽기 전용 공유 화면" in r_view.text
        assert "Shared Z3 Verification Paper" in r_view.text
        # Must NOT expose mutating actions, share controls, or internal event logs
        assert "/jobs/w5a0001/cancel" not in r_view.text
        assert "/jobs/w5a0001/delete" not in r_view.text
        assert "/jobs/w5a0001/gpu" not in r_view.text
        assert "/jobs/w5a0001/share" not in r_view.text
        assert "internal event secret" not in r_view.text
        assert f"/s/{token}/code.zip" in r_view.text
        assert f"/s/{token}/report.md" in r_view.text
        assert f"/s/{token}/files/src/main.py" in r_view.text

        assert client.get(f"/s/{token}/live").status_code == 200
        r_file = client.get(f"/s/{token}/files/src/main.py")
        assert r_file.status_code == 200 and "hello shared" in r_file.text
        assert f'href="/s/{token}"' in r_file.text
        assert client.get(f"/s/{token}/files/../../secret.txt").status_code == 404
        assert client.get(f"/s/{token}/report.md").status_code == 200
        assert client.get(f"/s/{token}/code.zip").status_code == 200
        # View count incremented
        assert shares.active_for_job("w5a0001")["view_count"] >= 1

        # Bob CANNOT revoke Alice's share from /account/shares/{id}/revoke
        assert client.post(
            f"/account/shares/{info['id']}/revoke",
            headers={"Origin": "http://testserver"},
        ).status_code == 403

        # 5) Rotation immediately invalidates old token (including warm Redis cache)
        client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        _login(client, "alice", "alice-pass-1234")
        client.post(
            "/jobs/w5a0001/share",
            data={"action": "rotate", "expiry": "7d"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        new_info = shares.active_for_job("w5a0001")
        assert new_info is not None and new_info["token"] != token
        assert new_info["days_left"] <= 7

        client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        _login(client, "bob", "bob-pass-1234")
        assert client.get(f"/s/{token}").status_code == 404
        assert client.get(f"/s/{new_info['token']}").status_code == 200

        # 6) Admin can emergency-revoke Alice's share and Bob is blocked immediately
        client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        _login(client, "boss", "boss-pass-1234")
        r_rev = client.post(
            f"/account/shares/{new_info['id']}/revoke",
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert r_rev.status_code == 303

        client.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        _login(client, "bob", "bob-pass-1234")
        assert client.get(f"/s/{new_info['token']}").status_code == 404


def test_share_expiry_auto_revoke_and_404_rate_limit(share_env):
    alice = share_env["alice"]
    info, _ = shares.create_or_rotate("w5a0001", alice["id"], "7d")
    tok = info["token"]
    assert shares.resolve(tok) is not None

    # Absolute expiration in past -> immediately invalid
    with db.engine().begin() as conn:
        conn.execute(update(db.job_shares).where(db.job_shares.c.id == info["id"]).values(expires_at=time.time() - 5))
    assert shares.resolve(tok) is None

    # Auto-revocation when owner is disabled
    info2, _ = shares.create_or_rotate("w5a0001", alice["id"], "never")
    assert shares.resolve(info2["token"]) is not None
    auth.update_user(alice["id"], disabled=True)
    assert shares.resolve(info2["token"]) is None

    # Auto-revocation when user is deleted
    auth.update_user(alice["id"], disabled=False)
    info3, _ = shares.create_or_rotate("w5a0001", alice["id"], "30d")
    assert shares.resolve(info3["token"]) is not None
    admin.delete_user_rows(alice["id"])
    assert shares.resolve(info3["token"]) is None

    # 404 brute-force rate limit per IP
    with TestClient(web_app.app, base_url="http://testserver") as client:
        web_app._ready.set()
        _login(client, "bob", "bob-pass-1234")
        bad_tok = "a" * 43
        for _ in range(shares.SHARE_404_MAX):
            assert client.get(f"/s/{bad_tok}").status_code == 404
        assert client.get(f"/s/{bad_tok}").status_code == 429
