# Finding related papers in the local index

`paper_index.json` is the sole source of truth for paper metadata. Use the original query for both searches. Retrieve candidates from indexed abstracts, titles, tags, and categories. Only after retrieval, read the detailed Markdown summaries in `Paper_summary/` for reranking by a large language model (LLM). The collection has no local PDFs.

Use the vault specified in the request, then `ARS_LOCAL_LIBRARY_ROOT`, defaulting to `~/Documents/Obsidian Vault Local`. This protocol follows the vault’s `Local Paper Retrieval.md`. Treat the index, summaries and paper vectors as ready and read-only. Do not build indexes, refresh caches, modify records or manage background jobs. Apply uniqueness only to the in-memory ranked lists. If retrieval is unavailable, report the limitation and do not silently substitute a legacy search.

## Pipeline orchestration

```text
                Research topic / proposed idea
                             │
                             ▼
                     research query
                ┌────────────┴────────────┐
                ▼                         ▼
           BM25 (20%)           SPECTER3-large (80%)
          Title, abstract,       Title and abstract
          tags, category         encoded together
                └────────────┬────────────┘
                             ▼
               Weighted reciprocal rank fusion (RRF)
                             │
                             ▼
                  One score per filepath
                             │
                   Top 100–200 unique papers
                             │
                 Read summary at filepath
                             ▼
                   LLM summary reranking
              • Original query and research context
              • Title, abstract, tags, category
              • Detailed Markdown summary
                             │
                             ▼
                   Up to 30 unique papers (score ≥ 0.5/4)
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

Run one BM25 search and one embedding search over the same papers using the exact question supplied by the researcher. Combine the two rankings by `filepath` to produce a single candidate list.

### A. BM25 keyword search

BM25 ranks papers by how well their words match the query. It gives more weight to rare terms and accounts for document length. For each paper, concatenate the abstract, title, tags, and category once each. Split hyphenated tags into words. The local benchmark used lowercase alphanumeric tokens, a short list of ignored common words, and BM25 parameters `k1 = 1.2` and `b = 0.75`.

### B. Semantic search with SPECTER3-large

Use [allenai/specter3-large](https://huggingface.co/allenai/specter3-large) to encode each paper’s title and abstract together as one 2,560-dimensional vector. BM25 also searches tags and category. Reserve the detailed Markdown summary for reranking.

1. **Use the existing paper vectors.** Each `filepath` has one cached vector corresponding to the title, abstract, model and encoding procedure below. Encode only the query during retrieval.
2. **Encode the query** with the same model. The fixed instruction describes the retrieval task. Insert the researcher’s original question verbatim in the query slot.
3. **Rank the papers.** For both documents and queries, take the final non-padding token’s hidden state and normalize it to unit length. Sort papers by descending cosine similarity to the query vector.

**Document template**

```text
Title: {title}

Abstract: {abstract}
```

**Query template**

```text
Instruct: Given a query, find relevant scientific papers using their title and abstract.
Query: {original_query}
```

### C. Fuse the two rankings

Weighted reciprocal rank fusion (RRF) combines positions in the two lists. For paper $d$ identified by `filepath` and query $q$, $r_B$ is its BM25 rank and $r_E$ its embedding rank. Both start at 1. Use **20% BM25 and 80% SPECTER3-large** as the provisional default. The constant 60 moderates the advantage of the first few positions. A paper missing from a truncated list gets zero contribution from that list.

$$
S(d,q) = \frac{0.2}{60+r_B(d,q)} + \frac{0.8}{60+r_E(d,q)}
$$

For example, a paper ranked 10th by BM25 and 5th by SPECTER3-large receives `0.2/70 + 0.8/65 ≈ 0.01516`.

The 80% embedding weight is provisional and has not been benchmarked.

Sort unique `filepath` values by descending RRF score. Take the top 100 unique papers by default or 200 for broader exploration. Optimize recall here because the reranker cannot recover omitted papers.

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

Give the LLM the original query, any supplied research context, and each candidate’s `filepath`, title, abstract, tags, category, and summary body. Include the year only for time-sensitive queries. Hide retrieval scores and ignore venue information in paths when judging relevance. Process candidates in batches small enough to preserve complete summaries. Use the same rubric across batches.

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
