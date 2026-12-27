# RepoMedic — 3-Way Retrieval Ablation Report

> **Dataset:** `repomedic-curated-python-36`  
> **Embedding Model Provenance:** `hash-embedding-v1`  
> **Config:** `top_k=5`, `rrf_k=60`  
> **Run Window (UTC):** `2026-12-27T06:46:22.063137+00:00` → `2026-12-27T06:46:52.809612+00:00`

> **Provenance Note:** Generated with deterministic offline `hash-embedding-v1` (no live LLM/embedding API key). Re-run with `GEMINI_API_KEY` and `--provider gemini` to measure dense semantic `gemini-embedding-001` performance.

## 3-Way Comparison Summary

| Mode | Cases | Recall@1 | Recall@5 (File) | Recall@5 (Symbol) | MRR@5 | Degraded | Median (ms) | p95 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `vector` | 36 | 58.3% | 100.0% (36/36) | 97.2% (35/36) | 0.759 | 0 | 5.3 | 6.8 |
| `lexical` | 36 | 94.4% | 100.0% (36/36) | 100.0% (36/36) | 0.968 | 0 | 4.9 | 6.8 |
| `hybrid` | 36 | 86.1% | 100.0% (36/36) | 100.0% (36/36) | 0.921 | 0 | 6.7 | 7.9 |

## Per-Package Recall@5 Breakdown

| Package | `vector` File / Symbol | `lexical` File / Symbol | `hybrid` File / Symbol |
| :--- | :---: | :---: | :---: |
| `cartengine` | 100.0% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| `cronpulse` | 100.0% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| `ledgerflow` | 100.0% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| `pathguard` | 100.0% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| `statdesk` | 100.0% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| `textkit` | 100.0% / 83.3% | 100.0% / 100.0% | 100.0% / 100.0% |

## Reproducible Command

```powershell
Set-Location apps/api
.\.venv\Scripts\python.exe ..\..\evals\run_ablation.py --top-k 5 --rrf-k 60
```
