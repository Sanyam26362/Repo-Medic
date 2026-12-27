"""Offline unit tests for Phase 8.1 benchmark dataset contracts and curated suite."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from repomedic.modules.agent.patching import RunWorkspaceState, apply_unified_diff
from repomedic.modules.evals import (
    CURATED_BUG_SPECS,
    BenchmarkCase,
    BenchmarkDataset,
    DatasetValidationError,
    filter_benchmark_cases,
    load_benchmark_dataset,
    materialize_curated_case_repo,
    materialize_curated_suite,
    save_benchmark_dataset,
)
from repomedic.modules.indexing.ast_parser import parse_python_source
from repomedic.modules.indexing.models import SymbolEntryKind
from repomedic.modules.sandbox.verifier import validate_workspace_for_verification

REPO_ROOT = Path(__file__).resolve().parents[3]
CURATED_MANIFEST = REPO_ROOT / "evals" / "datasets" / "curated_python_36.json"
SWEBENCH_MANIFEST = REPO_ROOT / "evals" / "datasets" / "swebench_lite_subset.json"


def _valid_case_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "case_id": "sample-case-1",
        "source": "curated",
        "repo_slug": "org/repo",
        "repo_url": None,
        "commit_sha": "a" * 40,
        "issue_number": 1,
        "issue_title": "Fix off-by-one boundary",
        "issue_body": "Range stops one element early.",
        "category": "off_by_one",
        "ground_truth_files": ["src/pkg/mod.py"],
        "ground_truth_symbols": ["compute"],
        "fail_to_pass_tests": ["tests/test_mod.py::test_boundary"],
        "pass_to_pass_tests": ["tests/test_mod.py::test_basic"],
    }
    payload.update(overrides)
    return payload


def test_checked_in_manifests_load_and_validate() -> None:
    curated = load_benchmark_dataset(CURATED_MANIFEST)
    assert curated.schema_version == 1
    assert curated.dataset_name == "repomedic-curated-python-36"
    assert len(curated.cases) == 36
    assert len({c.case_id for c in curated.cases}) == 36
    assert all(c.source == "curated" for c in curated.cases)
    assert len({c.repo_slug for c in curated.cases}) == 6

    swebench = load_benchmark_dataset(SWEBENCH_MANIFEST)
    assert swebench.schema_version == 1
    assert swebench.dataset_name == "swebench-lite-subset-10"
    assert len(swebench.cases) == 10
    assert len({c.case_id for c in swebench.cases}) == 10
    for case in swebench.cases:
        assert case.source == "swebench_lite"
        assert len(case.commit_sha) == 40
        assert case.commit_sha == case.commit_sha.lower()
        assert case.metadata.get("hf_dataset") == "princeton-nlp/SWE-bench_Lite"
        assert case.metadata.get("requires_remote_fetch") is True
        assert isinstance(case.metadata.get("swebench_instance_id"), str)

    # Filter helper checks.
    ledger_cases = filter_benchmark_cases(
        curated,
        source="curated",
        case_ids=["ledgerflow-tax-exempt-items", "ledgerflow-discount-divisor"],
    )
    assert len(ledger_cases) == 2
    assert len(filter_benchmark_cases(curated, category="boundary", limit=2)) == 2
    assert filter_benchmark_cases(curated, source="swebench_lite") == []


def test_materialized_curated_suite_determinism_ast_and_patches(tmp_path: Path) -> None:
    curated = load_benchmark_dataset(CURATED_MANIFEST)
    assert len(CURATED_BUG_SPECS) == 36

    first_root = tmp_path / "run1"
    materialized = materialize_curated_suite(first_root)
    assert len(materialized) == 36

    for case in curated.cases:
        repo_dir, actual_sha = materialized[case.case_id]
        assert actual_sha == case.commit_sha

        py_files = sorted(repo_dir.rglob("*.py"))
        assert len(py_files) >= 12, f"{case.case_id} has fewer than 12 .py files"

        total_chunks = 0
        for py_file in py_files:
            rel = py_file.relative_to(repo_dir).as_posix()
            parsed = parse_python_source(rel, py_file.read_bytes())
            total_chunks += len(parsed.chunks)
        assert total_chunks >= 25, f"{case.case_id} yielded only {total_chunks} AST chunks"

        def_symbols: set[str] = set()
        for gt_file in case.ground_truth_files:
            target = repo_dir / gt_file
            assert target.is_file(), f"Missing ground_truth_file {gt_file} in {case.case_id}"
            parsed = parse_python_source(gt_file, target.read_bytes())
            for sym in parsed.symbols:
                if sym.entry_kind == SymbolEntryKind.DEFINITION:
                    def_symbols.add(sym.symbol_name)
                    if sym.qualified_name:
                        def_symbols.add(sym.qualified_name)
        for symbol in case.ground_truth_symbols:
            assert symbol in def_symbols, f"Symbol {symbol!r} not found in {case.case_id}"

        assert case.repro_test_patch is not None
        assert case.gold_patch is not None
        ws = RunWorkspaceState()
        repro_file = case.fail_to_pass_tests[0].partition("::")[0]
        repro_outcome = apply_unified_diff(
            snapshot_root=repo_dir,
            workspace_state=ws,
            unified_diff=case.repro_test_patch,
            target_files=[repro_file],
        )
        assert repro_outcome.applied is True, repro_outcome.validation_errors

        gold_outcome = apply_unified_diff(
            snapshot_root=repo_dir,
            workspace_state=ws,
            unified_diff=case.gold_patch,
            target_files=case.ground_truth_files,
        )
        assert gold_outcome.applied is True, gold_outcome.validation_errors

        report = validate_workspace_for_verification(
            snapshot_root=repo_dir,
            workspace_state=ws,
        )
        assert report.valid is True, report.errors

    # Repeatability check on a second destination directory.
    sample_id = curated.cases[0].case_id
    _, repeat_sha = materialize_curated_case_repo(sample_id, tmp_path / "run2")
    assert repeat_sha == curated.cases[0].commit_sha


def test_save_and_reload_dataset_roundtrip_lf(tmp_path: Path) -> None:
    ds = BenchmarkDataset(
        dataset_name="roundtrip-test",
        description="Roundtrip dataset",
        cases=[BenchmarkCase.model_validate(_valid_case_payload(commit_sha="A" * 40))],
    )
    assert ds.cases[0].commit_sha == "a" * 40

    out = tmp_path / "manifest.json"
    save_benchmark_dataset(ds, out)
    raw = out.read_bytes()
    assert b"\r" not in raw
    assert raw.endswith(b"\n")
    reloaded = load_benchmark_dataset(out)
    assert reloaded == ds


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("commit_sha", "abc123"),
        ("commit_sha", "z" * 40),
        ("ground_truth_files", []),
        ("ground_truth_symbols", []),
        ("fail_to_pass_tests", []),
        ("ground_truth_files", ["../secret.py"]),
        ("ground_truth_files", ["/etc/passwd"]),
        ("ground_truth_files", ["src\\mod.py"]),
        ("fail_to_pass_tests", ["../tests/test_escape.py"]),
        ("fail_to_pass_tests", ["/abs/test_bad.py"]),
        ("fail_to_pass_tests", ["-o"]),
        ("case_id", "Invalid Case ID"),
    ],
)
def test_benchmark_case_rejects_invalid_fields(field: str, bad_value: object) -> None:
    payload = _valid_case_payload(**{field: bad_value})
    with pytest.raises(ValidationError):
        BenchmarkCase.model_validate(payload)


def test_dataset_rejects_duplicates_extra_fields_and_malformed_json(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        BenchmarkCase.model_validate(_valid_case_payload(unexpected_field=True))

    with pytest.raises(ValidationError):
        BenchmarkDataset(
            dataset_name="dup-test",
            description="Duplicate case IDs",
            cases=[
                BenchmarkCase.model_validate(_valid_case_payload(case_id="dup-1")),
                BenchmarkCase.model_validate(_valid_case_payload(case_id="dup-1")),
            ],
        )

    malformed = tmp_path / "bad.json"
    malformed.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(DatasetValidationError, match="Malformed JSON"):
        load_benchmark_dataset(malformed)

    not_obj = tmp_path / "list.json"
    not_obj.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    with pytest.raises(DatasetValidationError, match="must be a JSON object"):
        load_benchmark_dataset(not_obj)


def test_materialize_curated_case_repo_rejects_unknown_id(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unknown curated case_id"):
        materialize_curated_case_repo("does-not-exist", tmp_path)
