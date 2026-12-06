"""파일이 달라도 내용이 같은 논문을 찾아 채점 기준을 다시 쓰는지(web/paper_match.py, records, orchestrator)."""
from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path

import pytest

from web import paper_match

VOCAB = ("model training loss gradient policy reward dataset sample batch layer attention encoder decoder token "
         "baseline accuracy variance kernel prior posterior score diffusion noise schedule step learning rate "
         "optimizer adam weight decay epoch evaluation benchmark metric table figure appendix ablation").split()


def paper_text(seed: int, n_sentences: int = 220) -> str:
    rnd = random.Random(seed)
    sents = [" ".join(rnd.choice(VOCAB) for _ in range(rnd.randint(10, 18))).capitalize() + f" ({seed}.{i})."
             for i in range(n_sentences)]
    return "# Paper %d\n\n" % seed + "\n".join(sents)


def reformatted(text: str) -> str:
    """같은 논문의 다른 파일처럼: 굵게, 줄바꿈 하이픈, 쪽 머리글, 문장 몇 개는 고쳐 쓴 판."""
    lines = text.split("\n")
    out = []
    for i, line in enumerate(lines):
        if i % 40 == 0:
            out.append("Under review as a conference paper | page %d" % (i // 40 + 1))
        if i % 9 == 0 and len(line) > 30:
            line = line[:20] + "-\n" + line[20:]
        if i % 7 == 0:
            line = line.replace(" model ", " **model** ")
        if i % 11 == 0:
            line = "We revised this sentence in the second version of the paper."
        out.append(line)
    return "\n".join(out)


def revised(text: str, seed: int = 99) -> str:
    """많이 고친 다음 판처럼: 세 문장에 하나를 고쳐 쓰고, 새 실험 문장을 잔뜩 더한 판."""
    lines = [("We rewrote this part of the method for the new version %d." % i) if i % 3 == 0 else line
             for i, line in enumerate(text.split("\n"))]
    return "\n".join(lines) + "\n" + paper_text(seed, 200)


def rubric_from(text: str, n: int = 30) -> dict:
    """설계한 채점 기준처럼: 리프마다 원문에서 그대로 옮긴 근거 문장."""
    sents = [s for s in text.split("\n") if len(s) > 60][5:5 + n]
    leaves = [{"id": f"l{i}", "requirements": f"Requirement {i}", "task_category": "Code Development",
               "sub_tasks": [], "paper_evidence": s[:120], "evidence_found": True} for i, s in enumerate(sents)]
    return {"id": "root", "requirements": "root", "sub_tasks": [
        {"id": "s1", "requirements": "Section", "task_category": None, "sub_tasks": leaves}]}


# ---------------------------------------------------------------- paper_match


def test_signature_separates_same_paper_from_other_papers():
    a = paper_text(1)
    assert paper_match.similarity(paper_match.signature(a), paper_match.signature(a)) == 1.0
    same = paper_match.similarity(paper_match.signature(a), paper_match.signature(reformatted(a)))
    other = max(paper_match.similarity(paper_match.signature(a), paper_match.signature(paper_text(s))) for s in (2, 3, 4))
    new_version = paper_match.similarity(paper_match.signature(a), paper_match.signature(revised(a)))
    assert same >= paper_match.MIN_SIMILARITY > new_version > other
    assert other < 0.05
    sig = paper_match.signature(a)
    assert len(sig) == paper_match.SKETCH_SIZE and sig == sorted(sig)
    assert paper_match.loads(paper_match.dumps(sig)) == sig


def test_evidence_check_matches_agent_prepare():
    """근거 문장을 찾는 규칙은 설계할 때(agent/prepare.py)와 같아야 한다."""
    from agent import prepare

    text = "We train the ResNet-18 model using **Adam** with learning\nrate 1e-3 for 50 epochs."
    for s in (text, "Ünïcode – dash", "a_b c|d", "Intra-LPIPS $(\\uparrow)$ FFHQ $\\rightarrow$ Babies, $\\lambda$",
              "ℓ∞ ε=4/255 ± σ", "\\mathrm{TeCoA}^{4} ${ }_{\\text {DPO }}$ $\\varepsilon$ µ",
              "_<u>Table 4.</u>_ FARE<sup>4</sup> <br> <!-- Start of picture text --> x"):
        assert paper_match.norm(s) == prepare._norm(s)
    assert paper_match.NORM_SYMBOLS == prepare.NORM_SYMBOLS and paper_match.NORM_VARIANTS == prepare.NORM_VARIANTS
    assert paper_match.NORM_FORMAT.pattern == prepare.NORM_FORMAT.pattern
    assert paper_match.NORM_TAG.pattern == prepare.NORM_TAG.pattern
    for quote in ("train the ResNet-18 model using Adam", "train the ResNet-18 ... for 50 epochs", "too short",
                  "completely fabricated sentence from nowhere"):
        assert paper_match._found(quote, paper_match.norm(text)) == prepare.evidence_found(quote, [prepare._norm(text)])

    a = paper_text(1)
    quotes = paper_match.rubric_quotes(rubric_from(a))
    assert len(quotes) == 30
    assert paper_match.evidence_ratio(quotes, reformatted(a)) >= paper_match.MIN_EVIDENCE
    assert paper_match.evidence_ratio(quotes, paper_text(2)) == 0.0


def test_repeated_caption_counts_once():
    """격자의 칸들은 표 caption 하나를 같이 단다: 그 caption이 비율을 좌우하지 않게 한 번만 센다."""
    a = paper_text(1)
    rub = rubric_from(a, n=5)
    cap = rub["sub_tasks"][0]["sub_tasks"][0]["paper_evidence"]
    rub["sub_tasks"][0]["sub_tasks"] += [{"id": f"c{i}", "requirements": f"cell {i}", "task_category": "Code Development",
                                         "sub_tasks": [], "paper_evidence": cap, "evidence_found": True} for i in range(40)]
    assert len(paper_match.rubric_quotes(rub)) == 5


# ---------------------------------------------------------------- DB


def test_old_database_gets_the_new_columns(tmp_path: Path, monkeypatch):
    from web import db

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE papers (id INTEGER PRIMARY KEY, fingerprint VARCHAR(200) NOT NULL UNIQUE, title TEXT,
                             filename TEXT, kind VARCHAR(16), s3_key TEXT, created_by INTEGER, created_at FLOAT NOT NULL);
        INSERT INTO papers (fingerprint, title, created_at) VALUES ('abc', 'Old paper', 1.0);
        CREATE TABLE rubrics (id INTEGER PRIMARY KEY, paper_id INTEGER NOT NULL, content_sha VARCHAR(64) NOT NULL,
                              origin VARCHAR(16) NOT NULL, job_id VARCHAR(16), content TEXT NOT NULL, leaves INTEGER,
                              code_dev INTEGER, created_at FLOAT NOT NULL, UNIQUE (paper_id, content_sha));
    """)
    con.close()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{path.as_posix()}")
    db.reset()
    try:
        db.engine()
        con = sqlite3.connect(path)
        cols = {r[1] for r in con.execute("PRAGMA table_info(papers)")}
        assert {"content_sig", "same_as", "md_job"} <= cols
        assert "mode" in {r[1] for r in con.execute("PRAGMA table_info(rubrics)")}
        assert con.execute("SELECT title, content_sig FROM papers").fetchall() == [("Old paper", None)]
        con.close()
        db.reset()
        db.engine()  # 두 번째로 떠도 아무 일 없다
    finally:
        db.reset()


# ---------------------------------------------------------------- records


def _register(records, tmp_path: Path, fp: str, text: str, mode: str | None, origin: str = "auto",
              job: str = "j1") -> int:
    pid = records.register_paper(fp, None, f"{fp}.md", "md", None)
    records.save_signature(pid, text)
    f = tmp_path / f"{fp}.rubric.json"
    f.write_text(json.dumps(rubric_from(text)))
    records.register_rubric(pid, f, origin, job, mode=mode)
    return pid


def test_find_same_content_reuses_the_rubric_of_the_same_paper_only(temp_db, tmp_path, monkeypatch):
    from web import records

    monkeypatch.setattr(records, "RUBRIC_MODE", "deep")
    a = paper_text(1)
    pa = _register(records, tmp_path, "fp-a", a, "deep", job="ja")
    _register(records, tmp_path, "fp-c", paper_text(3), "deep", job="jc")
    assert records.has_content_candidates()

    pb = records.register_paper("fp-b", None, "b.md", "md", None)
    m = records.find_same_content(pb, reformatted(a))
    assert m is not None and m.paper_id == pa and m.rubric.job_id == "ja"
    assert m.similarity >= paper_match.MIN_SIMILARITY and m.evidence >= paper_match.MIN_EVIDENCE
    assert records.canonical_id(pb) == pa  # 다음에 같은 파일 B가 오면 A의 기준을 바로 쓴다
    assert records.reusable_rubric(records.canonical_id(pb)).job_id == "ja"
    assert "내용이 같은 논문" in records.same_content_note(m)

    pv = records.register_paper("fp-v", None, "v.md", "md", None)
    assert records.find_same_content(pv, revised(a)) is None  # 많이 고친 판은 새로 설계한다

    pd = records.register_paper("fp-d", None, "d.md", "md", None)
    assert records.find_same_content(pd, paper_text(4)) is None
    assert records.get_paper(pd).content_sig  # 못 찾아도 서명은 남긴다(다음 논문이 이 논문을 찾을 수 있게)
    assert records.canonical_id(pd) == pd


def test_linking_never_leaves_a_chain(temp_db, tmp_path, monkeypatch):
    """F가 R에 묶여 있는데 R이 나중에 S에 묶이면 F도 S를 가리킨다."""
    from web import records

    monkeypatch.setattr(records, "RUBRIC_MODE", "deep")
    a = paper_text(1)
    ps = _register(records, tmp_path, "fp-s", a, "deep", job="js")
    pr = _register(records, tmp_path, "fp-r", reformatted(a), "basic", job="jr")  # 지금 방법의 기준이 없다
    pf = records.register_paper("fp-f", None, "f.md", "md", None)
    records.set_paper(pf, same_as=pr)
    assert records.find_same_content(pr, reformatted(a)).paper_id == ps
    assert records.get_paper(pf).same_as == ps and records.canonical_id(pf) == ps
    records.set_paper(ps, same_as=pf)  # 손으로 만든 고리에도 멈춘다
    assert records.canonical_id(pf) in (pf, ps)


def test_rubrics_are_reused_only_for_the_same_scope(temp_db, tmp_path, monkeypatch):
    """재현 범위(addendum)를 적고 만든 기준은 같은 범위일 때만, 범위 없이 만든 기준은 범위가 없을 때만 다시 쓴다."""
    from agent import prepare
    from web import records

    monkeypatch.setattr(records, "RUBRIC_MODE", "deep")
    assert records.scope_sha(" Only Table 3. \n") == prepare.scope_sha("Only Table 3.") is not None
    assert records.scope_sha("  ") is None and prepare.scope_sha(None) is None
    pid = records.register_paper("fp-s", None, "s.md", "md", None)
    f = tmp_path / "scoped.json"
    f.write_text(json.dumps({**rubric_from(paper_text(1)), "addendum_sha": records.scope_sha("Only Table 3.")}))
    records.register_rubric(pid, f, "auto", "jscoped", mode="deep")
    assert records.reusable_rubric(pid) is None
    assert records.reusable_rubric(pid, scope=records.scope_sha("Only Table 3.")).job_id == "jscoped"
    assert records.reusable_rubric(pid, scope=records.scope_sha("Only Table 5.")) is None


def test_rubrics_are_reused_only_for_the_same_design_mode(temp_db, tmp_path, monkeypatch):
    from web import records

    a = paper_text(1)
    pa = _register(records, tmp_path, "fp-a", a, None, job="legacy")  # mode가 없는 예전 자동 기준 = basic
    monkeypatch.setattr(records, "RUBRIC_MODE", "deep")
    assert records.reusable_rubric(pa) is None
    assert not records.has_content_candidates()
    pb = records.register_paper("fp-b", None, "b.md", "md", None)
    assert records.find_same_content(pb, reformatted(a)) is None
    monkeypatch.setattr(records, "RUBRIC_MODE", "basic")
    assert records.reusable_rubric(pa).job_id == "legacy"
    assert records.has_content_candidates()

    # 함께 올린 기준(given)은 같은 파일이면 방법과 상관없이 다시 쓰지만, 근거 문장이 없어 내용으로는 맞추지 않는다
    monkeypatch.setattr(records, "RUBRIC_MODE", "deep")
    pg = _register(records, tmp_path, "fp-g", paper_text(5), None, origin="given", job="given")
    assert records.reusable_rubric(pg).job_id == "given"
    pe = records.register_paper("fp-e", None, "e.md", "md", None)
    assert records.find_same_content(pe, reformatted(paper_text(5))) is None


# ---------------------------------------------------------------- orchestrator (PDF: 글로 바꾼 뒤 맞춰 보기)


def _pdf_job(records, tmp_path: Path, text: str) -> dict:
    paper_dir = tmp_path / "jobs" / "new" / "paper"
    paper_dir.mkdir(parents=True)
    (paper_dir / "paper.pdf").write_bytes(b"%PDF-1.4 new file")
    (paper_dir / "paper.md").write_text(text)  # 첫 Job(--markdown-only)이 만든 글
    (paper_dir / "meta.json").write_text(json.dumps({"title": "Paper"}))
    fid = records.register_paper("fp-new", None, "new.pdf", "pdf", None)
    return {"id": "jnew", "status": "running", "stage": "prepare", "paper_dir": paper_dir.as_posix(),
            "paper_fingerprint": "fp-new", "paper_id": fid, "file_paper_id": fid, "events": [],
            "prepare_pdf": True, "rubric_auto": True, "prepare_match": True}


@pytest.fixture()
def k8s_calls(monkeypatch):
    from web import k8s, orchestrator

    created = []
    monkeypatch.setattr(k8s, "job_state", lambda name: ("succeeded", ""))
    monkeypatch.setattr(k8s, "job_logs", lambda name, tail=300: "")
    monkeypatch.setattr(k8s, "create_job", lambda tpl, name, args: created.append((name, args)))
    monkeypatch.setattr(orchestrator.store, "plan_judging", lambda job, total, code_dev: job.update(
        planned=(total, code_dev)))
    return created


def test_pdf_with_the_same_content_reuses_the_rubric(temp_db, tmp_path, monkeypatch, k8s_calls):
    from web import orchestrator, records

    monkeypatch.setattr(records, "RUBRIC_MODE", "deep")
    a = paper_text(1)
    pa = _register(records, tmp_path, "fp-a", a, "deep", job="ja")
    job = _pdf_job(records, tmp_path, reformatted(a))
    orchestrator.step(job, {"prepare": 1, "agent": 0, "judge": 0, "gpu": 0})
    assert job["stage"] == "queued" and k8s_calls == []
    assert job["paper_id"] == pa and job["rubric_from"] == "ja" and job["rubric_auto"] is False
    assert json.loads((Path(job["paper_dir"]) / "rubric.json").read_text()) == rubric_from(a)
    assert any("내용이 같은 논문" in e["text"] for e in job["events"])
    assert records.get_paper(job["file_paper_id"]).md_job == "jnew"  # 같은 PDF가 다시 오면 이 작업의 글을 쓴다


def test_upload_of_the_same_content_reuses_the_rubric_and_title(temp_db, tmp_path, monkeypatch):
    """웹 업로드(/jobs): 내용이 같은 markdown은 바로, 그 파일을 다시 올리면 같은 파일로 앞 논문의 기준과 제목을 쓴다."""
    from fastapi.testclient import TestClient

    from web import app as web_app, auth, records, store

    async def _noop():
        web_app._ready.set()

    monkeypatch.setattr(web_app, "_orchestrate", _noop)
    monkeypatch.setattr(store, "DATA", tmp_path / "data")
    monkeypatch.setattr(store, "JOBS_DIR", tmp_path / "data" / "web" / "jobs", raising=False)
    monkeypatch.setattr(records, "RUBRIC_MODE", "deep")
    a = paper_text(1)
    pa = _register(records, tmp_path, "fp-a", a, "deep", job="ja")
    records.set_paper(pa, title="The Original Title")
    auth.create_user("admin1", "admin-pass-123", role="admin")
    md = ("# SOME OTHER HEADING\n\n" + reformatted(a)).encode()
    with TestClient(web_app.app, base_url="http://testserver") as client:
        web_app._ready.set()
        h = {"Origin": "http://testserver"}
        assert client.post("/login", data={"username": "admin1", "password": "admin-pass-123"}, headers=h,
                           follow_redirects=False).status_code == 303
        ids = []
        for _ in range(2):  # 처음: 내용으로 맞춤, 두 번째: 같은 파일
            r = client.post("/jobs", files={"paper_file": ("v2.md", md, "text/markdown")}, headers=h,
                            follow_redirects=False)
            assert r.status_code == 303, r.text[:500]
            ids.append(r.headers["location"].rsplit("/", 1)[1])
        # 재현 범위를 적으면 범위 없이 만든 기준을 다시 쓰지 않고, 그 범위를 addendum으로 써서 새로 설계한다
        r = client.post("/jobs", files={"paper_file": ("v2.md", md, "text/markdown")},
                        data={"scope_text": "Only reproduce Table 3."}, headers=h, follow_redirects=False)
        assert r.status_code == 303, r.text[:500]
        scoped = store.load(r.headers["location"].rsplit("/", 1)[1])
    jobs = [store.load(i) for i in ids]
    for job in jobs:
        assert job["paper_id"] == pa and job["rubric_from"] == "ja" and job["stage"] == "queued"
        assert job["title"] == "The Original Title"
    assert scoped["stage"] == "prepare_wait" and scoped["rubric_auto"] and "rubric_from" not in scoped
    assert scoped["scope_text"] == "Only reproduce Table 3."
    assert (Path(scoped["paper_dir"]) / "addendum.md").read_text() == "Only reproduce Table 3."
    assert "내용이 같은 논문" in jobs[0]["events"][0]["text"] and "같은 파일" in jobs[1]["events"][0]["text"]


def test_match_keeps_the_title_of_the_first_paper(temp_db, tmp_path, monkeypatch, k8s_calls):
    from web import orchestrator, records

    monkeypatch.setattr(records, "RUBRIC_MODE", "deep")
    a = paper_text(1)
    pa = _register(records, tmp_path, "fp-a", a, "deep", job="ja")
    records.set_paper(pa, title="The Original Title")
    job = _pdf_job(records, tmp_path, reformatted(a))
    orchestrator.step(job, {"prepare": 1, "agent": 0, "judge": 0, "gpu": 0})
    assert job["paper_id"] == pa
    assert records.get_paper(pa).title == "The Original Title"
    # 이 파일의 첫 제목줄 대신 같은 논문의 제목을 쓴다
    assert job["title"] == "The Original Title" == records.get_paper(job["file_paper_id"]).title


def test_pdf_with_new_content_designs_a_rubric_in_a_second_job(temp_db, tmp_path, monkeypatch, k8s_calls):
    from web import orchestrator, records

    monkeypatch.setattr(records, "RUBRIC_MODE", "deep")
    _register(records, tmp_path, "fp-a", paper_text(1), "deep", job="ja")
    job = _pdf_job(records, tmp_path, paper_text(7))
    busy = {"prepare": 1, "agent": 0, "judge": 0, "gpu": 0}
    orchestrator.step(job, busy)
    assert job["stage"] == "prepare_wait" and job["prepare_round"] == 2 and "prepare_match" not in job
    assert job["prepare_pdf"] is False and job["rubric_auto"] is True
    busy["prepare"] = 0
    orchestrator.step(job, busy)
    name, args = k8s_calls[-1]
    assert name.endswith("r2") and "--make-rubric" in args and "--markdown-only" not in args
    assert job["stage"] == "prepare"
