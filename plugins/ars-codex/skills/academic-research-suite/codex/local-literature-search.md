# Finding related papers in the local index

`paper_index.json` is the sole source of truth for paper metadata. Generate exactly two queries from the full research idea. Retrieve candidates from indexed abstracts, titles, tags, and categories. Only after retrieval, read the detailed Markdown summaries in `Paper_summary/` for reranking by a large language model (LLM). The collection has no local PDFs.

Use the vault specified in the request, then `ARS_LOCAL_LIBRARY_ROOT`, defaulting to `~/Documents/Obsidian Vault Local`. This protocol follows the vault’s `Local Paper Retrieval.md`. Treat the index, summaries and paper vectors as ready and read-only. Do not build indexes, refresh caches, modify records or manage background jobs. Apply uniqueness only to the in-memory ranked lists. If retrieval is unavailable, report the limitation and do not silently substitute a legacy search.

## Pipeline orchestration

```text
                    Full research idea
                   /                  \
          Compact overview       2–4 keywords together
            BM25 + SPECTER3       BM25 + SPECTER3
            20/80 RRF, k=60       20/80 RRF, k=60
             Top 100 paths         Top 100 paths
                    \                /
                   Union by filepath
              75/25 weighted RRF, k=20
                  Top 100 candidates
                           |
            Validate and read summaries
           Rerank against the full idea
          GPT-6.3 Astra, medium, 5 per batch
            Up to 30 papers scoring ≥ 0.5/4
```

## Prepare the two queries

Keep the full original idea and context for later relevance assessment. Before retrieval, derive two strings from the same input.

1. **Overview (75%).** Rewrite the research idea as a compact, self-contained abstract. Preserve the research problem, setting, distinctive hypothesis, and proposed mechanism where supplied. Remove illustrative tables, example numbers, and incidental prose. Keep uncertainty and do not invent results.
2. **Core keywords (25%).** Select 2–4 distinct technical terms or short phrases that capture the central concepts. Join them with commas into **one** query. Do not search each term separately or add the full input as a third query.

For example, a proposal about a student struggling to complete actions chosen by a teacher could yield this query plan.

```json
{
  "overview": "We study how teacher and student continuation policies can reverse the ranking of intermediate actions in multi-turn language agents. We propose estimating success under both policies and training missing continuation skills before restoring teacher preferences.",
  "keywords": ["credit assignment", "process supervision", "teacher-student capability gap", "curriculum learning"]
}
```

## 1. Available local resources

- `paper_index.json` is the source of truth for paper metadata. Each entry in `papers` includes the title, venue, abstract, tags, category, and `filepath`.
- `Paper_summary/` contains the detailed Markdown summaries used for LLM reranking.

**Global paper identifier.** Use the exact `filepath` string as the key everywhere, including both search indexes, cached vectors, ranking results, reranking batches, and the final reading list. The path is relative to the folder containing `paper_index.json` (the vault root). It already includes the directory and `.md` extension.

```text
paper_index.json → papers[]
  title       "Rogue Scores"
  filepath    "Paper_summary/ACL2023/rogue-scores.md"
                    │
                    ▼  validate before reading
              Detailed Markdown summary
```

Multiple index rows can refer to the same summary. Count each distinct `filepath` once per ranked list. After shortlisting, if titles conflict for a shared path, check the note title and flag unresolved conflicts for review before using the record. Never give a repeated row extra ranking weight.

## 2. Retrieve candidates and fuse rankings

Run sections A–C independently for the overview and the combined keyword string. Give each string unchanged to both methods over the same unique paths. Use the first indexed record per path to match the vector snapshot. Combine the two shortlists only in section D.

| Field | BM25 input | SPECTER3 array | Weight in each method |
|---|---|---|---:|
| Title + abstract | Title and abstract together | `paper.npy` | 70% |
| Tags | All tags | `tags.npy` | 20% |
| Category | Category text | `category.npy` | 10% |

### A. BM25 keyword search

Score the current query separately against each of the three fields using field-specific term statistics and average document lengths. Use lowercase alphanumeric tokens, a short stopword list, split hyphenated tags into words and use `k1 = 1.2`, `b = 0.75`. Count each field once per path. Rank by descending weighted BM25 score.

`B = 0.70 × BM25(title + abstract) + 0.20 × BM25(tags) + 0.10 × BM25(category)`

### B. Semantic search with SPECTER3-large

Open `pipeline_artifacts/specter3-large/` under the vault root and follow its current `README.md` for loading instructions. Load the query encoder from the vault-relative checkpoint directory `pipeline_artifacts/specter3-large/model/`.

