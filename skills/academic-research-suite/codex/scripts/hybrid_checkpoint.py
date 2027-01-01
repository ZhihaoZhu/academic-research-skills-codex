#!/usr/bin/env python3
"""Validate a private hybrid decision record. Only the live session can attest the replies."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

# Support isolated Python (-I) without searching the project for the policy.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from delegated_checkpoint import mode_directives, text, transition, unique_fields

REVISION_CHOICES = ("writing", "evidence", "contribution", "validate", "stop")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def approval(data, name):
    answer = data.get(name)
    require(isinstance(answer, dict) and answer.get("approved") is True
            and text(answer.get("user_words")), f"Await author decision: {name}")
    return answer


def sha(value):
    return text(value) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def artifact(folder, answer, name):
    """Compare the actual plan or result summary to the digest approved by the author."""
    require(text(answer.get(name)), f"Missing {name} evidence path")
    path = folder / answer[name]
    require(path.is_file() and not path.is_symlink() and path.stat().st_size, f"Missing {name} evidence")
    fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
    require(answer.get(name + "_sha256") == fingerprint, f"Changed {name} evidence")
    return fingerprint


def check(data, run_id, *, folder=None, before=None, research_loop=False, selected=None,
          novelty_sha256=None, subject=None, state=None):
    require(isinstance(data, dict) and text(run_id) and data.get("run_id") == run_id
            and data.get("mode") == "hybrid", "Missing or mismatched hybrid run")
    result = dict(action="advance", mode="hybrid", run_id=run_id, before=before)
    if before == "revision":
        answer = approval(data, "revision")
        require(sha(subject) and answer.get("subject") == subject, "Stale evaluation decision")
        require(answer.get("choice") in REVISION_CHOICES, "Unknown revision choice")
        result.update(choice=answer["choice"], subject=subject)
        if answer["choice"] == "stop":
            result["action"] = "stop"
        return result

    words = data.get("user_words")
    require(text(words), "Missing original run instruction")
    directives = mode_directives(words)
    require(directives == ["checkpoint_mode=hybrid"] or (research_loop and not directives),
            "Missing or conflicting hybrid mode")
    require(before in ("method", "pilot", "main", "writing"), "Unknown checkpoint")
    if state is not None:
        require(isinstance(state, dict) and state.get("run_id") == run_id
                and state.get("mode") == "hybrid" and before == "writing", "Wrong transition")
        target = transition(state)
        result.update(actor="codex-hybrid", next_stage=target, checkpoint_id=state["checkpoint_id"],
                      stage=state["stage"], outcome=state["outcome"], evidence=state["evidence"])
        if not research_loop and target in ("4", "4'"):
            review = check(data, run_id, before="revision", subject=subject)
            require(review["choice"] in ("writing", "evidence", "contribution"),
                    "Await author revision direction")
            result["revision"] = review["choice"]
        if data.get("entry") == "existing":
            require(state["stage"] != "1" and selected is None and novelty_sha256 is None,
                    "Existing manuscript entry cannot bypass research")
            return result

    direction = approval(data, "direction")
    require(text(selected) and direction.get("selected") == selected, "Direction mismatch")
    if data.get("entry") != "replication" or novelty_sha256 is not None:
        require(sha(novelty_sha256) and direction.get("novelty_sha256") == novelty_sha256,
                "Direction does not match the ARS assessment")
    result["selected"] = selected
    if before == "method":
        require("pilot" not in data, "Reconcile the existing pilot decision before redesign")
        return result

    method = approval(data, "method")
    require(method.get("selected") == selected and sha(method.get("plan_sha256")),
            "Method does not match the selected direction or lacks a plan")
    require(type(method.get("pilot_required")) is bool, "Author must resolve pilot applicability")
    result["plan_sha256"] = artifact(folder, method, "plan")
    if not method["pilot_required"]:
        require(text(method.get("no_pilot_reason")) and before != "pilot" and "pilot" not in data,
                "Missing justification or unapproved pilot")
    elif before == "pilot":
        require("pilot" not in data, "Pilot already decided. Check the latest author instructions.")
    else:
        pilot = approval(data, "pilot")
        require(pilot.get("plan_sha256") == method["plan_sha256"] and sha(pilot.get("results_sha256"))
                and pilot.get("choice") == "continue", "Pilot requires author direction")
        result["results_sha256"] = artifact(folder, pilot, "results")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--research-loop", action="store_true", help="Use Research Loop's hybrid default")
    parser.add_argument("--selected")
    parser.add_argument("--novelty-sha256")
    parser.add_argument("--subject", help="Fingerprint of the current evaluation decision")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--before", choices=("method", "pilot", "main", "writing", "revision"))
    group.add_argument("--transition", type=Path)
    args = parser.parse_args()
    try:
        raw = args.record.read_bytes()
        state = (json.loads(args.transition.read_bytes(), object_pairs_hook=unique_fields)
                 if args.transition else None)
        require(not args.transition or isinstance(state, dict), "Invalid checkpoint")
        result = check(json.loads(raw, object_pairs_hook=unique_fields), args.run_id,
                       folder=args.record.parent, before=args.before or "writing", research_loop=args.research_loop,
                       selected=args.selected, novelty_sha256=args.novelty_sha256,
                       subject=args.subject, state=state)
        result["record_sha256"] = hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, RecursionError, TypeError) as exc:
        result = {"action": "hold", "reason": str(exc)}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["action"] in ("advance", "stop") else 1


if __name__ == "__main__":
    raise SystemExit(main())
