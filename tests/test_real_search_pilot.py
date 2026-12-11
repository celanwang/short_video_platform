import subprocess

import pytest

from samples.real_search_pilot import run


@pytest.fixture
def history(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Pilot test")
    git("config", "user.email", "pilot@example.invalid")
    git("config", "commit.gpgsign", "false")
    product = tmp_path / "short_video_platform/search.py"
    product.parent.mkdir()
    product.write_text("baseline\n")
    git("add", "short_video_platform/search.py")
    git("commit", "-qm", "baseline product")
    monkeypatch.setattr(run, "BASELINE", git("rev-parse", "HEAD"))
    for name in run.INPUTS:
        label = tmp_path / name
        label.parent.mkdir(parents=True, exist_ok=True)
        label.write_text("frozen\n")
    git("add", *run.INPUTS)
    git("commit", "-qm", "frozen inputs")
    monkeypatch.setattr(run, "FROZEN", git("rev-parse", "HEAD"))
    monkeypatch.setattr(run, "ROOT", tmp_path)
    return git, product


def test_candidate_provenance_never_passes_as_baseline(history):
    git, product = history
    baseline = run.provenance(None)
    assert baseline["tested_commit"] == run.BASELINE
    assert baseline["checkout_commit"] == run.FROZEN

    product.write_text("changed product\n")
    git("add", "short_video_platform/search.py")
    git("commit", "-qm", "candidate product")
    head = git("rev-parse", "HEAD")
    with pytest.raises(ValueError, match="differs from baseline"):
        run.provenance(None)
    with pytest.raises(ValueError, match="full HEAD SHA"):
        run.provenance(head[:7])
    candidate = run.provenance(head)
    assert candidate["mode"] == "candidate" and candidate["tested_commit"] == head
    assert candidate["config"] == baseline["config"]
    product.write_text("uncommitted change\n")
    with pytest.raises(ValueError, match="clean checkout"):
        run.provenance(head)


def test_frozen_labels_and_baseline_outputs_cannot_be_replaced(history):
    git, product = history
    (run.ROOT / run.INPUTS[0]).write_text("changed index description\n")
    with pytest.raises(ValueError, match="frozen sample"):
        run.provenance(git("rev-parse", "HEAD"))
    preserved = run.ROOT / "var/p0-real/results"
    with pytest.raises(ValueError, match="preserved baseline"):
        run.output_directory(preserved / "new-child")
    allocated = product.parent
    with pytest.raises(ValueError, match="must be empty"):
        run.output_directory(allocated)
    assert product.read_text() == "baseline\n"
