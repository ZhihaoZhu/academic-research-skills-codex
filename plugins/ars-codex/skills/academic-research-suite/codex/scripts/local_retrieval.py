"""Offline candidate retrieval for two ARS queries. Never opens summary notes."""
import argparse
from collections import Counter
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re

import numpy as np


FIELDS = {"paper": 0.70, "tags": 0.20, "category": 0.10}
STOP = set("a from to into of the in for their at is its by more while with an on without how".split())
PREFIX = "Instruct: Given a query, find relevant scientific papers using their title and abstract.\nQuery: "


def queries_from(plan):
    overview, keywords = plan["overview"], plan["keywords"]
    if not isinstance(overview, str) or not overview.strip():
        raise ValueError("Expected a nonempty overview")
    if (not isinstance(keywords, list) or not 2 <= len(keywords) <= 4
            or not all(isinstance(k, str) and k.strip() for k in keywords)
            or len({k.strip().casefold() for k in keywords}) != len(keywords)):
        raise ValueError("Expected 2–4 distinct keywords or phrases")
    return overview.strip(), ", ".join(k.strip() for k in keywords)


def encode(folder, queries):
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    import mlx.core as mx
    from mlx_lm.models.qwen3 import ModelArgs, Qwen3Model
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(str(folder / "tokenizer.json"))
    tok.no_padding()
    tok.no_truncation()
    config = json.loads((folder / "config.json").read_bytes())
    model = Qwen3Model(ModelArgs.from_dict(config))
    model.load_weights(list(mx.load(str(folder / "model.safetensors")).items()), strict=True)
    model.eval()
    result = []
    for query in queries:
        ids = tok.encode(PREFIX + query).ids
        if len(ids) > config["max_position_embeddings"]:
            raise ValueError("Query exceeds the local encoder context")
        h = model(mx.array([ids]))[0, -1].astype(mx.float32)
        result.append(np.array(h / mx.linalg.norm(h)))
    return np.stack(result)


def tokens(text):
    return re.findall("[a-z0-9]+", text.lower())


def field_text(row, key):
    if key == "paper":
        return row["title"] + " " + (row.get("abstract") or "")
    if key == "tags":
        return " ".join(row.get("tags") or [])
    return row.get("category") or ""


def bm25(rows, queries):
    terms = [set(tokens(q)) - STOP for q in queries]
    scores = np.zeros((len(queries), len(rows)))
    for key, weight in FIELDS.items():
        # Count only query terms, but measure lengths across each whole field.
        counts = {w: np.zeros(len(rows), dtype=np.int32) for w in sorted(set.union(*terms))}
        lengths = np.zeros(len(rows))
        for i, row in enumerate(rows):
            words = tokens(field_text(row, key))
            lengths[i] = len(words)
            for w, freq in Counter(words).items():
                if w in counts:
                    counts[w][i] = freq
        if not lengths.any():
            continue
        norm = 1.2 * (0.25 + 0.75 * lengths / lengths.mean())
        for word, tf in counts.items():
            idf = np.log((len(rows) + 1) / (np.count_nonzero(tf) + 0.5))
            contribution = weight * idf * 2.2 * tf / (tf + norm)
            for i, query in enumerate(terms):
                if word in query:
                    scores[i] += contribution
    return scores


def field_cosines(folder, key, mapping, vectors):
    path = folder / (key + ".npy")
    if not path.is_file():
        raise ValueError(f"Missing required embedding array: {path.name}")
    matrix = np.load(path, mmap_mode="r", allow_pickle=False)
    ids = [record.get(key) for record in mapping]
    if any(type(i) is not int or not 0 <= i < len(matrix) for i in ids):
        raise ValueError(f"Invalid {key} vector mapping")
    sims = np.empty((len(matrix), len(vectors)))
    for start in range(0, len(matrix), 4096):
        block = matrix[start:start + 4096].astype(np.float32)
        block /= np.linalg.norm(block, axis=1, keepdims=True)
        sims[start:start + len(block)] = block @ vectors.T
    if not np.isfinite(sims).all():
        raise ValueError(f"Invalid {key} similarity")
    return sims[ids].T


