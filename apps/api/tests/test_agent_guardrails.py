"""Offline unit tests for Phase 3.3 deterministic guardrails & Root-Cause Confidence Gate."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from repomedic.core.config import SandboxSettings
from repomedic.modules.agent import (
    BudgetExceededError,
    ConfidenceAssessmentParseError,
    ConfidenceGateConfig,
    DuplicateToolCallDetector,
    DuplicateToolCallLoopError,
    EvidenceRef,
    GuardrailConfig,
    GuardrailTracker,
    LLMUsage,
    RootCauseAssessment,
    RunTimedOutError,
    evaluate_confidence_gate,
    parse_root_cause_assessment,
    sanitize_schema_for_gemini,
)
from repomedic.modules.runs.models import RunState


def _collect_keys(node: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        for k, v in node.items():
            keys.add(str(k))
            keys.update(_collect_keys(v))
    elif isinstance(node, list):
        for item in node:
            keys.update(_collect_keys(item))
    return keys


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_valid_assessment(
    *,
    file_path: str = "src/billing.py",
    confidence_score: float = 0.85,
    affected_files: list[str] | None = None,
    evidence_refs: list[EvidenceRef] | None = None,
    reproduction_plan: str = "Run pytest tests/test_billing.py::test_negative_discount",
) -> RootCauseAssessment:
    refs = (
        evidence_refs
        if evidence_refs is not None
        else [
            EvidenceRef(
                file_path=file_path,
                start_line=10,
                end_line=18,
                symbol_name="calculate_discount",
                rationale="Subtracts discount twice when coupon is stacked",
            )
        ]
    )
    files = affected_files if affected_files is not None else [file_path]
    return RootCauseAssessment(
        root_cause="Double subtraction of percentage discount in calculate_discount.",
        evidence_refs=refs,
        affected_files=files,
        confidence_score=confidence_score,
        reproduction_plan=reproduction_plan,
    )


# ---------------------------------------------------------------------------
# GuardrailTracker & DuplicateToolCallDetector
# ---------------------------------------------------------------------------


def test_step_budget_allows_exact_max_and_blocks_next_step() -> None:
    default_cfg = GuardrailConfig()
    assert default_cfg.max_steps == 15

    tracker_default = GuardrailTracker(default_cfg, clock=_FakeClock())
    for expected_step in range(1, 16):
        assert tracker_default.consume_step() == expected_step
    with pytest.raises(BudgetExceededError) as exc_info:
        tracker_default.consume_step()
    assert exc_info.value.target_state == RunState.BUDGET_EXCEEDED
    assert exc_info.value.reason == "max_steps_exceeded"

    tracker_custom = GuardrailTracker(GuardrailConfig(max_steps=3), clock=_FakeClock())
    assert [tracker_custom.consume_step() for _ in range(3)] == [1, 2, 3]
    with pytest.raises(BudgetExceededError) as custom_exc:
        tracker_custom.consume_step()
    assert custom_exc.value.target_state == RunState.BUDGET_EXCEEDED
    assert custom_exc.value.reason == "max_steps_exceeded"


def test_token_budget_overrun_triggers_budget_exceeded() -> None:
    tracker = GuardrailTracker(
        GuardrailConfig(max_tokens=1_000, max_cost_usd=Decimal("10.0000")),
        clock=_FakeClock(),
    )
    # Exactly at limit passes.
    tracker.record_llm_usage(
        provider="gemini",
        model="gemini-2.5-flash",
        usage=LLMUsage(
            input_tokens=800,
            output_tokens=200,
            total_tokens=1_000,
            cost_usd=Decimal("0.0010"),
        ),
    )
    assert tracker.ledger.total_tokens == 1_000

    # +1 token over ceiling aborts immediately.
    with pytest.raises(BudgetExceededError) as exc_info:
        tracker.record_llm_usage(
            provider="gemini",
            model="gemini-2.5-flash",
            usage=LLMUsage(
                input_tokens=1,
                output_tokens=0,
                total_tokens=1,
                cost_usd=Decimal("0.0001"),
            ),
        )
    assert exc_info.value.target_state == RunState.BUDGET_EXCEEDED
    assert exc_info.value.reason == "max_tokens_exceeded"


def test_usd_cost_budget_exact_decimal_boundary() -> None:
    tracker = GuardrailTracker(
        GuardrailConfig(max_steps=1, max_tokens=100_000, max_cost_usd=Decimal("0.0500")),
        clock=_FakeClock(),
    )
    # Final allowed step should still accept usage at exact USD boundary.
    assert tracker.consume_step() == 1
    tracker.record_llm_usage(
        provider="gemini",
        model="gemini-2.5-flash",
        usage=LLMUsage(
            input_tokens=100,
            output_tokens=50,
            total_tokens=150,
            cost_usd=Decimal("0.0500"),
        ),
    )
    assert tracker.ledger.total_cost_usd == Decimal("0.0500")

    # +$0.0001 over limit raises BudgetExceededError with reason="max_cost_usd_exceeded".
    with pytest.raises(BudgetExceededError) as exc_info:
        tracker.record_llm_usage(
            provider="grok",
            model="grok-3-mini",
            usage=LLMUsage(
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                cost_usd=Decimal("0.0001"),
            ),
            fallback_used=True,
        )
    assert exc_info.value.target_state == RunState.BUDGET_EXCEEDED
    assert exc_info.value.reason == "max_cost_usd_exceeded"


def test_wall_clock_timeout_uses_fake_clock_and_clamps_remaining() -> None:
    clock = _FakeClock(start=50.0)
    tracker = GuardrailTracker(GuardrailConfig(timeout_seconds=120.0), clock=clock)
    assert tracker.remaining_timeout_seconds() == 120.0

    clock.advance(75.0)
    assert tracker.elapsed_seconds() == 75.0
    assert tracker.remaining_timeout_seconds() == 45.0
    tracker.check_timeout()

    clock.advance(50.0)
    assert tracker.remaining_timeout_seconds() == 0.0
    with pytest.raises(RunTimedOutError) as exc_info:
        tracker.check_timeout()
    assert exc_info.value.target_state == RunState.TIMED_OUT

    snap = tracker.snapshot()
    assert snap["steps_used"] == 0
    assert snap["max_steps"] == 15
    assert snap["cost_usd"] == "0.0000"
    assert snap["timeout_seconds"] == 120.0


def test_duplicate_tool_call_detector_and_workspace_version_reset() -> None:
    detector = DuplicateToolCallDetector(max_duplicate_tool_calls=2)
    hash_a = "a" * 64
    hash_b = "b" * 64

    # First call succeeds.
    assert detector.check_and_record("search_code", hash_a, workspace_version=0) == 1
    # Different args_hash allowed.
    assert detector.check_and_record("search_code", hash_b, workspace_version=0) == 1
    # Same (tool_name, args_hash) at NEW workspace_version allowed (e.g. after apply_patch).
    assert detector.check_and_record("search_code", hash_a, workspace_version=1) == 1

    # Repeating identical (tool_name, args_hash) at same workspace_version aborts.
    with pytest.raises(DuplicateToolCallLoopError) as exc_info:
        detector.check_and_record("search_code", hash_a, workspace_version=0)
    assert exc_info.value.target_state == RunState.FAILED
    assert exc_info.value.tool_name == "search_code"
    assert exc_info.value.args_hash == hash_a
    assert exc_info.value.repeat_count == 2

    # Delegating via GuardrailTracker works identically.
    tracker = GuardrailTracker(GuardrailConfig(), clock=_FakeClock())
    assert tracker.check_and_record_tool_call("run_tests", hash_a, workspace_version=0) == 1
    assert tracker.check_and_record_tool_call("run_tests", hash_a, workspace_version=1) == 1
    with pytest.raises(DuplicateToolCallLoopError):
        tracker.check_and_record_tool_call("run_tests", hash_a, workspace_version=1)


# ---------------------------------------------------------------------------
# Root-Cause Confidence Gate
# ---------------------------------------------------------------------------


def test_confidence_gate_passes_valid_assessment_with_real_snapshot_file(tmp_path: Path) -> None:
    src = tmp_path / "src" / "billing.py"
    src.parent.mkdir(parents=True)
    src.write_text("def calculate_discount():\n    pass\n", encoding="utf-8")

    assessment = _make_valid_assessment()
    decision = evaluate_confidence_gate(
        assessment,
        config=ConfidenceGateConfig(min_confidence_score=0.70),
        snapshot_root=tmp_path,
    )
    assert decision.passed is True
    assert decision.target_state == RunState.PATCHING
    assert decision.rejection_reasons == ()

    payload = decision.to_run_confidence_payload()
    assert payload["passed"] is True
    assert payload["target_state"] == "PATCHING"
    assert payload["rejection_reasons"] == []
    # Must be cleanly JSON-serializable for Run.confidence_payload JSONB.
    assert json.loads(json.dumps(payload)) == payload


def test_confidence_gate_rejects_low_score_missing_fields_protected_traversal_and_hallucination(
    tmp_path: Path,
) -> None:
    real_file = tmp_path / "src" / "billing.py"
    real_file.parent.mkdir(parents=True)
    real_file.write_text("x = 1\n", encoding="utf-8")

    # 1. Low confidence score (0.69 < 0.70)
    d_low = evaluate_confidence_gate(
        _make_valid_assessment(confidence_score=0.69),
        snapshot_root=tmp_path,
    )
    assert d_low.passed is False
    assert d_low.target_state == RunState.LOW_CONFIDENCE
    assert any("below minimum" in r for r in d_low.rejection_reasons)

    # 2. Empty evidence_refs
    d_no_ev = evaluate_confidence_gate(
        _make_valid_assessment(evidence_refs=[]),
        snapshot_root=tmp_path,
    )
    assert d_no_ev.passed is False
    assert d_no_ev.target_state == RunState.LOW_CONFIDENCE
    assert any("evidence_refs" in r for r in d_no_ev.rejection_reasons)

    # 3. Empty affected_files
    d_no_files = evaluate_confidence_gate(
        _make_valid_assessment(affected_files=[]),
        snapshot_root=tmp_path,
    )
    assert d_no_files.passed is False
    assert d_no_files.target_state == RunState.LOW_CONFIDENCE
    assert any("affected_files" in r for r in d_no_files.rejection_reasons)

    # 4. Blank reproduction_plan
    d_no_repro = evaluate_confidence_gate(
        _make_valid_assessment(reproduction_plan="   "),
        snapshot_root=tmp_path,
    )
    assert d_no_repro.passed is False
    assert d_no_repro.target_state == RunState.LOW_CONFIDENCE
    assert any("reproduction_plan" in r for r in d_no_repro.rejection_reasons)

    # 5. Protected path obfuscated via /./ in affected_files
    d_prot = evaluate_confidence_gate(
        _make_valid_assessment(affected_files=[".github/./workflows/ci.yml"]),
        snapshot_root=tmp_path,
    )
    assert d_prot.passed is False
    assert d_prot.target_state == RunState.LOW_CONFIDENCE
    assert any("Protected path" in r for r in d_prot.rejection_reasons)

    # 6. Path traversal in affected_files and evidence_refs
    d_trav = evaluate_confidence_gate(
        _make_valid_assessment(
            affected_files=["../escape.py"],
            evidence_refs=[
                EvidenceRef(
                    file_path="../secret.py",
                    start_line=1,
                    end_line=2,
                    rationale="escape",
                )
            ],
        ),
        snapshot_root=tmp_path,
    )
    assert d_trav.passed is False
    assert d_trav.target_state == RunState.LOW_CONFIDENCE
    assert len(d_trav.rejection_reasons) == 2

    # 7. Hallucinated non-existent evidence_ref.file_path against snapshot_root
    d_hallucinated = evaluate_confidence_gate(
        _make_valid_assessment(
            evidence_refs=[
                EvidenceRef(
                    file_path="src/does_not_exist.py",
                    start_line=1,
                    end_line=5,
                    rationale="hallucinated file",
                )
            ]
        ),
        snapshot_root=tmp_path,
    )
    assert d_hallucinated.passed is False
    assert d_hallucinated.target_state == RunState.LOW_CONFIDENCE
    assert any("does not exist" in r for r in d_hallucinated.rejection_reasons)


def test_parse_root_cause_assessment_plain_fenced_and_invalid() -> None:
    payload: dict[str, Any] = {
        "root_cause": "Off-by-one boundary error",
        "evidence_refs": [
            {
                "file_path": "src/app.py",
                "start_line": 4,
                "end_line": 6,
                "symbol_name": "slice_items",
                "rationale": "Uses < instead of <=",
            }
        ],
        "affected_files": ["src/app.py"],
        "confidence_score": 0.91,
        "reproduction_plan": "pytest tests/test_app.py",
    }
    raw_json = json.dumps(payload)
    parsed_plain = parse_root_cause_assessment(raw_json)
    assert parsed_plain.confidence_score == 0.91

    parsed_fenced = parse_root_cause_assessment(f"```json\n{raw_json}\n```")
    assert parsed_fenced == parsed_plain

    # Invalid JSON
    with pytest.raises(ConfidenceAssessmentParseError):
        parse_root_cause_assessment("{bad json")

    # Unknown field rejected (extra="forbid")
    with pytest.raises(ConfidenceAssessmentParseError):
        parse_root_cause_assessment(json.dumps({**payload, "extra_field": "nope"}))

    # confidence_score > 1.0 rejected
    with pytest.raises(ConfidenceAssessmentParseError):
        parse_root_cause_assessment(json.dumps({**payload, "confidence_score": 1.2}))

    # end_line < start_line rejected
    bad_ev = {**payload, "evidence_refs": [{**payload["evidence_refs"][0], "end_line": 2}]}
    with pytest.raises(ConfidenceAssessmentParseError):
        parse_root_cause_assessment(json.dumps(bad_ev))

    # NaN / inf rejected by RootCauseAssessment
    with pytest.raises(ValidationError):
        _make_valid_assessment(confidence_score=float("nan"))


def test_root_cause_assessment_schema_compat_and_sandbox_settings_isolation() -> None:
    raw_schema = RootCauseAssessment.model_json_schema()
    assert raw_schema.get("additionalProperties") is False

    gemini_schema = sanitize_schema_for_gemini(raw_schema)
    gemini_keys = _collect_keys(gemini_schema)
    assert "$defs" not in gemini_keys
    assert "$ref" not in gemini_keys
    assert "additionalProperties" not in gemini_keys
    assert "anyOf" not in gemini_keys

    # SECURITY INVARIANT: SandboxSettings must never gain agent guardrail/credential fields.
    sandbox_fields = set(SandboxSettings.model_fields)
    for forbidden in (
        "max_agent_steps",
        "max_issue_tokens",
        "max_issue_budget_usd",
        "agent_timeout_seconds",
        "min_confidence_score",
        "gemini_api_key",
        "xai_api_key",
    ):
        assert forbidden not in sandbox_fields
