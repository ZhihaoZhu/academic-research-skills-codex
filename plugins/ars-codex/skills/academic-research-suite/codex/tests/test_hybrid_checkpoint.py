"""Run hybrid decisions through the same isolated CLI used by Research Loop."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/hybrid_checkpoint.py"


@pytest.fixture
def record(tmp_path):
    sample = (ROOT / "hybrid-checkpoints.md").read_text().split("```json")[1].split("```")[0]
    (tmp_path / "plan.md").write_text("plan")
    (tmp_path / "pilot.md").write_text("results")
    return json.loads(sample.replace("<record digest>", "a"*64).replace("<plan digest>", hashlib.sha256(b"plan").hexdigest())
                      .replace("<results digest>", hashlib.sha256(b"results").hexdigest()).replace("<direct project request>", "checkpoint_mode=hybrid"))


def call(tmp_path, record, *args, allow=True):
    source = tmp_path / "answers.json"
    source.write_text(json.dumps(record) if isinstance(record, dict) else record)
    cmd = [sys.executable, "-I", "-B", str(SCRIPT), str(source), "--run-id", "study-01", *args]
    proc = subprocess.run(cmd, text=True, capture_output=True)
    assert proc.returncode == (0 if allow else 1), (proc.stdout, proc.stderr)
    result = json.loads(proc.stdout)
    assert result["action"] == ("advance" if allow else "hold")
    assert "user_words" not in proc.stdout
    return result


BASE = ["--selected", "q2", "--novelty-sha256", "a"*64]


def test_stops_in_order(tmp_path, record):
    direction, method, pilot = (record.pop(k) for k in ("direction", "method", "pilot"))
    for name, item, before in (("direction", direction, "method"), ("method", method, "pilot"),
                               ("pilot", pilot, "main")):
        call(tmp_path, record, *BASE, "--before", before, allow=False)
        record[name] = dict(item, approved=1)
        call(tmp_path, record, *BASE, "--before", before, allow=False)
        record[name] = item
        call(tmp_path, record, *BASE, "--before", before)
    call(tmp_path, record, *BASE, "--before", "writing")


def test_scope_and_provenance(tmp_path, record):
    args = [*BASE, "--before", "writing"]
    for words in ("ordinary", "checkpoint_mode=delegated", "checkpoint_mode=interactive",
                  "> checkpoint_mode=hybrid", "~~~\ncheckpoint_mode=hybrid\n~~~",
                  "checkpoint_mode=hybrid\ncheckpoint_mode=delegated"):
        call(tmp_path, dict(record, user_words=words), *args, allow=False)
    call(tmp_path, dict(record, user_words="Research this"), *args, "--research-loop")
    call(tmp_path, dict(record, user_words="checkpoint_mode=interactive"), *args, "--research-loop", allow=False)
    call(tmp_path, dict(record, run_id="different"), *args, allow=False)
    call(tmp_path, dict(record, mode="interactive"), *args, allow=False)
    call(tmp_path, record, "--selected", "q1", "--novelty-sha256", "a"*64, "--before", "writing", allow=False)
    call(tmp_path, record, "--selected", "q2", "--novelty-sha256", "f"*64, "--before", "writing", allow=False)
    call(tmp_path, '{"mode":"hybrid",' + json.dumps(record)[1:], *args, allow=False)
    for field, value in (("choice", "redesign"), ("plan_sha256", "0"*64), ("user_words", "")):
        call(tmp_path, dict(record, pilot=dict(record["pilot"], **{field: value})), *args, allow=False)


def test_theory_needs_explicit_reason(tmp_path, record):
    del record["pilot"]
    record["method"]["pilot_required"] = False
    call(tmp_path, record, *BASE, "--before", "writing", allow=False)
    record["method"]["no_pilot_reason"] = "Author selected a proof-only plan"
    call(tmp_path, record, *BASE, "--before", "writing")
    call(tmp_path, record, *BASE, "--before", "pilot", allow=False)


def test_transitions_and_review_binding(tmp_path, record):
    doc = (ROOT / "delegated-checkpoints.md").read_text()
    state = json.loads(doc.split("```json")[1].split("```")[0])
    state.update(mode="hybrid", run_id=record["run_id"])
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state))
    args = ["--transition", str(path), "--subject", "d"*64]
    call(tmp_path, record, *BASE, *args, allow=False)
    record["revision"] = dict(approved=True, user_words="Improve evidence", choice="evidence", subject="d"*64)
    result = call(tmp_path, record, *BASE, *args)
    assert result["actor"] == "codex-hybrid" and result["next_stage"] == "4"
    call(tmp_path, record, "--before", "revision", "--subject", "e"*64, allow=False)
    call(tmp_path, record, "--before", "revision", "--subject", "d"*64)
    state.update(stage="2.5", outcome="FAIL")
    path.write_text(json.dumps(state))
    call(tmp_path, record, *BASE, *args, allow=False)
    state.update(stage="1", outcome="complete")
    path.write_text(json.dumps(state))
    assert call(tmp_path, record, *BASE, *args)["next_stage"] == "2"
    state["checks"]["within_budget"] = False
    path.write_text(json.dumps(state))
    call(tmp_path, record, *BASE, *args, allow=False)


def test_existing_manuscript_cannot_skip_original_research(tmp_path, record):
    doc = (ROOT / "delegated-checkpoints.md").read_text()
    state = json.loads(doc.split("```json")[1].split("```")[0])
    state.update(stage="2", outcome="complete", mode="hybrid", run_id=record["run_id"])
    p = tmp_path / "s.json"
    p.write_text(json.dumps(state))
    existing = dict(entry="existing", mode="hybrid", run_id="study-01", user_words="checkpoint_mode=hybrid")
    call(tmp_path, existing, "--transition", str(p))
    state.update(stage="1")
    p.write_text(json.dumps(state))
    call(tmp_path, existing, "--transition", str(p), allow=False)


@pytest.mark.parametrize("name", ["plan.md", "pilot.md"])
def test_stale_artifact_blocks_resume(tmp_path, record, name):
    (tmp_path / name).write_text("changed")
    call(tmp_path, record, *BASE, "--before", "writing", allow=False)


def test_only_replication_can_omit_novelty(tmp_path, record):
    record["direction"].pop("novelty_sha256")
    args = ["--selected", "q2", "--before", "main"]
    call(tmp_path, record, *args, allow=False)
    call(tmp_path, dict(record, entry="replication"), *args)


@pytest.mark.parametrize("choice", ["stop", "redesign", "continue"])
def test_pilot_cannot_be_restarted_on_an_old_answer(tmp_path, record, choice):
    record["pilot"]["choice"] = choice
    call(tmp_path, record, *BASE, "--before", "pilot", allow=False)
    call(tmp_path, record, *BASE, "--before", "main", allow=choice == "continue")