def cosine_scores(folder, mapping, vectors):
    """Use the full title/abstract cosine unless both optional fields are available."""
    scores = field_cosines(folder, "paper", mapping, vectors)
    optional = ("tags", "category")
    if not all((folder / (key + ".npy")).is_file() for key in optional):
        return scores

    complete = [i for i, row in enumerate(mapping) if all(row.get(k) is not None for k in optional)]
    if complete:
        rows = [mapping[i] for i in complete]
        scores[:, complete] *= FIELDS["paper"]
        for key in optional:
            scores[:, complete] += FIELDS[key] * field_cosines(folder, key, rows, vectors)
    return scores


def ranks(scores):
    # Stable ordering preserves the first index occurrence on a tie.
    return (-scores).argsort(axis=1, kind="stable").argsort(axis=1) + 1


def hybrid_lists(paths, lexical, semantic, depth):
    scores = 0.20 / (60 + ranks(lexical)) + 0.80 / (60 + ranks(semantic))
    return [[paths[i] for i in order[:depth]] for order in (-scores).argsort(axis=1, kind="stable")]


def merge(overview, keywords, keep):
    a, b = ({p: i for i, p in enumerate(dict.fromkeys(seq), 1)} for seq in (overview, keywords))
    pool = a.keys() | b.keys()

    def sort_key(path):
        # Preserve exact ties between the two weighted rank contributions.
        score = Fraction(3, 4 * (20 + a[path])) if path in a else 0
        score += Fraction(1, 4 * (20 + b[path])) if path in b else 0
        return -score, a.get(path, len(a) + 1), b.get(path, len(b) + 1), path

    return sorted(pool, key=sort_key)[:keep]


def retrieve(root, plan, depth=100, keep=100):
    if min(depth, keep) < 1:
        raise ValueError("Both retrieval limits must be positive")
    queries = queries_from(plan)
    folder = root / "pipeline_artifacts" / "specter3-large"
    status = json.loads((folder / "progress.json").read_bytes())
    if status.get("verified") is not True:
        raise ValueError("Unverified SPECTER3 cache")
    raw = (root / "paper_index.json").read_bytes()
    if "signature" in status and status["signature"].split("/")[0] != hashlib.sha256(raw).hexdigest():
        raise ValueError("Paper index differs from the verified snapshot")
    papers = {}
    conflicts = set()
    for row in json.loads(raw)["papers"]:
        path = row["filepath"]
        if papers.setdefault(path, row)["title"] != row["title"]:
            conflicts.add(path)
    del raw
    mapping = json.loads((folder / "paths.json").read_bytes())
    if not papers or papers.keys() != mapping.keys():
        raise ValueError("Incomplete or inconsistent SPECTER3 path coverage")
    vectors = encode(folder / "model", queries)
    semantic = cosine_scores(folder, [mapping[p] for p in papers], vectors)
    lexical = bm25(list(papers.values()), queries)
    a, b = hybrid_lists(list(papers), lexical, semantic, depth)
    finalists = merge(a, b, keep)
    return dict(queries=queries, indexed=len(papers), overview=a, keywords=b,
                overlap=len(set(a) & set(b)), unique=len(set(a) | set(b)),
                conflicting_titles=[p for p in finalists if p in conflicts],
                finalists=[papers[p] for p in finalists])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path, help="JSON file with overview and keywords")
    parser.add_argument("--root", type=Path, default=os.getenv("ARS_LOCAL_LIBRARY_ROOT")
                        or Path.home() / "Documents" / "Obsidian Vault Local")
    parser.add_argument("--per-query", type=int, default=100)
    parser.add_argument("--keep", type=int, default=100)
    args = parser.parse_args()
    result = retrieve(args.root.expanduser(), json.loads(args.plan.read_bytes()), args.per_query, args.keep)
    print(json.dumps(result, ensure_ascii=False))
