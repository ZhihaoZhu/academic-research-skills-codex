import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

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
    def test_backend_auto_and_explicit_selection(self):
        with patch.object(search.sys, "platform", "linux"), patch.object(search.platform, "machine", return_value="x86_64"):
            self.assertEqual(search.select_backend("auto", "auto"), "torch")
        with patch.object(search.sys, "platform", "darwin"), patch.object(search.platform, "machine", return_value="arm64"):
            self.assertEqual(search.select_backend("auto", "auto"), "mlx")
            self.assertEqual(search.select_backend("auto", "cpu"), "torch")
            self.assertEqual(search.select_backend("torch", "auto"), "torch")
        with self.assertRaisesRegex(ValueError, "requires PyTorch"):
            search.select_backend("mlx", "cuda")

    def test_cuda_and_cpu_precision_policy(self):
        torch = Mock()
        torch.cuda.is_available.return_value = True
        torch.cuda.is_bf16_supported.return_value = True
        self.assertEqual(search.torch_device(torch, "auto"), ("cuda", torch.bfloat16))
        torch.cuda.is_bf16_supported.return_value = False
        self.assertEqual(search.torch_device(torch, "cuda"), ("cuda", torch.float16))
        self.assertEqual(search.torch_device(torch, "cpu"), ("cpu", torch.float32))
        torch.cuda.is_available.return_value = False
        self.assertEqual(search.torch_device(torch, "auto"), ("cpu", torch.float32))
        with self.assertRaisesRegex(RuntimeError, "CUDA unavailable"):
            search.torch_device(torch, "cuda")

    def test_offline_torch_encoding_with_tiny_qwen(self):
        # Optional integration test, no downloads or large assets.
        try:
            import torch
            from tokenizers import Tokenizer, models, pre_tokenizers
            from transformers import Qwen3Config, Qwen3Model
        except ImportError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            root = Path(tmp)
            tok = Tokenizer(models.WordLevel({"[UNK]": 0, "Query": 1, "agent": 2, "value": 3}, unk_token="[UNK]"))
            tok.pre_tokenizer = pre_tokenizers.Whitespace()
            tok.enable_padding(length=64, pad_id=0, pad_token="[UNK]")
            tok.enable_truncation(max_length=4)
            tok.save(str(root / "tokenizer.json"))
            config = Qwen3Config(vocab_size=4, hidden_size=16, intermediate_size=32, num_hidden_layers=1,
                                 num_attention_heads=2, num_key_value_heads=1, head_dim=8,
                                 max_position_embeddings=128)
            model = Qwen3Model(config).eval()
            model.save_pretrained(root)
            queries = ["agent", "agent value"]
            tok.no_padding()
            tok.no_truncation()
            expected = []
            with torch.inference_mode():
                for q in queries:
                    ids = torch.tensor([tok.encode(search.PREFIX + q).ids])
                    h = model(input_ids=ids, use_cache=False).last_hidden_state[0, -1].float()
                    expected.append(torch.nn.functional.normalize(h, dim=0).numpy())
            result = search.encode(root, queries, backend="torch", device="cpu")
            self.assertEqual(result.shape, (2, 16))
            self.assertEqual(result.dtype, np.float32)
            np.testing.assert_allclose(result, expected, atol=1e-6)
            np.testing.assert_allclose(np.linalg.norm(result, axis=1), 1, atol=1e-6)
            if torch.cuda.is_available():
                gpu = search.encode(root, queries, backend="torch", device="cuda")
                self.assertTrue((np.sum(gpu * result, axis=1) > 0.99).all())
            with self.assertRaisesRegex(ValueError, "context"):
                search.encode(root, ["agent " * 130], backend="torch", device="cpu")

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

    def test_missing_either_array_ignores_both_optional_fields(self):
        for remaining in (None, "tags", "category"):
            with self.subTest(remaining=remaining), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                np.save(folder / "paper.npy", [[3, 4], [-1, 0]])
                if remaining:
                    # The unused sibling should never be opened.
                    (folder / (remaining + ".npy")).write_bytes(b"unused")
                rows = [dict(paper=1, tags=0, category=0), dict(paper=0)]
                np.testing.assert_allclose(search.cosine_scores(folder, rows, np.eye(2)),
                                           [[-1, .6], [0, .8]])

    def test_mixed_mapping_uses_full_cosine_for_incomplete_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            np.save(folder / "paper.npy", np.eye(2))
            np.save(folder / "tags.npy", [[0, 1]])
            np.save(folder / "category.npy", [[-1, 0]])
            rows = [dict(paper=0, tags=0, category=0), dict(paper=0, tags=0),
                    dict(paper=1, category=0), dict(paper=0, tags=None, category=0),
                    dict(paper=1, tags=0, category=None), dict(paper=0)]
            np.testing.assert_allclose(search.cosine_scores(folder, rows, np.eye(2)),
                                       [[.6, 1, 0, 1, 0, 1], [.2, 0, 1, 0, 1, 0]])

    def test_required_paper_array_and_mapping_are_still_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with self.assertRaisesRegex(ValueError, "paper.npy"):
                search.cosine_scores(folder, [{"paper": 0}], np.eye(2))
            np.save(folder / "paper.npy", np.eye(2))
            for row in ({}, {"paper": None}, {"paper": -1}, {"paper": 2}, {"paper": True}):
                with self.subTest(row=row), self.assertRaisesRegex(ValueError, "Invalid paper"):
                    search.cosine_scores(folder, [row], np.eye(2))

    def test_paper_only_retrieval_preserves_bm25_and_query_fusion(self):
        plan = {"overview": "agent", "keywords": ["policy", "value"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "pipeline_artifacts/specter3-large"
            folder.mkdir(parents=True)
            rows = [dict(title="one", filepath="A", tags=["policy"]),
                    dict(title="two", filepath="B", category="agent")]
            (root / "paper_index.json").write_text(json.dumps({"papers": rows}))
            (folder / "progress.json").write_text('{"verified":true}')
            (folder / "paths.json").write_text('{"A":{"paper":1},"B":{"paper":0}}')
            np.save(folder / "paper.npy", np.eye(2))
            lexical = search.bm25(rows, search.queries_from(plan))
            self.assertGreater(lexical[0, 1], 0)
            self.assertGreater(lexical[1, 0], 0)
            with patch.object(search, "encode", return_value=np.eye(2)) as encoder:
                result = search.retrieve(root, plan, 2, 2)
                encoder.assert_called_once()
            self.assertEqual(result["overview"], ["B", "A"])
            self.assertEqual(result["keywords"], ["A", "B"])
            self.assertEqual(result["finalists"], rows[::-1])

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
                encoder.assert_called_once_with(folder / "model", ("agent", "policy, value"),
                                                backend="auto", device="auto")
            self.assertEqual((result["overview"], result["keywords"]), (["A"], ["B"]))
            self.assertEqual(result["finalists"], [rows[0], rows[2]])
            self.assertEqual(result["conflicting_titles"], ["A"])
            (folder / "progress.json").write_text('{"verified":false}')
            with self.assertRaisesRegex(ValueError, "Unverified"):
                search.retrieve(root, plan)


if __name__ == "__main__":
    unittest.main()
