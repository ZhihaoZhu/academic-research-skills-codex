"""Exercise the decision policy and the existing passport ledger together."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "codex/scripts/delegated_checkpoint.py"
spec = importlib.util.spec_from_file_location("delegated_checkpoint", SCRIPT)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)
GRANT = {"run_id": "paper-07", "user_words": "Continue ars-full.\ncheckpoint_mode=delegated"}


@pytest.fixture
def state():
    # Keep the documented example executable.
    doc = (ROOT / "codex/delegated-checkpoints.md").read_text(encoding="utf-8")
    return json.loads(doc.split("```json\n")[1].split("```")[0])


@pytest.mark.parametrize("stage,outcome,target", [
    ("1", "complete", "2"), ("2", "complete", "2.5"), ("2.5", "PASS", "3"),
    ("3", "Accept", "4.5"), ("3", "Minor", "4"), ("3", "Major", "4"),
    ("4", "complete", "3'"), ("3'", "Accept", "4.5"), ("3'", "Minor", "4.5"),
    ("3'", "Major", "4'"), ("4'", "complete", "4.5"), ("4.5", "PASS", "5"),
])
def test_routes(state, stage, outcome, target):
    result = policy.decide(GRANT, dict(state, stage=stage, outcome=outcome))
    assert result["actor"] == "codex-delegated"
    assert result["next_stage"] == target
    assert "user_words" not in result


@pytest.mark.parametrize("stage,outcome", [
    ("3", "Reject"), ("3'", "user_review_required"), ("2.5", "FAIL"),
    ("4.5", "FAIL"), ("4.5", "complete"), ("5", "complete"), ("6", "done"),
    ("unknown", "Accept"), ("3", None),
])
def test_no_override(state, stage, outcome):
    assert policy.decide(GRANT, dict(state, stage=stage, outcome=outcome))["action"] == "hold"


def test_no_implicit_or_stale_approval(state):
    for words in ["overnight", "checkpoint_mode=interactive", "> checkpoint_mode=delegated",
                  "```text\ncheckpoint_mode=delegated\n```", "    checkpoint_mode=delegated",
                  GRANT["user_words"] + "\ncheckpoint_mode=interactive"]:
        assert policy.decide(dict(GRANT, user_words=words), state)["action"] == "hold"
    for update in [{"mode": "interactive"}, {"run_id": "other"}, {"checks": {}},
                   {"next_stage": "5"}, {"evidence": ""}]:
        assert policy.decide(GRANT, {**state, **update})["action"] == "hold"
    for key in state:
        assert policy.decide(GRANT, {k: v for k, v in state.items() if k != key})["action"] == "hold"
    for check in policy.CHECKS:
        for value in [False, None, 1, "true"]:
            checks = {**state["checks"], check: value}
            assert policy.decide(GRANT, dict(state, checks=checks))["action"] == "hold"


def test_cli_and_ledger(tmp_path, state):
    grant = tmp_path / "grant.json"
    source = tmp_path / "checkpoint.json"
    grant.write_text(json.dumps(GRANT))
    command = [sys.executable, str(SCRIPT), str(grant), str(source)]
    for invalid in ['{"mode":"interactive",' + json.dumps(state)[1:], "{bad"]:
        source.write_text(invalid)
        result = subprocess.run(command, capture_output=True, text=True)
        assert result.returncode == 1 and json.loads(result.stdout)["action"] == "hold"
    source.write_text(json.dumps(state))
    receipt = tmp_path / "receipt.json"
    receipt.write_bytes(subprocess.check_output(command))
    decision = json.loads(receipt.read_text())
    checkpoint_id = decision["checkpoint_id"]
    ledger = [sys.executable, str(ROOT / "ars/scripts/run_ledger.py")]
    passport_path = tmp_path / "passport.yaml"
    passport_path.write_text("run_id: paper-07\n")
    passport = ["--passport-path", str(passport_path)]
    entry = tmp_path / "entry.json"
    for record in [
        dict(kind="initial_instructions", user_words=GRANT["user_words"]),
        dict(kind="checkpoint_opened", checkpoint_id=checkpoint_id, stage="3",
             checkpoint_type="MANDATORY", question="Proceed with minor revisions?"),
        dict(kind="file_reference", role="delegated decision", path=receipt.name),
        dict(kind="checkpoint_closed", checkpoint_id=checkpoint_id,
             answer="delegated:" + decision["next_stage"], user_words=GRANT["user_words"]),
    ]:
        entry.write_text(json.dumps(record))
        subprocess.run(ledger + ["append", *passport, "--entry-file", str(entry)], check=True)
    status = json.loads(subprocess.check_output(ledger + ["report", *passport]))
    assert not status["awaiting_answer"]
    assert not status["cannot_confirm"]