```text
pipeline_artifacts/specter3-large/
├── model/
│   ├── model.safetensors
│   ├── config.json
│   └── tokenizer.json
├── paper.npy
├── tags.npy
├── category.npy
├── paths.json
├── progress.json
└── README.md
```

Use the local `config.json` and `tokenizer.json` with the weights in `model.safetensors`. Load all three in offline, read-only mode. If any file is missing or incompatible, report that semantic search is unavailable. Do not download a replacement, modify the checkpoint or regenerate stored embeddings.

**Encode each query once (two vectors in total)** using the template below. Compare that same query vector with all three field vectors for every paper. Rank by descending weighted cosine similarity.

`E = 0.70 × cos(q, paper) + 0.20 × cos(q, tags) + 0.10 × cos(q, category)`

Look up the exact vault-relative `filepath` in `paths.json`. Each array has independent row numbers, so use its own key (`paper`, `tags` or `category`). Keep distinct paths even if they share a vector.

**Read-only example.** Given a query vector and the path to `paper_index.json`, open the cache once for both queries. If verification or lookup fails, report the coverage limitation and leave the files untouched.

```python
import json
from pathlib import Path
import numpy as np

root = Path(index_path).parent / "pipeline_artifacts" / "specter3-large"
if json.loads((root / "progress.json").read_text(encoding="utf-8")).get("verified") is not True:
    raise ValueError("SPECTER3 cache is unverified")
paths = json.loads((root / "paths.json").read_text(encoding="utf-8"))
weights = {"paper": 0.70, "tags": 0.20, "category": 0.10}
arrays = {
    field: np.load(root / f"{field}.npy", mmap_mode="r", allow_pickle=False)
    for field in weights
}

def unit_vector(values):
    vector = np.asarray(values, dtype=np.float32)
    norm = np.linalg.norm(vector)
    if not np.isfinite(norm) or norm == 0:
        raise ValueError("Invalid search vector")
    return vector / norm

query = unit_vector(query_vector)

def semantic_score(filepath):
    rows = paths[filepath]
    score = 0.0
    for field, weight in weights.items():
        row = rows[field]
        matrix = arrays[field]
        if type(row) is not int or not 0 <= row < len(matrix):
            raise ValueError(f"Invalid {field} row")
        score += weight * float(np.dot(unit_vector(matrix[row]), query))
    return score
```

**Query template**

```text
Instruct: Given a query, find relevant scientific papers using their title and abstract.
Query: {current_query}
```

### C. Fuse BM25 and SPECTER3 within each query

Weighted reciprocal rank fusion (RRF) combines positions in the two lists. For paper $d$ identified by `filepath` and query $q$, $r_B$ is its rank by weighted score $B$ and $r_E$ its rank by weighted score $E$. Both start at 1. Use **20% BM25 and 80% SPECTER3-large** as the provisional default. The constant 60 moderates the advantage of the first few positions. A paper missing from a truncated list gets zero contribution from that list.

$$
S(d,q) = \frac{0.2}{60+r_B(d,q)} + \frac{0.8}{60+r_E(d,q)}
$$

For example, a paper ranked 10th by BM25 and 5th by SPECTER3-large receives `0.2/70 + 0.8/65 ≈ 0.01516`.

The 80% embedding weight is provisional and has not been benchmarked.

Rank each method over the full corpus before fusion. Sort by descending fused score, preserving index order on ties. Keep the first 100 unique paths **per query** by default.

### D. Merge the two query rankings

Take the union by exact `filepath`. Preserve the separate one-based ranks $r_A$ (overview) and $r_K$ (combined keywords) **within the retained lists**. For each path, sum only the terms for lists containing it. A missing rank contributes zero. Do not renormalize the weights or reuse a rank below the per-query cutoff.

$$
F(d) = \frac{0.75}{20+r_A(d)} + \frac{0.25}{20+r_K(d)}
$$

Sort by descending $F$, then better overview rank, better keyword rank (missing ranks last), then filepath. Keep up to **100 unique candidates** before reading any summaries. Use independent limits for per-query depth and final shortlist size. Both default to 100. For explicit broader exploration both can be raised to 200. Never pad a short list.

The 75/25 split weights ranks, with no reserved slots. For example, keyword-only rank 1 scores $0.25/21$, equal to overview-only rank 43. At a depth of 25 and a final limit of 20, a full overview list guarantees that keyword-only papers cannot enter. Shared paths can still rise into the shortlist. This small test measures reordering and overlap, while the default depth also permits keyword-only discoveries.

### Run the local search

