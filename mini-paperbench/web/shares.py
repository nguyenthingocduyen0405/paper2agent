"""작업 결과 읽기 전용 공유 링크(방식 3: 서버 내부 로그인 필수 + 256비트 토큰 + 절대 만료 + 즉시 회수).

OWASP / W3C Capability URL 권고에 따라:
- 기본은 비공개(Private). 소유자 또는 관리자가 직접 생성할 때만 공유된다.
- 서버에 로그인한 사용자만 /s/<token> 경로로 읽기 전용 열람·결과 내려받기를 할 수 있다.
- 절대 만료(7일 / 30일 기본 / 만료 없음)와 즉시 회수·재발급을 지원한다.
- 작업이 삭제되거나 소유자 계정이 비활성화/비밀번호 변경되면 활성 공유 링크도 자동으로 무효화된다.
"""
from __future__ import annotations

import hashlib
import math
import re
import secrets
import threading
import time

from sqlalchemy import and_, or_, select, update

from web import auth, db, store

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")
DEFAULT_EXPIRY = "30d"
EXPIRY_PRESETS: dict[str, int | None] = {
    "7d": 7 * 86400,
    "30d": 30 * 86400,
    "never": None,
}
EXPIRY_LABELS: dict[str, str] = {
    "7d": "7일",
    "30d": "30일",
    "never": "만료 없음",
}

# /s/<token> 404 브루트포스 방어(IP당 60초에 30회 이상 잘못된 토큰 시도 차단)
SHARE_404_MAX = 30
SHARE_404_WINDOW = 60
_mem_404: dict[str, list[float]] = {}
_mem_404_lock = threading.Lock()


def _ip_404_key(ip: str) -> str:
    h = hashlib.sha256((ip or "unknown").encode("utf-8", errors="ignore")).hexdigest()[:24]
    return f"pb:share:404:{h}"


def is_404_limited(ip: str) -> bool:
    r = auth._rate_redis()
    if r is not None:
        try:
            return int(r.get(_ip_404_key(ip)) or 0) >= SHARE_404_MAX
        except Exception:
            pass
    now = time.time()
    with _mem_404_lock:
        recent = [t for t in _mem_404.get(ip, []) if now - t < SHARE_404_WINDOW]
        if recent:
            _mem_404[ip] = recent
        else:
            _mem_404.pop(ip, None)
        return len(recent) >= SHARE_404_MAX


def note_404(ip: str) -> None:
    r = auth._rate_redis()
    if r is not None:
        try:
            k = _ip_404_key(ip)
            pipe = r.pipeline()
            pipe.incr(k)
            pipe.expire(k, SHARE_404_WINDOW)
            pipe.execute()
            return
        except Exception:
            pass
    now = time.time()
    with _mem_404_lock:
        recent = [t for t in _mem_404.get(ip, []) if now - t < SHARE_404_WINDOW]
        recent.append(now)
        _mem_404[ip] = recent


def cache_key(token: str, kind: str = "page") -> str:
    h = hashlib.sha256(token.encode("utf-8", errors="ignore")).hexdigest()[:24]
    return f"pb:share:{kind}:{h}"


def purge_cache(tokens: list[str]) -> None:
    if not tokens:
        return
    r = auth._rate_redis()
    if r is None:
        return
    try:
        keys = []
        for tok in tokens:
            keys.append(cache_key(tok, "page"))
            keys.append(cache_key(tok, "live"))
        if keys:
            r.delete(*keys)
    except Exception:
        pass


def _row_to_dict(row, now: float | None = None) -> dict:
    t = time.time() if now is None else now
    exp = row.expires_at
    days_left = max(0, math.ceil((exp - t) / 86400)) if exp is not None else None
    return {
        "id": row.id,
        "token": row.token,
        "job_id": row.job_id,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "expires_at": exp,
        "days_left": days_left,
        "revoked_at": row.revoked_at,
        "view_count": int(row.view_count or 0),
        "last_viewed_at": row.last_viewed_at,
        "path": f"/s/{row.token}",
    }


def active_for_job(job_id: str) -> dict | None:
    now = time.time()
    q = (
        select(db.job_shares)
        .where(
            db.job_shares.c.job_id == job_id,
            db.job_shares.c.revoked_at.is_(None),
            or_(db.job_shares.c.expires_at.is_(None), db.job_shares.c.expires_at > now),
        )
        .order_by(db.job_shares.c.created_at.desc())
    )
    with db.engine().connect() as conn:
        row = conn.execute(q).first()
    return _row_to_dict(row, now) if row is not None else None


def create_or_rotate(job_id: str, created_by: int, expiry_key: str = DEFAULT_EXPIRY) -> tuple[dict, list[str]]:
    """해당 작업의 기존 활성 링크를 모두 회수하고 새 256비트 공유 링크를 발급한다."""
    if expiry_key not in EXPIRY_PRESETS:
        expiry_key = DEFAULT_EXPIRY
    ttl = EXPIRY_PRESETS[expiry_key]
    now = time.time()
    expires_at = (now + ttl) if ttl is not None else None
    token = secrets.token_urlsafe(32)

    revoked_tokens: list[str] = []
    with db.engine().begin() as conn:
        prev = conn.execute(
            select(db.job_shares.c.token).where(
                db.job_shares.c.job_id == job_id,
                db.job_shares.c.revoked_at.is_(None),
            )
        ).scalars().all()
        revoked_tokens = list(prev)
        if revoked_tokens:
            conn.execute(
                update(db.job_shares)
                .where(db.job_shares.c.job_id == job_id, db.job_shares.c.revoked_at.is_(None))
                .values(revoked_at=now)
            )
        res = conn.execute(
            db.job_shares.insert().values(
                token=token,
                job_id=job_id,
                created_by=created_by,
                created_at=now,
                expires_at=expires_at,
                revoked_at=None,
                view_count=0,
                last_viewed_at=None,
            )
        )
        sid = res.inserted_primary_key[0]
        row = conn.execute(select(db.job_shares).where(db.job_shares.c.id == sid)).one()
    purge_cache(revoked_tokens)
    return _row_to_dict(row, now), revoked_tokens


