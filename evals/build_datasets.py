"""CLI to verify, regenerate, or materialize Phase 8 benchmark dataset manifests."""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from repomedic.modules.agent.patching import RunWorkspaceState, apply_unified_diff
from repomedic.modules.evals import (
    build_curated_dataset,
    load_benchmark_dataset,
    materialize_curated_suite,
    save_benchmark_dataset,
)
from repomedic.modules.indexing.ast_parser import parse_python_source
from repomedic.modules.indexing.models import SymbolEntryKind
from repomedic.modules.sandbox.verifier import validate_workspace_for_verification

EVALS_DIR = Path(__file__).resolve().parent
DATASETS_DIR = EVALS_DIR / "datasets"
CURATED_PATH = DATASETS_DIR / "curated_python_36.json"
SWEBENCH_PATH = DATASETS_DIR / "swebench_lite_subset.json"


def _verify_all() -> int:
    errors: list[str] = []

    curated = load_benchmark_dataset(CURATED_PATH)
    swebench = load_benchmark_dataset(SWEBENCH_PATH)
    print(f"Loaded {curated.dataset_name}: {len(curated.cases)} cases")
    print(f"Loaded {swebench.dataset_name}: {len(swebench.cases)} cases")

    if len(curated.cases) != 36:
        errors.append(f"Expected 36 curated cases, found {len(curated.cases)}")
    if len(swebench.cases) != 10:
        errors.append(f"Expected 10 swebench_lite cases, found {len(swebench.cases)}")
    if any(case.source != "swebench_lite" for case in swebench.cases):
        errors.append("Non-swebench_lite source found in swebench_lite_subset.json")

    with tempfile.TemporaryDirectory(prefix="repomedic-eval-verify-") as tmp_dir:
        work_root = Path(tmp_dir)
        materialized = materialize_curated_suite(work_root)

        for case in curated.cases:
            if case.case_id not in materialized:
                errors.append(f"{case.case_id}: missing from curated generator")
                continue
            repo_dir, actual_sha = materialized[case.case_id]
            if actual_sha != case.commit_sha:
                errors.append(
                    f"{case.case_id}: SHA mismatch manifest={case.commit_sha} actual={actual_sha}"
                )

            py_files = sorted(repo_dir.rglob("*.py"))
            if len(py_files) < 12:
                errors.append(f"{case.case_id}: only {len(py_files)} .py files (< 12)")

            total_chunks = 0
            for py_file in py_files:
                rel = py_file.relative_to(repo_dir).as_posix()
                parsed = parse_python_source(rel, py_file.read_bytes())
                total_chunks += len(parsed.chunks)
            if total_chunks < 25:
                errors.append(f"{case.case_id}: only {total_chunks} AST chunks (< 25)")

            def_symbols: set[str] = set()
            for gt_file in case.ground_truth_files:
                full = repo_dir / gt_file
                if not full.is_file():
                    errors.append(f"{case.case_id}: ground_truth_file missing: {gt_file}")
                    continue
                parsed = parse_python_source(gt_file, full.read_bytes())
                for sym in parsed.symbols:
                    if sym.entry_kind == SymbolEntryKind.DEFINITION:
                        def_symbols.add(sym.symbol_name)
                        if sym.qualified_name:
                            def_symbols.add(sym.qualified_name)

            for symbol in case.ground_truth_symbols:
                if symbol not in def_symbols:
                    errors.append(
                        f"{case.case_id}: symbol {symbol!r} not found as DEFINITION in AST"
                    )

            if not case.gold_patch or not case.repro_test_patch:
                errors.append(f"{case.case_id}: missing gold_patch or repro_test_patch")
                continue

            ws = RunWorkspaceState()
            repro_target = case.fail_to_pass_tests[0].partition("::")[0]
            repro_outcome = apply_unified_diff(
                snapshot_root=repo_dir,
                workspace_state=ws,
                unified_diff=case.repro_test_patch,
                target_files=[repro_target],
            )
            if not repro_outcome.applied:
                errors.append(
                    f"{case.case_id}: repro_test_patch failed: {repro_outcome.validation_errors}"
                )
                continue

            gold_outcome = apply_unified_diff(
                snapshot_root=repo_dir,
                workspace_state=ws,
                unified_diff=case.gold_patch,
                target_files=case.ground_truth_files,
            )
            if not gold_outcome.applied:
                errors.append(
                    f"{case.case_id}: gold_patch failed: {gold_outcome.validation_errors}"
                )
                continue

            report = validate_workspace_for_verification(
                snapshot_root=repo_dir,
                workspace_state=ws,
            )
            if not report.valid:
                errors.append(
                    f"{case.case_id}: static verification failed: {report.errors}"
                )

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print("VERIFIED: curated_python_36.json and swebench_lite_subset.json passed all checks.")
    return 0


def _regenerate() -> int:
    with tempfile.TemporaryDirectory(prefix="repomedic-eval-regen-") as tmp_dir:
        dataset = build_curated_dataset(Path(tmp_dir))
    save_benchmark_dataset(dataset, CURATED_PATH)
    print(f"Regenerated {CURATED_PATH} with {len(dataset.cases)} cases.")
    return 0


def _materialize(dest_dir: Path) -> int:
    materialized = materialize_curated_suite(dest_dir)
    print(f"Materialized {len(materialized)} curated repositories into {dest_dir}.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RepoMedic Phase 8 dataset builder & verifier")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--verify",
        action="store_true",
        help="Validate both checked-in manifests, curated SHAs, AST symbols, and gold patches.",
    )
    group.add_argument(
        "--regenerate",
        action="store_true",
        help="Regenerate evals/datasets/curated_python_36.json deterministically.",
    )
    group.add_argument(
        "--materialize-dir",
        type=Path,
        default=None,
        help="Materialize all 36 curated git repositories into the target directory.",
    )
    args = parser.parse_args(argv)

    if args.verify:
        return _verify_all()
    if args.regenerate:
        return _regenerate()
    if args.materialize_dir is not None:
        return _materialize(args.materialize_dir)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
