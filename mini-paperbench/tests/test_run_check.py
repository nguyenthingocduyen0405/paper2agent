"""agent/run_check.py: requirements from imports, and the output check after a run that exited 0."""
import json
from pathlib import Path

from agent.run_check import add_missing_requirements, check_outputs, missing_requirements


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_missing_requirements_from_imports(tmp_path: Path):
    _write(tmp_path / "src" / "train.py", "import os\nimport numpy as np\nimport torch\nimport pynvml\n"
                                         "from sklearn.metrics import f1_score\nfrom model import Net\nfrom . import util\n")
    _write(tmp_path / "src" / "model.py", "import einops\n")
    _write(tmp_path / "requirements.txt", "einops>=0.7\n")
    miss = missing_requirements(tmp_path, (tmp_path / "requirements.txt").read_text())
    assert [(d, i) for d, i, _ in miss] == [("nvidia-ml-py", "pynvml"), ("scikit-learn", "sklearn")]
    assert add_missing_requirements(tmp_path) == ["nvidia-ml-py", "scikit-learn"]
    text = (tmp_path / "requirements.txt").read_text()
    assert text.startswith("einops>=0.7\n") and "nvidia-ml-py  # added by PaperAgent" in text
    assert add_missing_requirements(tmp_path) == []  # idempotent


def test_check_outputs_accepts_real_results(tmp_path: Path):
    _write(tmp_path / "results" / "results.json", json.dumps({"acc": 95.83, "steps": 120}))
    ok, why = check_outputs(tmp_path, "epoch 1 loss 0.31\ndone\n")
    assert ok, why


def test_check_outputs_rejects_swallowed_failures(tmp_path: Path):
    # no result files at all
    ok, why = check_outputs(tmp_path, "FAILED: pynvml is required\n")
    assert not ok and "결과 파일" in why
    # results written but empty
    _write(tmp_path / "results" / "results.json", json.dumps({"status": "no results", "error": "No module named 'x'"}))
    ok, why = check_outputs(tmp_path, "WARNING: experiment failed, skipping\n")
    assert not ok and "측정값" in why
    # numbers present, but a traceback was printed and the script carried on
    _write(tmp_path / "results" / "results.json", json.dumps({"acc": 0.5}))
    log = "Traceback (most recent call last):\n  File \"x.py\", line 1\nTypeError: bad keyword\ncontinuing\n"
    ok, why = check_outputs(tmp_path, log)
    assert not ok and "TypeError" in why
    # a traceback printed while Python shuts down a worker is not an experiment failure
    ok, why = check_outputs(tmp_path, "Exception ignored in: <function _MultiProcessingDataLoaderIter.__del__>\n"
                                      "Traceback (most recent call last):\n  File \"y.py\"\n")
    assert ok, why


def test_check_outputs_manifest(tmp_path: Path):
    _write(tmp_path / "results" / "table1.md", "| method | acc |\n|---|---|\n| ours | 91.2 |\n")
    _write(tmp_path / "results" / "manifest.json", json.dumps({"experiments": [
        {"name": "table1", "status": "ok", "artifacts": ["results/table1.md"]},
        {"name": "fig2", "status": "ok", "artifacts": ["results/fig2.png"]}]}))
    ok, why = check_outputs(tmp_path, "")
    assert not ok and "fig2" in why
    _write(tmp_path / "results" / "fig2.png", "png")
    ok, why = check_outputs(tmp_path, "")
    assert ok, why


def test_check_outputs_without_number_requirement(tmp_path: Path):
    _write(tmp_path / "results" / "proof.txt", "unsat\nverified\n")
    assert not check_outputs(tmp_path, "")[0]
    assert check_outputs(tmp_path, "", require_numbers=False)[0]
