"""Run without network or model access."""
import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checker = load("check_novelty")
planner = load("ars_codex_full_runtime")


class TestNovelty(unittest.TestCase):
    def setUp(self):
        guide = (ROOT / "novelty-reassessment.md").read_text()
        self.record = json.loads(guide.split("```json")[1].split("```")[0])
        self.row = self.record["candidates"][0]
        self.claim = self.row["claims"][0]

    def test_covered_rule_survives_no_compensation(self):
        self.assertEqual(checker.assess(self.record), {"q1": "reframe"})
        self.row["after"] = [5] * 5
        self.row["claims"].append(dict(self.claim, overlap="distinct", significance="consequential"))
        self.assertEqual(checker.decision(self.row), "reframe")
        self.claim["primary"] = False
        self.assertEqual(checker.decision(self.row), "eligible")

    def test_unknown_and_limited(self):
        self.claim.update(source=None, overlap="unknown")
        self.assertEqual(checker.decision(self.row), "investigate")
        self.claim.update(overlap="distinct")
        with self.assertRaises(ValueError):
            checker.assess(self.record)
        self.claim.update(source="Example, Table 1")
        with self.assertRaises(ValueError):
            checker.decision(self.row)
        self.claim.update(source="10.1234/example", locator="")
        with self.assertRaises(ValueError):
            checker.decision(self.row)
        self.claim.update(locator="Table 1")
        self.assertEqual(checker.decision(self.row), "strengthen")
        self.claim.update(significance="consequential", overlap="incremental")
        self.assertEqual(checker.decision(self.row), "strengthen")

    def test_missing_evidence_or_candidates(self):
        for key in ("challenge", "test", "baseline", "before", "after", "claims"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                checker.decision(dict(self.row, **{key: None}))
        self.record["initial_ids"].append("q2")
        with self.assertRaises(ValueError):
            checker.assess(self.record)
        self.record["candidates"].append(copy.deepcopy(self.row))
        with self.assertRaises(ValueError):
            checker.assess(self.record)

    def test_selected_check(self):
        other = copy.deepcopy(self.row)
        other["id"] = "q2"
        other["after"] = [4]*5
        other["claims"][0].update(overlap="distinct", significance="consequential")
        self.record["initial_ids"].append("q2")
        self.record["candidates"].append(other)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "record.json"
            path.write_text(json.dumps(self.record))
            for key, code in [("q1", 1), ("q2", 0), ("missing", 1)]:
                result = subprocess.run([sys.executable, checker.__file__, str(path), "--selected", key],
                                        capture_output=True)
                self.assertEqual(result.returncode, code, result.stderr)

    def test_routes(self):
        for mode in ("full", "quick", "socratic", "fact-check", "lit-review", "systematic-review"):
            plan = planner.plan_request("[direct-mode] deep-research " + mode, {})
            reads = plan["required_read_paths"]
            self.assertEqual("codex/novelty-reassessment.md" in reads, mode in ("quick", "full"))
            if mode in ("quick", "full"):
                self.assertIn("codex/local-literature-search.md", reads)
        self.assertIn("codex/novelty-reassessment.md",
                      planner.plan_request("/ars-full", {})["required_read_paths"])
