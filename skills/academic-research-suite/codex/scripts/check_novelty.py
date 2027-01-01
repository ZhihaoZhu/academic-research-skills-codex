"""Validate a post-literature ARS assessment without reading or changing other run state."""
import argparse
import json
import re
from urllib.parse import urlparse
from pathlib import Path


def require(ok, message):
    if not ok:
        raise ValueError(message)


def fields(row, *names):
    require(isinstance(row, dict), "Expected an object")
    for key in names:
        require(isinstance(row.get(key), str) and row[key].strip(), f"Missing {key}")


def decision(row):
    fields(row, "id", "question", "baseline", "challenge", "test", "rationale")
    for key in ("before", "after"):
        scores = row.get(key)
        require(isinstance(scores, list) and len(scores) == 5 and
                all(type(x) is int and 1 <= x <= 5 for x in scores), f"Invalid {key} FINER")
    claims = row.get("claims")
    require(isinstance(claims, list), "Missing claims")
    primary = []
    for claim in claims:
        fields(claim, "claim", "prior", "difference", "consequence", "overlap", "significance")
        require(type(claim.get("primary")) is bool, "Declare primary status")
        require(claim["overlap"] in ("covered", "incremental", "distinct", "unknown"), "Invalid overlap")
        require(claim["significance"] in ("consequential", "limited", "unknown"), "Invalid significance")
        if claim["overlap"] != "unknown" or claim.get("source") is not None:
            fields(claim, "source", "locator")
            source = claim["source"].strip()
            url = urlparse(source)
            require((url.scheme in ("https", "http") and url.hostname)
                    or re.fullmatch(r"10\.\d{4,9}/\S+", source), "Expected a primary URL or DOI")
        if claim["primary"]:
            primary.append(claim)
    require(primary, "Missing primary claim")
    if any(c["overlap"] == "covered" for c in primary):
        return "reframe"
    if any("unknown" in (c["overlap"], c["significance"]) for c in primary):
        return "investigate"
    if any(c["overlap"] == "incremental" or c["significance"] == "limited" for c in primary):
        return "strengthen"
    scores = row["after"]
    if min(scores) < 2 or sum(scores) < 15:
        return "strengthen"
    return "eligible"


def assess(record):
    fields(record, "search_scope")
    ids = record.get("initial_ids")
    rows = record.get("candidates")
    require(isinstance(ids, list) and ids and all(isinstance(i, str) and i.strip() for i in ids)
            and len(set(ids)) == len(ids), "Invalid initial IDs")
    require(isinstance(rows, list), "Missing candidates")
    results = {}
    for row in rows:
        verdict = decision(row)
        require(row["id"] not in results, "Duplicate candidate")
        results[row["id"]] = verdict
    require(set(results) == set(ids), "Reassess every initial candidate")
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    parser.add_argument("--selected", help="Check this candidate for handoff")
    args = parser.parse_args()
    try:
        results = assess(json.loads(args.record.read_text(encoding="utf-8")))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(results, ensure_ascii=False))
    if args.selected is not None:
        raise SystemExit(0 if results.get(args.selected) == "eligible" else 1)
    raise SystemExit(0 if "eligible" in results.values() else 1)
