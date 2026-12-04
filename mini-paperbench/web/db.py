"""데이터베이스: 사용자, 논문, 채점 기준, 작업, 항목별 검증 결과, LLM 호출 기록.

DATABASE_URL
  EC2: postgresql+psycopg://<user>:<pw>@<RDS 주소>:5432/paperagent  (Secret web-secrets)
  로컬 시험: 비워 두면 sqlite:///data/web/paperagent.db
작업 상태의 원본은 jobs.doc(작업 전체 JSON)이다. 나머지 열은 목록과 통계를 위해 doc에서 뽑아 둔 값이다.
파일(논문, 코드, 보고서)은 디스크(/data)와 S3에 있고, DB에는 그 위치만 둔다.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

from sqlalchemy import (Boolean, Column, Float, ForeignKey, Index, Integer, MetaData, String, Table, Text,
                        UniqueConstraint, create_engine, event, inspect, text)
from sqlalchemy.engine import Connection, Engine

DEFAULT_URL = "sqlite:///data/web/paperagent.db"
md = MetaData()

users = Table(
    "users", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("username", String(64), nullable=False, unique=True),
    Column("password_hash", String(256), nullable=False),
    Column("role", String(16), nullable=False),          # admin | user | service(Slack 도우미 등 API 전용)
    Column("daily_job_limit", Integer),                   # 하루에 만들 수 있는 작업 수. NULL이면 제한 없음
    Column("disabled", Boolean, nullable=False, default=False),
    Column("created_at", Float, nullable=False),
)

sessions = Table(
    "sessions", md,
    Column("token_hash", String(64), primary_key=True),   # 쿠키 값의 SHA-256. 쿠키 값 자체는 저장하지 않는다
    Column("user_id", Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("created_at", Float, nullable=False),
    Column("expires_at", Float, nullable=False),
)

papers = Table(
    "papers", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    # 같은 논문인지 가리는 값: 올린 파일의 SHA-256, 예제 논문은 "library:<폴더>"
    Column("fingerprint", String(200), nullable=False, unique=True),
    Column("title", Text),
    Column("filename", Text),
    Column("kind", String(16)),                           # pdf | md | library
    Column("s3_key", Text),                               # 원본 파일 위치(S3)
    Column("created_by", Integer, ForeignKey("users.id", ondelete="SET NULL")),
    Column("created_at", Float, nullable=False),
    # 아래 셋은 나중에 더한 열이다(빈 값 허용, _add_missing_columns가 예전 DB에도 만든다)
    Column("content_sig", Text),                          # 글 내용 서명(web/paper_match.py). 파일이 달라도 같은 논문을 찾는다
    Column("same_as", Integer),                           # 내용이 같은 먼저 올라온 논문의 id. 채점 기준과 비교는 그 논문 것을 쓴다
    Column("md_job", String(16)),                         # 이 PDF를 markdown으로 바꾼 작업(같은 파일이 다시 오면 그 글을 쓴다)
)

rubrics = Table(
    "rubrics", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("paper_id", Integer, ForeignKey("papers.id", ondelete="CASCADE"), nullable=False),
    Column("content_sha", String(64), nullable=False),
    Column("origin", String(16), nullable=False),         # auto(PaperAgent가 설계) | given(함께 올렸거나 예제)
    Column("job_id", String(16)),                         # 이 기준을 처음 쓴(설계한) 작업
    Column("content", Text, nullable=False),              # rubric.json 전체
    Column("leaves", Integer),
    Column("code_dev", Integer),
    Column("created_at", Float, nullable=False),
    Column("mode", String(16)),                           # 자동 설계 방법 deep | basic. 비면 given이거나 예전(basic) 기준
    UniqueConstraint("paper_id", "content_sha"),
)

rubric_items = Table(
    "rubric_items", md,
    Column("rubric_id", Integer, ForeignKey("rubrics.id", ondelete="CASCADE"), primary_key=True),
    Column("leaf_id", String(128), primary_key=True),
    Column("position", Integer, nullable=False),
    Column("category", String(64)),
    Column("section", Text),
    Column("requirement", Text, nullable=False),
)

jobs = Table(
    "jobs", md,
    Column("id", String(16), primary_key=True),
    Column("user_id", Integer, ForeignKey("users.id", ondelete="SET NULL")),
    Column("paper_id", Integer, ForeignKey("papers.id", ondelete="SET NULL")),
    Column("rubric_id", Integer, ForeignKey("rubrics.id", ondelete="SET NULL")),
    Column("title", Text),
    Column("status", String(16), nullable=False),
    Column("stage", String(32), nullable=False),
    Column("llm_model", String(64)),
    Column("mock", Boolean, nullable=False, default=False),
    Column("skip_agent", Boolean, nullable=False, default=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float),
    Column("finished_at", Float),
    Column("prepare_sec", Float),
    Column("agent_sec", Float),
    Column("judge_sec", Float),
    Column("score_passed", Integer),
    Column("score_judged", Integer),
    Column("score_errors", Integer),
    Column("score_weighted", Float),                      # 채점 기준 트리 가중치 점수 0~1(web/scoring.py). 예전 작업은 비어 있다
    Column("archived_at", Float),                         # 결과를 S3에 올린 시각
    Column("doc", Text, nullable=False),
)
Index("ix_jobs_status", jobs.c.status)
Index("ix_jobs_user_created", jobs.c.user_id, jobs.c.created_at)
Index("ix_jobs_paper", jobs.c.paper_id)

item_scores = Table(
    "item_scores", md,
    Column("job_id", String(16), ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True),
    Column("leaf_id", String(128), primary_key=True),
    Column("category", String(64)),
    Column("score", Integer),                             # 1 충족, 0 미충족, NULL 검증 오류
    Column("reason", Text),
    Column("error", Text),
    Column("sec", Float),
)

llm_calls = Table(
    "llm_calls", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("job_id", String(16), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
    Column("stage", String(16), nullable=False),          # prepare | agent | judge
    Column("step", String(32)),                           # rubric, P1~P5, 검증 항목 id
    Column("model", String(64)),
    Column("calls", Integer, nullable=False, default=1),  # 검증 항목 하나는 다시 묻기까지 합쳐 한 줄
    Column("input_tokens", Integer, nullable=False, default=0),
    Column("cached_tokens", Integer, nullable=False, default=0),
    Column("output_tokens", Integer, nullable=False, default=0),
    Column("sec", Float),
    Column("finish_reason", String(32)),
)
Index("ix_calls_job_stage", llm_calls.c.job_id, llm_calls.c.stage)

gpu_runs = Table(
    "gpu_runs", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("job_id", String(16), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
    Column("n", Integer, nullable=False),                 # 이 작업의 몇 번째 GPU 실행인가
    Column("user_id", Integer, ForeignKey("users.id", ondelete="SET NULL")),
    Column("state", String(16), nullable=False),          # queued | running | judge_wait | judging | analyze | done | failed | cancelled
    Column("final", String(16)),                          # succeeded | failed | time_limit | cancelled | error (agent/gpu_run.py)
    Column("tier", String(32)),
    Column("attempts", Integer),
    Column("fixes", Integer),
    Column("run_sec", Float),                             # JPUShare에서 실제로 돈 시간(마지막 시도)
    Column("queue_sec", Float),
    Column("exec_passed", Integer),
    Column("exec_judged", Integer),
    Column("requested_at", Float, nullable=False),
    Column("finished_at", Float),
    UniqueConstraint("job_id", "n"),
)
Index("ix_gpu_runs_state", gpu_runs.c.state)

job_shares = Table(
    "job_shares", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("token", String(64), nullable=False, unique=True),
    Column("job_id", String(16), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False),
    Column("created_by", Integer, ForeignKey("users.id", ondelete="SET NULL")),
    Column("created_at", Float, nullable=False),
    Column("expires_at", Float),                          # NULL이면 만료 없음(절대 만료 시각)
    Column("revoked_at", Float),                          # NULL이면 활성, 값이 있으면 즉시 무효
    Column("view_count", Integer, nullable=False, default=0),
    Column("last_viewed_at", Float),
)
Index("ix_job_shares_job", job_shares.c.job_id)
Index("ix_job_shares_creator", job_shares.c.created_by)

_engine: Engine | None = None
_lock = threading.Lock()


def url() -> str:
    return os.environ.get("DATABASE_URL") or DEFAULT_URL


def engine() -> Engine:
    """처음 부를 때 연결하고 테이블을 만든다. RDS가 아직 켜지는 중이면 예외가 나고, 다음 호출에서 다시 시도한다."""
    global _engine
    with _lock:
        if _engine is None:
            u = url()
            if u.startswith("sqlite"):
                path = u.split("///", 1)[1]
                if path and path != ":memory:":
                    Path(path).parent.mkdir(parents=True, exist_ok=True)
                eng = create_engine(u, connect_args={"check_same_thread": False})

                @event.listens_for(eng, "connect")
                def _foreign_keys(dbapi_conn, _record):
                    dbapi_conn.execute("PRAGMA foreign_keys=ON")
            else:
                pool_size = max(1, int(os.environ.get("DB_POOL_SIZE", "5")))
                max_overflow = max(0, int(os.environ.get("DB_MAX_OVERFLOW", "5")))
                eng = create_engine(u, pool_pre_ping=True, pool_size=pool_size, max_overflow=max_overflow,
                                    pool_recycle=1800, connect_args={"connect_timeout": 5})
            md.create_all(eng)
            _add_missing_columns(eng)
            _engine = eng
        return _engine


def _add_missing_columns(eng: Engine) -> None:
    """create_all은 이미 있는 테이블에 열을 더하지 않는다. 나중에 더한 열(빈 값 허용)을 예전 DB에도 만든다."""
    insp = inspect(eng)
    for table in md.sorted_tables:
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in have:
                continue
            if not col.nullable:
                raise RuntimeError(f"cannot add NOT NULL column {table.name}.{col.name} to an existing table")
            kind = col.type.compile(dialect=eng.dialect)
            exists = " IF NOT EXISTS" if eng.dialect.name == "postgresql" else ""  # 웹 Pod 둘이 같이 떠도 안전하게
            try:
                with eng.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN{exists} {col.name} {kind}"))
            except Exception:
                # SQLite에는 IF NOT EXISTS가 없다: 다른 프로세스가 방금 만들었으면 괜찮다
                if col.name not in {c["name"] for c in inspect(eng).get_columns(table.name)}:
                    raise


def reset() -> None:
    """시험용: 다른 DATABASE_URL로 다시 연결한다."""
    global _engine
    with _lock:
        if _engine is not None:
            _engine.dispose()
        _engine = None


def upsert(conn: Connection, table: Table, values: dict, keys: list[str]) -> None:
    """키가 같은 행이 있으면 고치고 없으면 넣는다(PostgreSQL, SQLite 모두 ON CONFLICT)."""
    if conn.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    stmt = insert(table).values(**values)
    update = {k: stmt.excluded[k] for k in values if k not in keys}
    if update:
        stmt = stmt.on_conflict_do_update(index_elements=keys, set_=update)
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=keys)
    conn.execute(stmt)