def revoke_for_job(job_id: str) -> list[str]:
    now = time.time()
    with db.engine().begin() as conn:
        tokens = list(
            conn.execute(
                select(db.job_shares.c.token).where(
                    db.job_shares.c.job_id == job_id,
                    db.job_shares.c.revoked_at.is_(None),
                )
            ).scalars().all()
        )
        if tokens:
            conn.execute(
                update(db.job_shares)
                .where(db.job_shares.c.job_id == job_id, db.job_shares.c.revoked_at.is_(None))
                .values(revoked_at=now)
            )
    purge_cache(tokens)
    return tokens


def revoke_for_user(user_id: int) -> list[str]:
    """사용자 계정 비활성화·삭제·비밀번호 변경 시 그 사용자의 모든 활성 공유 링크를 자동 무효화한다."""
    now = time.time()
    with db.engine().begin() as conn:
        owned_jobs = select(db.jobs.c.id).where(db.jobs.c.user_id == user_id)
        cond = and_(
            db.job_shares.c.revoked_at.is_(None),
            or_(db.job_shares.c.created_by == user_id, db.job_shares.c.job_id.in_(owned_jobs)),
        )
        tokens = list(conn.execute(select(db.job_shares.c.token).where(cond)).scalars().all())
        if tokens:
            conn.execute(update(db.job_shares).where(cond).values(revoked_at=now))
    purge_cache(tokens)
    return tokens


def revoke_by_id(share_id: int, actor: dict) -> tuple[dict | None, str]:
    """내 계정(/account) 또는 관리자 화면에서 공유 링크 1건을 즉시 회수한다."""
    now = time.time()
    with db.engine().begin() as conn:
        row = conn.execute(select(db.job_shares).where(db.job_shares.c.id == share_id)).first()
        if row is None:
            return None, "공유 링크를 찾을 수 없습니다."
        job_owner = conn.execute(select(db.jobs.c.user_id).where(db.jobs.c.id == row.job_id)).scalar()
        is_owner = actor["id"] in (row.created_by, job_owner)
        if actor.get("role") != "admin" and not is_owner:
            return None, "권한이 없습니다."
        if row.revoked_at is None:
            conn.execute(update(db.job_shares).where(db.job_shares.c.id == share_id).values(revoked_at=now))
        info = _row_to_dict(row, now)
    purge_cache([info["token"]])
    return info, ""


def resolve(token: str, *, record_view: bool = False) -> tuple[dict, dict] | None:
    """유효한 공유 토큰이면 (share, job)을 반환한다. 만료·회수·삭제·소유자 비활성화 시 None."""
    if not token or not TOKEN_RE.fullmatch(token):
        return None
    now = time.time()
    with db.engine().connect() as conn:
        row = conn.execute(
            select(db.job_shares).where(
                db.job_shares.c.token == token,
                db.job_shares.c.revoked_at.is_(None),
                or_(db.job_shares.c.expires_at.is_(None), db.job_shares.c.expires_at > now),
            )
        ).first()
        if row is None:
            return None
        owner_disabled = False
        job_row = conn.execute(select(db.jobs.c.user_id).where(db.jobs.c.id == row.job_id)).first()
        if job_row is None:
            return None
        if job_row.user_id is not None:
            u = conn.execute(select(db.users.c.disabled).where(db.users.c.id == job_row.user_id)).first()
            owner_disabled = bool(u is not None and u.disabled)
    if owner_disabled:
        return None
    job = store.load(row.job_id)
    if job is None:
        return None
    info = _row_to_dict(row, now)
    if record_view:
        try:
            with db.engine().begin() as conn:
                conn.execute(
                    update(db.job_shares)
                    .where(db.job_shares.c.id == row.id)
                    .values(view_count=db.job_shares.c.view_count + 1, last_viewed_at=now)
                )
            info["view_count"] += 1
            info["last_viewed_at"] = now
        except Exception:
            pass
    return info, job


def list_active_for_user(user_id: int) -> list[dict]:
    """사용자가 만들었거나 소유한 작업의 활성 공유 링크 목록(/account 관리 화면용)."""
    now = time.time()
    q = (
        select(db.job_shares, db.jobs.c.title, db.jobs.c.status)
        .join(db.jobs, db.jobs.c.id == db.job_shares.c.job_id)
        .where(
            db.job_shares.c.revoked_at.is_(None),
            or_(db.job_shares.c.expires_at.is_(None), db.job_shares.c.expires_at > now),
            or_(db.job_shares.c.created_by == user_id, db.jobs.c.user_id == user_id),
        )
        .order_by(db.job_shares.c.created_at.desc())
    )
    with db.engine().connect() as conn:
        rows = conn.execute(q).all()
    out = []
    for r in rows:
        item = _row_to_dict(r, now)
        item["job_title"] = r.title or r.job_id
        item["job_status"] = r.status
        out.append(item)
    return out
