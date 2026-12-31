#!/usr/bin/env python3
"""Check one Codex pipeline transition. Only the caller can verify user provenance."""
import argparse
import hashlib
import json
from pathlib import Path

# The next stage is derived, never accepted from a report or the caller.
ROUTES = {
    "1": {"complete": "2"},
    "2": {"complete": "2.5"},
    "2.5": {"PASS": "3"},
    "3": {"Accept": "4.5", "Minor": "4", "Major": "4"},
    "4": {"complete": "3'"},
    "3'": {"Accept": "4.5", "Minor": "4.5", "Major": "4'"},
    "4'": {"complete": "4.5"},
    "4.5": {"PASS": "5"},
}
CHECKS = {
    "grant_current", "in_scope", "within_budget", "evidence_current",
    "required_steps_passed", "author_inputs_resolved", "no_stop_requested",
}
FIELDS = {"mode", "run_id", "checkpoint_id", "stage", "outcome", "checks",
          "evidence", "reason"}


def text(value):
    return isinstance(value, str) and bool(value.strip())


def decide(grant, state):
    """Return a receipt. Missing inputs or unrecognized cases cannot advance."""
    def hold(reason):
        return {"action": "hold", "reason": reason}

    if not isinstance(state, dict) or state.get("mode") != "delegated":
        return hold("interactive or inactive")
    if set(state) != FIELDS or not all(text(state[k]) for k in FIELDS - {"checks"}):
        return hold("invalid checkpoint or missing evidence")
    if (not isinstance(grant, dict) or set(grant) != {"run_id", "user_words"}
            or grant["run_id"] != state["run_id"] or not text(grant["user_words"])):
        return hold("missing or mismatched delegation")
    directives = []
    fence = None
    for line in grant["user_words"].splitlines():
        marker = line.lstrip()[:3]
        if marker in ("```", "~~~"):
            if fence is None:
                fence = marker
            elif marker == fence:
                fence = None
        elif not fence and line.startswith("checkpoint_mode="):
            directives.append(line.rstrip())
    if directives != ["checkpoint_mode=delegated"]:
        return hold("missing or ambiguous mode")
    stage = state["stage"]
    target = ROUTES.get(stage, {}).get(state["outcome"])
    if not target:
        return hold("decision outside delegated transitions")
    checks = state["checks"]
    if not isinstance(checks, dict) or set(checks) != CHECKS:
        return hold("incomplete or unknown checks")
    failed = sorted(k for k in CHECKS if checks[k] is not True)
    if failed:
        return hold("unresolved: " + ", ".join(failed))
    return {
        "action": "advance", "actor": "codex-delegated", "next_stage": target,
        "grant_sha256": hashlib.sha256(grant["user_words"].encode()).hexdigest(),
        **state,
    }


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("grant", type=Path)
    parser.add_argument("checkpoint", type=Path)
    args = parser.parse_args()
    try:
        result = decide(*(json.loads(path.read_text(encoding="utf-8"),
                                     object_pairs_hook=unique_fields)
                          for path in (args.grant, args.checkpoint)))
    except (OSError, ValueError, RecursionError):
        result = {"action": "hold", "reason": "unreadable or invalid JSON input"}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["action"] == "advance" else 1


if __name__ == "__main__":
    raise SystemExit(main())
