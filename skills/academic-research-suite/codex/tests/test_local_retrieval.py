import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).parents[1] / "scripts/local_retrieval.py"
spec = importlib.util.spec_from_file_location("local_retrieval", SCRIPT)
search = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(search)
except ModuleNotFoundError as exc:
    if exc.name != "numpy":
        raise
    raise unittest.SkipTest("local retrieval requires numpy") from exc
np = search.np


class RetrievalTests(unittest.TestCase):
    def test_two_queries(self):
        plan = {"overview": "Research question", "keywords": ["credit assignment", "curriculum"]}
        self.assertEqual(search.queries_from(plan), ("Research question", "credit assignment, curriculum"))
        for bad in [["one"], ["one", "ONE"], ["a", "b", "c", "d", "e"], ["a", " "]]:
            with self.assertRaises(ValueError):
                search.queries_from(dict(plan, keywords=bad))

    def test_small_shortlist_reorders_shared_paths(self):
        a = [f"a{i}" for i in range(1, 26)]
        b = [f"b{i}" for i in range(1, 26)]
        self.assertEqual(search.merge(a, b, 20), a[:20])
        b[7] = "a22"
        self.assertEqual(search.merge(a, b, 20), a[:8] + ["a22"] + a[8:19])
        self.assertEqual(search.merge(a + a, b + b, 100), search.merge(a, b, 100))
        self.assertEqual(len(search.merge(a, b, 100)), 49)

    def test_default_depth_allows_keyword_only_results(self):
        a = [f"a{i}" for i in range(100)]
        b = [f"b{i}" for i in range(100)]
        result = search.merge(a, b, 100)
        self.assertEqual(result[:44], a[:43] + ["b0"])
        self.assertEqual(len(set(result)), 100)

    def test_hybrid_uses_both_full_rankings_before_truncation(self):
        paths = list("abcdef")
        bm = np.array([[6, 5, 4, 3, 2, 1], [1, 2, 3, 4, 5, 6]])
        dense = np.array([[5, 1, 2, 3, 4, 6], [1, 2, 3, 4, 6, 5]])
        self.assertEqual(search.hybrid_lists(paths, bm, dense, 1), [["a"], ["e"]])

    def test_end_to_end_without_gpu_or_notes(self):
        plan = {"overview": "agent", "keywords": ["policy", "value"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "pipeline_artifacts/specter3-large"
            folder.mkdir(parents=True)
            rows = [dict(title=t, filepath=p, tags=[t], category=t)
                    for t, p in [("agent", "A"), ("other", "A"), ("policy", "B")]]
            (root / "paper_index.json").write_text(json.dumps({"papers": rows}))
            (folder / "progress.json").write_text('{"verified":true}')
            mapping = {"A": dict(paper=0, tags=1, category=0), "B": dict(paper=1, tags=0, category=0)}
            (folder / "paths.json").write_text(json.dumps(mapping))
            np.save(folder / "paper.npy", np.eye(2))
            np.save(folder / "tags.npy", np.eye(2)[::-1])
            np.save(folder / "category.npy", np.eye(2)[:1])
            np.testing.assert_allclose(search.cosine_scores(folder, list(mapping.values()), np.eye(2)),
                                       [[1, .1], [0, .9]])
            with patch.object(search, "encode", return_value=np.eye(2)) as encoder:
                result = search.retrieve(root, plan, 1, 2)
                encoder.assert_called_once_with(folder / "model", ("agent", "policy, value"))
            self.assertEqual((result["overview"], result["keywords"]), (["A"], ["B"]))
            self.assertEqual(result["finalists"], [rows[0], rows[2]])
            self.assertEqual(result["conflicting_titles"], ["A"])
            (folder / "progress.json").write_text('{"verified":false}')
            with self.assertRaisesRegex(ValueError, "Unverified"):
                search.retrieve(root, plan)


if __name__ == "__main__":
    unittest.main()
