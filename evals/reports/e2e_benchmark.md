# RepoMedic — End-to-End Resolution Benchmark Report

> **Dataset:** `repomedic-curated-python-36`  
> **Execution Mode:** `deterministic_pipeline_baseline`  
> **LLM Provider / Model:** `deterministic` / `scripted-gold-baseline-v1`  
> **Embedding Model:** `hash-embedding-v1` (`hybrid`)  
> **Run Window (UTC):** `2026-12-27T07:02:18.675779+00:00` → `2026-12-27T07:06:51.015647+00:00`

> **Provenance Notice (`deterministic_pipeline_baseline`):** This run validates the full live PostgreSQL + Tree-sitter + hybrid RRF + Confidence Gate + `AgentOrchestrator` + hardened Docker sandbox two-stage verification pipeline using scripted gold patches (estimated cost computed from `gemini-2.5-flash` pricing). It is **NOT** a live autonomous LLM solve rate. Run `evals/run_benchmark.py --mode live` with `GEMINI_API_KEY` or `XAI_API_KEY` to measure live LLM `Pass@1`.

## Summary Metrics (`SPEC.md` §7)

| Metric | Value |
| :--- | :---: |
| Cases Evaluated | 36 |
| `Pass@1` | 100.0% (36/36) |
| Patch Success Rate | 100.0% (36/36) |
| Regression Rate (of patched) | 0.0% (0/36) |
| Median / p95 Resolution Time | 7.17s / 9.60s |
| Avg Tokens / Issue | 3310.0 (total: 119160) |
| Avg Cost / Issue (USD) | `$0.0020` (total: `$0.0720`) |

## Average Usage by Stage

| Stage | Avg Tokens | Avg Cost (USD) |
| :--- | :---: | :---: |
| `diagnosing` | 1288.0 | `$0.0008` |
| `patching` | 2022.0 | `$0.0012` |
| `verifying` | 0.0 | `$0.0000` |

## Per-Package Breakdown

| Package | Cases | `Pass@1` | Patch Success | Regression Rate |
| :--- | :---: | :---: | :---: | :---: |
| `cartengine` | 6 | 100.0% | 100.0% | 0.0% |
| `cronpulse` | 6 | 100.0% | 100.0% | 0.0% |
| `ledgerflow` | 6 | 100.0% | 100.0% | 0.0% |
| `pathguard` | 6 | 100.0% | 100.0% | 0.0% |
| `statdesk` | 6 | 100.0% | 100.0% | 0.0% |
| `textkit` | 6 | 100.0% | 100.0% | 0.0% |

## Final State Counts

| State | Count |
| :--- | :---: |
| `VERIFYING` | 36 |

## Reproducible Command

```powershell
Set-Location apps/api
.\.venv\Scripts\python.exe ..\..\evals\run_benchmark.py --mode deterministic
```
