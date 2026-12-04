from __future__ import annotations

import zlib

from fastapi.testclient import TestClient

from web import app as web_app
from web import auth, preflight


def _make_pdf(stream_body: bytes, *, with_font: bool = True, with_image: bool = False, compress: bool = True) -> bytes:
    payload = zlib.compress(stream_body) if compress else stream_body
    parts = [b"%PDF-1.4\n"]
    if with_font:
        parts.append(b"1 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
    if with_image:
        parts.append(b"2 0 obj\n<< /Type /XObject /Subtype /Image /Width 100 /Height 100 >>\nendobj\n")
    parts.append(b"3 0 obj\n<< /Length " + str(len(payload)).encode() + b" >>\nstream\n")
    parts.append(payload)
    parts.append(b"\nendstream\nendobj\n%%EOF\n")
    return b"".join(parts)


def test_preflight_clean_ml_paper_including_theorems():
    # ML paper with Theorem 1 & Lemma 1 PLUS real PyTorch/CIFAR experiments must stay "ok" (no pure_theory false positive)
    body = (
        "# Fast Optimization for Small Convolutional Networks\n\n"
        "Abstract: We propose a simple adaptive momentum update for PyTorch neural networks "
        "evaluated on synthetic Gaussian mixtures and CIFAR-10. Theorem 1 and Lemma 1 prove convergence.\n\n"
        + ("We train a lightweight 5-layer ConvNet from scratch with SGD for 50 epochs and report test accuracy. " * 40)
    )
    res = preflight.analyze_paper(body.encode("utf-8"), "fast_opt.md")
    assert res["status"] == "ok"
    assert res["findings"] == []
    assert res["title_guess"] == "Fast Optimization for Small Convolutional Networks"


def test_preflight_detects_inherent_force_majeure_categories():
    cases = [
        (
            "survey",
            "# Containerization for High Performance Computing Systems: Survey and Prospects\n\n"
            "In this survey we review container technologies and compare published benchmarks.\n"
            + ("Background discussion on orchestration approaches and literature taxonomy. " * 40),
        ),
        (
            "position_policy",
            "# Position: Foundation Models Require Independent Regulatory Governance\n\n"
            "This position paper discusses policy recommendations and ethical implications for AI governance.\n"
            + ("Legal and institutional analysis of auditing frameworks across jurisdictions. " * 40),
        ),
        (
            "pure_theory",
            "# Tight Minimax Convergence Rates in Banach Spaces\n\n"
            "Theorem 1 establishes an optimal bound. Lemma 1 and Proposition 2 provide the auxiliary inequalities. "
            "Proof of Theorem 1 follows from Corollary 1.\n"
            + ("Let X be a reflexive normed space and consider a sequence of convex operators satisfying Lipshitz smoothness. " * 40),
        ),
        (
            "human_wetlab",
            "# Understanding Clinician Trust in Decision Support Tools\n\n"
            "After IRB approval, we conducted semi-structured interviews and a randomized controlled trial with 48 participants.\n"
            + ("Qualitative thematic coding of interview transcripts revealed key usability tensions. " * 40),
        ),
        (
            "systems_hw",
            "# A Hardware-Software Co-Design for Efficient Secure Containers\n\n"
            "We modify the Linux kernel 6.7 and propose Intel PKS hardware extensions evaluated with gem5 simulation.\n"
            + ("Detailed memory isolation analysis for hypervisor and guest kernel pages. " * 40),
        ),
        (
            "physical_robotics",
            "# Tactile Manipulation with a Real-World Robot Arm\n\n"
            "We deploy our policy on a Franka Emika physical robot arm and run real-world robotic trials.\n"
            + ("Force-torque sensor readings are recorded at 1kHz during physical contact grasping. " * 40),
        ),
        (
            "closed_or_dataset_only",
            "# Large-Scale Ad Ranking on Internal Production Logs\n\n"
            "Experiments use a proprietary dataset of commercial search logs that cannot be publicly released.\n"
            + ("Online A/B metrics are reported over daily production traffic in the serving cluster. " * 40),
        ),
    ]
    for expected_code, body in cases:
        res = preflight.analyze_paper(body.encode("utf-8"), f"{expected_code}.md")
        assert res["status"] == "bad", expected_code
        matched = [f for f in res["findings"] if f["code"] == expected_code]
        assert matched, f"missing {expected_code} in {res['findings']}"
        assert matched[0]["category"] == "inherent"


def test_preflight_detects_environment_constraints():
    body = (
        "# Robust 3D Vision-Language Fine-Tuning\n\n"
        "We fine-tune open_clip ViT-B/32 and evaluate LLaVA-1.5 on ImageNet-1K using 8x A100 GPUs "
        "with pytorch3d and diff-gaussian-rasterization extensions.\n"
        + ("Adversarial robustness experiments across multiple downstream benchmarks. " * 40)
    )
    res = preflight.analyze_paper(body.encode("utf-8"), "robust_clip_3d.md")
    assert res["status"] == "warn"
    by_code = {f["code"]: f for f in res["findings"]}
    assert {"offline_pretrained", "large_compute", "non_python_or_custom_cuda"} <= set(by_code)
    for code in ("offline_pretrained", "large_compute", "non_python_or_custom_cuda"):
        assert by_code[code]["category"] == "environment"


def test_preflight_pdf_extraction_and_scanned_detection():
    scanned = _make_pdf(b"", with_font=False, with_image=True, compress=False)
    res_scan = preflight.analyze_paper(scanned, "scan.pdf")
    assert res_scan["status"] == "bad"
    assert any(f["code"] == "scanned_pdf" and f["category"] == "inherent" for f in res_scan["findings"])

    survey_stream = b"BT /F1 12 Tf (A Comprehensive Survey of Container Systems in HPC) Tj ET"
    pdf_survey = _make_pdf(survey_stream, with_font=True, with_image=False, compress=True)
    res_pdf = preflight.analyze_paper(pdf_survey, "hpc.pdf")
    assert res_pdf["status"] == "bad"
    assert any(f["code"] == "survey" for f in res_pdf["findings"])
    assert not any(f["code"] == "scanned_pdf" for f in res_pdf["findings"])

    cid_pdf = _make_pdf(b"BT /F1 10 Tf <00410042> Tj ET", with_font=True, with_image=True, compress=True)
    res_cid = preflight.analyze_paper(cid_pdf, "korean_paper.pdf")
    assert not any(f["code"] == "scanned_pdf" for f in res_cid["findings"])


def test_parse_arxiv_abs_html():
    sample = (
        '<html><head>'
        '<meta name="citation_title" content="Attention Is All You Need" />'
        '<meta content="We train on WMT 2014 &amp; evaluate BLEU." name="citation_abstract" />'
        '</head><body><span class="primary-subject">Number Theory (math.NT)</span></body></html>'
    )
    title, abstract, cat = preflight.parse_arxiv_abs_html(sample)
    assert title == "Attention Is All You Need"
    assert abstract == "We train on WMT 2014 & evaluate BLEU."
    assert cat == "math.NT"


def test_guide_empty_state_and_preflight_endpoint(temp_db, monkeypatch):
    async def _noop():
        web_app._ready.set()

    monkeypatch.setattr(web_app, "_orchestrate", _noop)
    auth.create_user("tester", "test-pass-123", role="user")

    with TestClient(web_app.app, base_url="http://testserver") as client:
        web_app._ready.set()

        assert client.get("/guide", follow_redirects=False).status_code == 303
        assert client.post("/api/preflight", headers={"Origin": "http://testserver"}).status_code == 401

        r = client.post(
            "/login",
            data={"username": "tester", "password": "test-pass-123"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert r.status_code == 303

        assert client.post("/api/preflight", headers={"Origin": "https://evil.example"}).status_code == 403

        rg = client.get("/guide")
        assert rg.status_code == 200
        assert "잘 되는 논문" in rg.text
        assert "현재 실행 환경 제약" in rg.text
        assert "본질적·물리적 불가항력" in rg.text
        assert "불가항력 논문 세부 기준" in rg.text

        ri = client.get("/")
        assert ri.status_code == 200
        assert "/guide" in ri.text
        assert "불가항력" in ri.text

        rn = client.get("/new", params={"scope": "표 1만 재현"})
        assert rn.status_code == 200
        assert "표 1만 재현" in rn.text
        assert 'id="preflight"' in rn.text
        assert "본질적·물리적 불가항력" in rn.text

        survey_md = ("# A Survey of Deep Learning Systems\n\nIn this survey we review prior papers.\n" + "text " * 500).encode()
        rp = client.post(
            "/api/preflight",
            files={"paper_file": ("survey.md", survey_md, "text/markdown")},
            headers={"Origin": "http://testserver"},
        )
        assert rp.status_code == 200
        data = rp.json()
        assert data["status"] == "bad"
        assert any(f["code"] == "survey" and f["category"] == "inherent" for f in data["findings"])

        rbad = client.post(
            "/api/preflight",
            data={"arxiv_url": "http://169.254.169.254/latest/meta-data/"},
            headers={"Origin": "http://testserver"},
        )
        assert rbad.status_code == 400

        monkeypatch.setattr(
            preflight,
            "fetch_arxiv_metadata",
            lambda aid, opener=None: (
                "Attention Is All You Need",
                "We train on WMT 2014 English-to-French with 36M sentences for 3.5 days on 8 P100 GPUs.",
                "cs.CL",
            ),
        )
        ra = client.post(
            "/api/preflight",
            data={"arxiv_url": "1706.03762"},
            headers={"Origin": "http://testserver"},
        )
        assert ra.status_code == 200
        adata = ra.json()
        assert adata["kind"] == "arxiv"
        assert adata["title_guess"] == "Attention Is All You Need"
        assert adata["status"] == "warn"
        assert any(f["code"] == "large_compute" and f["category"] == "environment" for f in adata["findings"])