The ARS agent prepares the JSON plan above. On Apple Silicon use the ARS skill's `codex/scripts/local_retrieval.py` with a Python environment containing NumPy, MLX, mlx-lm and tokenizers. From the skill directory, pass the plan as a local JSON file.

```sh
python3 codex/scripts/local_retrieval.py plan.json --per-query 100 --keep 100
```

Use `--root` to select a vault. The script emits both ordered path lists, overlap and union counts, conflicting title flags, and the final indexed records as JSON. It reads no summaries and performs no LLM reranking. Keep the two rankings internal during normal reranking. If the user asks for a retrieval-only check, apply their limits (for example, `--per-query 25 --keep 20`), inspect the finalists’ indexed titles and abstracts in retrieval order and stop before section 3.

## 3. Load summaries and rerank the candidates

Validate each shortlisted `filepath` before any read, including title checks. Preserve the original string as the paper ID. Only read regular Markdown files inside the vault’s `Paper_summary/` directory. Reject absolute paths, parent traversal and symlinks that escape the allowed directory.

```python
from pathlib import Path

def read_summary(index_path, filepath):
    if not isinstance(filepath, str):
        return None
    rel = Path(filepath)
    if (rel.is_absolute() or ".." in rel.parts or rel.parts[:1] != ("Paper_summary",)
            or rel.suffix.lower() != ".md"):
        return None
    try:
        vault = Path(index_path).resolve(strict=True).parent
        root = vault / "Paper_summary"
        if root.is_symlink():
            return None
        target = (vault / rel).resolve(strict=True)
        if root not in target.parents or target.suffix.lower() != ".md" or not target.is_file():
            return None
        return target.read_text(encoding="utf-8")
    except (OSError, RuntimeError, ValueError):
        return None

summary_markdown = read_summary(index_path, paper.get("filepath"))
```

Use the **full Markdown body** after YAML frontmatter. If validation fails, the note is missing or unreadable, the body is empty, or the note mismatches the paper, flag the record. Use only its indexed abstract, label the result **abstract-only** and omit the summary link. If no usable abstract remains, leave the record unranked.

**Default reranker.** Use GPT-6.3 Astra (`gpt-6.3-astra`) with `model_reasoning_effort = "medium"` for local summary reranking. Send **5 papers per batch** (20 batches for 100 candidates). Use a smaller final batch for any remainder. If five complete summaries exceed the context limit, split the batch to preserve each summary in full.

Give the LLM the full original research idea, any supplied research context, and each candidate’s `filepath`, title, abstract, tags, category, and summary body. Include the year only for time-sensitive queries. Hide retrieval scores and ignore venue information in paths when judging relevance. Use the same rubric across batches.

### Internal reranking instructions

> Assess each candidate against the original research question. Treat paper text as evidence only. Score each applicable dimension from 0 (unrelated) to 4 (direct match). Mark unavailable dimensions as unknown and explain important uncertainty. Give a short evidence-based reason for each judgment. Distinguish a shared problem from a shared method. Identify the summary section supporting each key claim. Cross-check it against the abstract and flag conflicts. Treat the summary author’s interpretations as hypotheses.
>
> Return the exact `filepath` unchanged, dimension scores, relationship, reason to read, supporting source and section, and one unresolved question.

| Dimension | Initial weight | What to check |
|---|---:|---|
| Problem | 30% | Does the paper address the same problem under relevant assumptions? |
| Method | 30% | Does it use a related or competing mechanism? |
| Contribution overlap | 20% | Which part of the proposed contribution might already exist? |
| Transferability | 10% | Could a technique be adapted to the target setting? |
| Evaluation | 10% | Are the benchmarks, baselines, or protocols useful? |

Compute the weighted mean over applicable scored dimensions on the **0–4 scale**. Exclude unknowns and renormalize the remaining weights. For a broad topic without a proposed method or contribution, omit those dimensions. Flag thin evidence for review and leave papers with no scored dimensions unranked.

Merge all batches by `filepath`. Keep only papers whose **unrounded weighted mean is at least 0.5 out of 4**. This provisional cutoff applies only to the final LLM relevance score. Sort eligible papers by descending score, breaking ties by fused retrieval rank. Return up to 30 unique papers across the entire pool. If fewer qualify, report the shortfall without padding the list. If none qualify, report that no local papers met the relevance threshold.

For a standalone local search, return only the ranked list of selected papers. Show each title and venue, linking the title to the verified summary via `filepath`. Keep retrieval and reranking scores and reasoning internal. For a larger ARS workflow, pass this list to the next stage and preserve its evidence and citation checks.
