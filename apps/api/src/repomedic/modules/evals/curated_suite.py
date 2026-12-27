"""Deterministic 36-case curated Python/Pytest benchmark suite (6 multi-file packages)."""

from __future__ import annotations

import difflib
import os
import shutil
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from repomedic.modules.evals.dataset import BenchmarkCase, BenchmarkDataset
from repomedic.modules.indexing.snapshot_store import validate_commit_sha

CURATED_DATASET_NAME: str = "repomedic-curated-python-36"
CURATED_DATASET_DESCRIPTION: str = (
    "36 deterministic, self-contained Python/Pytest bug cases across 6 multi-file "
    "packages (6 bugs per package, 13 .py files each) with gold diffs and repro tests."
)

_FIXED_GIT_DATE: str = "2026-01-01T00:00:00Z"
_FIXED_GIT_NAME: str = "RepoMedic Benchmark"
_FIXED_GIT_EMAIL: str = "benchmark@repomedic.local"
_ALLOWED_GIT_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SYSTEMROOT",
    "WINDIR",
    "TEMP",
    "TMP",
    "TMPDIR",
    "PATHEXT",
    "COMSPEC",
    "LANG",
    "LC_ALL",
)


@dataclass(frozen=True, slots=True)
class CuratedBugSpec:
    """Internal definition of one curated bug injected into a clean package."""

    case_id: str
    package_name: str
    issue_number: int
    issue_title: str
    issue_body: str
    category: str
    target_file: str
    ground_truth_symbols: tuple[str, ...]
    buggy_snippet: str
    fixed_snippet: str
    repro_test_filename: str
    repro_test_content: str


@dataclass(frozen=True, slots=True)
class CuratedPackageSpec:
    """Internal definition of a clean multi-file Python package (>= 12 .py files)."""

    name: str
    repo_slug: str
    clean_files: Mapping[str, str]
    pass_to_pass_tests: tuple[str, ...]


def _build_git_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _ALLOWED_GIT_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": _FIXED_GIT_NAME,
            "GIT_AUTHOR_EMAIL": _FIXED_GIT_EMAIL,
            "GIT_AUTHOR_DATE": _FIXED_GIT_DATE,
            "GIT_COMMITTER_NAME": _FIXED_GIT_NAME,
            "GIT_COMMITTER_EMAIL": _FIXED_GIT_EMAIL,
            "GIT_COMMITTER_DATE": _FIXED_GIT_DATE,
        }
    )
    return env


def _handle_rmtree_error(func: Any, path: str, exc: BaseException) -> None:
    if isinstance(exc, PermissionError):
        os.chmod(path, stat.S_IWRITE)
        func(path)
        return
    raise exc


def _remove_dir(path: Path) -> None:
    if path.exists() or path.is_symlink():
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path, onexc=_handle_rmtree_error)


def _run_git(repo_dir: Path, args: list[str], env: dict[str, str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def _make_modify_diff(rel_path: str, old_content: str, new_content: str) -> str:
    old_lines = old_content.splitlines()
    new_lines = new_content.splitlines()
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            lineterm="",
        )
    )
    if not diff_lines:
        raise ValueError(f"Empty gold diff generated for {rel_path}")
    return "\n".join(diff_lines) + "\n"


def _make_new_file_diff(rel_path: str, content: str) -> str:
    lines = content.splitlines()
    if not lines:
        raise ValueError(f"Cannot build new-file diff for empty {rel_path}")
    header = [
        "--- /dev/null",
        f"+++ b/{rel_path}",
        f"@@ -0,0 +1,{len(lines)} @@",
    ]
    body = [f"+{line}" for line in lines]
    return "\n".join([*header, *body]) + "\n"


def _pyproject(pkg: str) -> str:
    return (
        "[project]\n"
        f'name = "{pkg}"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.11"\n'
        "\n"
        "[tool.pytest.ini_options]\n"
        'pythonpath = ["src"]\n'
        'testpaths = ["tests"]\n'
    )


# ---------------------------------------------------------------------------
# Package 1: ledgerflow (invoicing, tax, discounts, refunds, FX, aging)
# ---------------------------------------------------------------------------

_LEDGERFLOW_FILES: dict[str, str] = {
    "pyproject.toml": _pyproject("ledgerflow"),
    "src/ledgerflow/__init__.py": (
        '"""LedgerFlow invoicing and billing utilities."""\n\n'
        "from ledgerflow.models import Invoice, LineItem, Payment\n\n"
        '__all__ = ["Invoice", "LineItem", "Payment"]\n'
    ),
    "src/ledgerflow/errors.py": (
        '"""Domain errors for LedgerFlow billing."""\n\n'
        "class BillingError(ValueError):\n"
        '    """Raised when an invoice or payment invariant is violated."""\n\n\n'
        "class CurrencyError(BillingError):\n"
        '    """Raised when an unsupported currency code is requested."""\n\n\n'
        "class RefundError(BillingError):\n"
        '    """Raised when a refund request cannot be processed."""\n'
    ),
    "src/ledgerflow/models.py": (
        '"""Core dataclasses for LedgerFlow billing records."""\n\n'
        "from __future__ import annotations\n\n"
        "from dataclasses import dataclass\n"
        "from datetime import date\n"
        "from decimal import Decimal\n\n\n"
        "@dataclass(frozen=True)\n"
        "class LineItem:\n"
        '    """Single billable item on a customer invoice."""\n\n'
        "    sku: str\n"
        "    quantity: int\n"
        "    unit_price: Decimal\n"
        "    taxable: bool = True\n\n\n"
        "@dataclass(frozen=True)\n"
        "class Invoice:\n"
        '    """Issued invoice with due date and currency."""\n\n'
        "    invoice_id: str\n"
        "    items: tuple[LineItem, ...]\n"
        "    due_date: date\n"
        '    currency: str = "USD"\n\n\n'
        "@dataclass(frozen=True)\n"
        "class Payment:\n"
        '    """Settled payment or partial payment against an invoice."""\n\n'
        "    payment_id: str\n"
        "    amount: Decimal\n"
        '    currency: str = "USD"\n'
    ),
    "src/ledgerflow/totals.py": (
        '"""Invoice subtotal and tax rounding helpers."""\n\n'
        "from __future__ import annotations\n\n"
        "from decimal import ROUND_HALF_UP, Decimal\n\n"
        "from ledgerflow.errors import BillingError\n"
        "from ledgerflow.models import Invoice\n\n"
        'TWO_PLACES = Decimal("0.01")\n\n\n'
        "def compute_subtotal(invoice: Invoice) -> Decimal:\n"
        '    """Return the pre-tax subtotal rounded to cents."""\n'
        '    total = Decimal("0.00")\n'
        "    for item in invoice.items:\n"
        "        if item.quantity < 0:\n"
        '            raise BillingError("quantity must be non-negative")\n'
        "        total += item.unit_price * item.quantity\n"
        "    return total.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)\n\n\n"
        "def compute_tax_amount(invoice: Invoice, tax_rate: Decimal) -> Decimal:\n"
        '    """Compute tax on taxable line items using half-up cent rounding."""\n'
        "    if tax_rate < 0:\n"
        '        raise BillingError("tax_rate must be non-negative")\n'
        '    taxable_base = Decimal("0.00")\n'
        "    for item in invoice.items:\n"
        "        if item.taxable:\n"
        "            taxable_base += item.unit_price * item.quantity\n"
        "    return (taxable_base * tax_rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)\n"
    ),
    "src/ledgerflow/discounts.py": (
        '"""Percentage and flat discount calculators."""\n\n'
        "from __future__ import annotations\n\n"
        "from decimal import ROUND_HALF_UP, Decimal\n\n"
        "from ledgerflow.errors import BillingError\n\n"
        'TWO_PLACES = Decimal("0.01")\n\n\n'
        "def apply_percentage_discount(amount: Decimal, percent: Decimal) -> Decimal:\n"
        '    """Apply a percentage discount in [0, 100] and floor at zero."""\n'
        '    if percent < 0 or percent > Decimal("100"):\n'
        '        raise BillingError("discount percent must be between 0 and 100")\n'
        '    discounted = amount * (Decimal("100") - percent) / Decimal("100")\n'
        '    return max(Decimal("0.00"), '
        "discounted.quantize(TWO_PLACES, rounding=ROUND_HALF_UP))\n\n\n"
        "def apply_flat_credit(amount: Decimal, credit: Decimal) -> Decimal:\n"
        '    """Subtract a flat credit amount without producing a negative balance."""\n'
        "    if credit < 0:\n"
        '        raise BillingError("credit must be non-negative")\n'
        '    return max(Decimal("0.00"), (amount - credit).quantize(TWO_PLACES))\n'
    ),
    "src/ledgerflow/refunds.py": (
        '"""Refund eligibility and remaining balance calculations."""\n\n'
        "from __future__ import annotations\n\n"
        "from decimal import Decimal\n\n"
        "from ledgerflow.errors import RefundError\n\n\n"
        "def calculate_refundable_balance(paid: Decimal, refunded: Decimal) -> Decimal:\n"
        '    """Return how much of a paid invoice remains eligible for refund."""\n'
        "    if paid < 0 or refunded < 0:\n"
        '        raise RefundError("amounts must be non-negative")\n'
        "    if refunded > paid:\n"
        '        raise RefundError("refunded total exceeds paid total")\n'
        "    return paid - refunded\n\n\n"
        "def validate_refund_amount(paid: Decimal, refunded: Decimal, request: Decimal) -> bool:\n"
        '    """Return True if a refund request does not exceed the remaining paid balance."""\n'
        "    if request <= 0:\n"
        '        raise RefundError("refund request must be positive")\n'
        "    remaining = calculate_refundable_balance(paid, refunded)\n"
        "    return request <= remaining\n"
    ),
    "src/ledgerflow/currency.py": (
        '"""Currency conversion helpers with fixed FX tables."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Mapping\n"
        "from decimal import ROUND_HALF_UP, Decimal\n\n"
        "from ledgerflow.errors import CurrencyError\n\n"
        'TWO_PLACES = Decimal("0.01")\n\n\n'
        "def convert_currency(\n"
        "    amount: Decimal,\n"
        "    from_code: str,\n"
        "    to_code: str,\n"
        "    rates_to_usd: Mapping[str, Decimal],\n"
        ") -> Decimal:\n"
        '    """Convert amount between currencies via USD base rates."""\n'
        "    src = from_code.upper()\n"
        "    dst = to_code.upper()\n"
        "    if src not in rates_to_usd:\n"
        '        raise CurrencyError(f"unsupported source currency: {src}")\n'
        "    if dst not in rates_to_usd:\n"
        '        raise CurrencyError(f"unsupported target currency: {dst}")\n'
        "    if src == dst:\n"
        "        return amount.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)\n"
        "    usd_value = amount * rates_to_usd[src]\n"
        "    converted = usd_value / rates_to_usd[dst]\n"
        "    return converted.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)\n"
    ),
    "src/ledgerflow/aging.py": (
        '"""Accounts receivable aging bucket classification."""\n\n'
        "from __future__ import annotations\n\n"
        "from datetime import date\n\n\n"
        "def classify_aging_bucket(due_date: date, as_of: date) -> str:\n"
        '    """Classify an unpaid invoice into AR aging buckets."""\n'
        "    days_overdue = (as_of - due_date).days\n"
        "    if days_overdue <= 0:\n"
        '        return "current"\n'
        "    if days_overdue <= 30:\n"
        '        return "1-30"\n'
        "    if days_overdue <= 60:\n"
        '        return "31-60"\n'
        "    if days_overdue <= 90:\n"
        '        return "61-90"\n'
        '    return "90+"\n\n\n'
        "def is_past_due(due_date: date, as_of: date) -> bool:\n"
        '    """Return True strictly when as_of is after due_date."""\n'
        "    return as_of > due_date\n"
    ),
    "src/ledgerflow/reporting.py": (
        '"""Ledger summary formatting helpers (distractor module)."""\n\n'
        "from __future__ import annotations\n\n"
        "from decimal import Decimal\n\n"
        "from ledgerflow.models import Invoice\n\n\n"
        "def format_money(amount: Decimal, currency: str = \"USD\") -> str:\n"
        '    """Format a monetary amount with its ISO currency prefix."""\n'
        '    return f"{currency.upper()} {amount:.2f}"\n\n\n'
        "def summarize_invoice_skus(invoice: Invoice) -> list[str]:\n"
        '    """Return sorted unique SKUs appearing on an invoice."""\n'
        "    return sorted({item.sku for item in invoice.items})\n"
    ),
    "tests/test_totals.py": (
        "from datetime import date\n"
        "from decimal import Decimal\n\n"
        "from ledgerflow.models import Invoice, LineItem\n"
        "from ledgerflow.totals import compute_subtotal\n\n\n"
        "def test_subtotal_multiple_items() -> None:\n"
        "    inv = Invoice(\n"
        '        "inv-1",\n'
        '        (LineItem("A", 2, Decimal("10.00")), LineItem("B", 1, Decimal("5.50"))),\n'
        "        date(2026, 1, 10),\n"
        "    )\n"
        '    assert compute_subtotal(inv) == Decimal("25.50")\n'
    ),
    "tests/test_discounts.py": (
        "from decimal import Decimal\n\n"
        "from ledgerflow.discounts import apply_flat_credit\n\n\n"
        "def test_flat_credit_floors_at_zero() -> None:\n"
        '    assert apply_flat_credit(Decimal("10.00"), Decimal("25.00")) == Decimal("0.00")\n'
    ),
    "tests/test_refunds.py": (
        "from decimal import Decimal\n\n"
        "from ledgerflow.refunds import calculate_refundable_balance\n\n\n"
        "def test_remaining_balance() -> None:\n"
        '    assert calculate_refundable_balance(Decimal("50.00"), '
        'Decimal("15.00")) == Decimal("35.00")\n'
    ),
    "tests/test_aging_and_currency.py": (
        "from datetime import date\n"
        "from decimal import Decimal\n\n"
        "from ledgerflow.aging import is_past_due\n"
        "from ledgerflow.reporting import format_money\n\n\n"
        "def test_past_due_and_format() -> None:\n"
        "    assert is_past_due(date(2026, 1, 1), date(2026, 1, 2)) is True\n"
        '    assert format_money(Decimal("12.5"), "eur") == "EUR 12.50"\n'
    ),
}


# ---------------------------------------------------------------------------
# Package 2: cronpulse (schedule parsing, backoff, jitter, windows, TZ)
# ---------------------------------------------------------------------------

_CRONPULSE_FILES: dict[str, str] = {
    "pyproject.toml": _pyproject("cronpulse"),
    "src/cronpulse/__init__.py": (
        '"""CronPulse job scheduling helpers."""\n\n'
        "from cronpulse.models import JobWindow, RetryPolicy\n\n"
        '__all__ = ["JobWindow", "RetryPolicy"]\n'
    ),
    "src/cronpulse/errors.py": (
        '"""Scheduling validation errors."""\n\n'
        "class ScheduleError(ValueError):\n"
        '    """Raised when a schedule expression or window is invalid."""\n'
    ),
    "src/cronpulse/models.py": (
        '"""Core dataclasses for scheduled jobs."""\n\n'
        "from __future__ import annotations\n\n"
        "from dataclasses import dataclass\n"
        "from datetime import datetime\n\n\n"
        "@dataclass(frozen=True)\n"
        "class JobWindow:\n"
        '    """Half-open execution window [start, end)."""\n\n'
        "    start: datetime\n"
        "    end: datetime\n\n\n"
        "@dataclass(frozen=True)\n"
        "class RetryPolicy:\n"
        '    """Exponential retry policy bounds."""\n\n'
        "    base_seconds: float\n"
        "    max_seconds: float\n"
        "    max_attempts: int = 5\n"
    ),
    "src/cronpulse/parser.py": (
        '"""Numeric field parser for cron-style ranges."""\n\n'
        "from __future__ import annotations\n\n"
        "from cronpulse.errors import ScheduleError\n\n\n"
        "def parse_step_range(expr: str, minimum: int, maximum: int) -> list[int]:\n"
        '    """Expand a `start-end/step` or `*/step` cron field inclusively."""\n'
        '    parts = expr.strip().split("/")\n'
        "    if len(parts) > 2:\n"
        '        raise ScheduleError(f"invalid step syntax: {expr}")\n'
        "    step = int(parts[1]) if len(parts) == 2 else 1\n"
        "    if step <= 0:\n"
        '        raise ScheduleError("step must be positive")\n'
        "    range_part = parts[0]\n"
        '    if range_part == "*":\n'
        "        lo, hi = minimum, maximum\n"
        '    elif "-" in range_part:\n'
        '        lo_s, hi_s = range_part.split("-", 1)\n'
        "        lo, hi = int(lo_s), int(hi_s)\n"
        "    else:\n"
        "        val = int(range_part)\n"
        "        lo, hi = val, val\n"
        "    if lo < minimum or hi > maximum or lo > hi:\n"
        '        raise ScheduleError(f"range out of bounds: {expr}")\n'
        "    return list(range(lo, hi + 1, step))\n"
    ),
    "src/cronpulse/backoff.py": (
        '"""Exponential backoff delay calculation."""\n\n'
        "from __future__ import annotations\n\n"
        "from cronpulse.errors import ScheduleError\n"
        "from cronpulse.models import RetryPolicy\n\n\n"
        "def compute_backoff_delay(attempt: int, policy: RetryPolicy) -> float:\n"
        '    """Compute delay in seconds for 1-indexed retry attempt, capped at max_seconds."""\n'
        "    if attempt < 1:\n"
        '        raise ScheduleError("attempt must be >= 1")\n'
        "    if policy.base_seconds < 0 or policy.max_seconds < 0:\n"
        '        raise ScheduleError("policy durations must be non-negative")\n'
        "    raw = policy.base_seconds * (2 ** (attempt - 1))\n"
        "    return min(raw, policy.max_seconds)\n"
    ),
    "src/cronpulse/jitter.py": (
        '"""Deterministic bounded jitter adjustment."""\n\n'
        "from __future__ import annotations\n\n"
        "from cronpulse.errors import ScheduleError\n\n\n"
        "def apply_bounded_jitter(delay: float, factor: float, unit_sample: float) -> float:\n"
        '    """Shift delay within +/- factor * delay using unit_sample in [0, 1], '
        'flooring at 0."""\n'
        "    if factor < 0 or factor > 1:\n"
        '        raise ScheduleError("factor must be within [0, 1]")\n'
        "    if unit_sample < 0 or unit_sample > 1:\n"
        '        raise ScheduleError("unit_sample must be within [0, 1]")\n'
        "    offset = (2.0 * unit_sample - 1.0) * factor * delay\n"
        "    return max(0.0, delay + offset)\n"
    ),
    "src/cronpulse/windows.py": (
        '"""Half-open interval overlap and duration helpers."""\n\n'
        "from __future__ import annotations\n\n"
        "from cronpulse.errors import ScheduleError\n"
        "from cronpulse.models import JobWindow\n\n\n"
        "def windows_overlap(first: JobWindow, second: JobWindow) -> bool:\n"
        '    """Return True if two half-open [start, end) windows strictly overlap."""\n'
        "    if first.end < first.start or second.end < second.start:\n"
        '        raise ScheduleError("window end precedes start")\n'
        "    return first.start < second.end and second.start < first.end\n\n\n"
        "def window_duration_seconds(window: JobWindow) -> float:\n"
        '    """Return duration of a valid window in seconds."""\n'
        "    if window.end < window.start:\n"
        '        raise ScheduleError("window end precedes start")\n'
        "    return (window.end - window.start).total_seconds()\n"
    ),
    "src/cronpulse/clamp.py": (
        '"""Interval clamping and deadline checks."""\n\n'
        "from __future__ import annotations\n\n"
        "from cronpulse.errors import ScheduleError\n\n\n"
        "def clamp_interval_seconds(value: int, minimum: int, maximum: int) -> int:\n"
        '    """Clamp a polling interval into the closed interval [minimum, maximum]."""\n'
        "    if minimum > maximum:\n"
        '        raise ScheduleError("minimum exceeds maximum")\n'
        "    if value < minimum:\n"
        "        return minimum\n"
        "    if value > maximum:\n"
        "        return maximum\n"
        "    return value\n"
    ),
    "src/cronpulse/tz.py": (
        '"""Timezone offset helpers for fixed-offset schedules."""\n\n'
        "from __future__ import annotations\n\n"
        "from datetime import UTC, datetime, timedelta, timezone\n\n\n"
        "def shift_to_utc_offset(dt: datetime, offset_minutes: int) -> datetime:\n"
        '    """Convert an aware datetime to a fixed UTC offset."""\n'
        "    base = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)\n"
        "    target_tz = timezone(timedelta(minutes=offset_minutes))\n"
        "    return base.astimezone(target_tz)\n\n\n"
        "def format_iso_utc(dt: datetime) -> str:\n"
        '    """Format datetime as UTC ISO-8601 string with trailing Z."""\n'
        "    return dt.astimezone(UTC).replace(tzinfo=None).isoformat() + \"Z\"\n"
    ),
    "tests/test_parser.py": (
        "from cronpulse.parser import parse_step_range\n\n\n"
        "def test_parse_single_value() -> None:\n"
        '    assert parse_step_range("5", 0, 59) == [5]\n'
    ),
    "tests/test_backoff.py": (
        "from cronpulse.backoff import compute_backoff_delay\n"
        "from cronpulse.models import RetryPolicy\n\n\n"
        "def test_backoff_cap() -> None:\n"
        "    policy = RetryPolicy(base_seconds=2.0, max_seconds=5.0)\n"
        "    assert compute_backoff_delay(4, policy) == 5.0\n"
    ),
    "tests/test_windows.py": (
        "from datetime import UTC, datetime\n\n"
        "from cronpulse.models import JobWindow\n"
        "from cronpulse.windows import window_duration_seconds\n\n\n"
        "def test_window_duration() -> None:\n"
        "    w = JobWindow(datetime(2026, 1, 1, 10, 0, tzinfo=UTC), "
        "datetime(2026, 1, 1, 10, 5, tzinfo=UTC))\n"
        "    assert window_duration_seconds(w) == 300.0\n"
    ),
    "tests/test_tz_and_clamp.py": (
        "from datetime import UTC, datetime\n\n"
        "from cronpulse.tz import format_iso_utc\n\n\n"
        "def test_format_iso_utc() -> None:\n"
        "    assert format_iso_utc(datetime(2026, 1, 1, 12, 0, tzinfo=UTC)) == "
        '"2026-01-01T12:00:00Z"\n'
    ),
}


# ---------------------------------------------------------------------------
# Package 3: textkit (slugify, truncate, templates, CSV, markdown, tokenizer)
# ---------------------------------------------------------------------------

_TEXTKIT_FILES: dict[str, str] = {
    "pyproject.toml": _pyproject("textkit"),
    "src/textkit/__init__.py": (
        '"""TextKit formatting, rendering, and tokenization helpers."""\n\n'
        "from textkit.slugs import slugify_title\n\n"
        '__all__ = ["slugify_title"]\n'
    ),
    "src/textkit/errors.py": (
        '"""TextKit validation exceptions."""\n\n'
        "class TextFormatError(ValueError):\n"
        '    """Raised when text input violates formatting constraints."""\n'
    ),
    "src/textkit/slugs.py": (
        '"""URL-safe slug generator."""\n\n'
        "from __future__ import annotations\n\n"
        "import re\n\n"
        '_NON_ALNUM = re.compile(r"[^a-z0-9]+")\n\n\n'
        "def slugify_title(title: str) -> str:\n"
        '    """Convert arbitrary title text into a lowercase hyphenated slug."""\n'
        "    lowered = title.strip().lower()\n"
        '    collapsed = _NON_ALNUM.sub("-", lowered)\n'
        '    return collapsed.strip("-")\n'
    ),
    "src/textkit/truncate.py": (
        '"""Word-aware string truncation utilities."""\n\n'
        "from __future__ import annotations\n\n"
        "from textkit.errors import TextFormatError\n\n\n"
        'def truncate_words(text: str, max_chars: int, ellipsis: str = "...") -> str:\n'
        '    """Truncate text to at most max_chars without cutting mid-word when possible."""\n'
        "    if max_chars < 0:\n"
        '        raise TextFormatError("max_chars must be non-negative")\n'
        "    if len(text) <= max_chars:\n"
        "        return text\n"
        "    if max_chars <= len(ellipsis):\n"
        "        return ellipsis[:max_chars]\n"
        "    budget = max_chars - len(ellipsis)\n"
        "    prefix = text[:budget]\n"
        "    if text[budget : budget + 1] == \" \" or \" \" not in prefix:\n"
        "        return prefix.rstrip() + ellipsis\n"
        '    cut = prefix.rfind(" ")\n'
        "    return prefix[:cut].rstrip() + ellipsis\n"
    ),
    "src/textkit/templates.py": (
        '"""Lightweight {{key}} placeholder substitution."""\n\n'
        "from __future__ import annotations\n\n"
        "import re\n"
        "from collections.abc import Mapping\n\n"
        "from textkit.errors import TextFormatError\n\n"
        '_TOKEN_RE = re.compile(r"\\{\\{\\s*([a-zA-Z0-9_]+)\\s*\\}\\}")\n\n\n'
        "def render_template(template: str, context: Mapping[str, object]) -> str:\n"
        '    """Replace {{name}} placeholders; raise TextFormatError on missing keys."""\n'
        "    def _replace(match: re.Match[str]) -> str:\n"
        "        key = match.group(1)\n"
        "        if key not in context:\n"
        '            raise TextFormatError(f"missing template variable: {key}")\n'
        "        return str(context[key])\n\n"
        "    return _TOKEN_RE.sub(_replace, template)\n"
    ),
    "src/textkit/csv_rows.py": (
        '"""RFC-4180 style CSV cell escaping."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Sequence\n\n\n"
        "def format_csv_row(values: Sequence[object]) -> str:\n"
        '    """Quote cells containing commas, quotes, or newlines and double inner quotes."""\n'
        "    encoded: list[str] = []\n"
        "    for raw in values:\n"
        "        text = str(raw)\n"
        '        if any(ch in text for ch in (",", \'"\', "\\n", "\\r")):\n'
        '            escaped = text.replace(\'"\', \'""\')\n'
        '            encoded.append(f\'"{escaped}"\')\n'
        "        else:\n"
        "            encoded.append(text)\n"
        '    return ",".join(encoded)\n'
    ),
    "src/textkit/markdown.py": (
        '"""Markdown heading extraction helpers."""\n\n'
        "from __future__ import annotations\n\n"
        "import re\n\n"
        '_HEADING_RE = re.compile(r"^(#{1,6})\\s+(.+?)\\s*#*\\s*$")\n\n\n'
        "def extract_headings(doc: str) -> list[tuple[int, str]]:\n"
        '    """Extract (level, text) tuples for ATX Markdown headings outside code fences."""\n'
        "    headings: list[tuple[int, str]] = []\n"
        "    in_fence = False\n"
        "    for line in doc.splitlines():\n"
        '        if line.strip().startswith("```"):\n'
        "            in_fence = not in_fence\n"
        "            continue\n"
        "        if in_fence:\n"
        "            continue\n"
        "        match = _HEADING_RE.match(line)\n"
        "        if match:\n"
        "            headings.append((len(match.group(1)), match.group(2).strip()))\n"
        "    return headings\n"
    ),
    "src/textkit/tokenizer.py": (
        '"""Search tokenization and stopword filtering."""\n\n'
        "from __future__ import annotations\n\n"
        "import re\n\n"
        '_WORD_RE = re.compile(r"[a-zA-Z0-9_]+")\n'
        '_STOPWORDS = frozenset({"the", "and", "of", "to", "a", "in"})\n\n\n'
        "def tokenize_search_terms(query: str) -> list[str]:\n"
        '    """Lowercase alphanumeric tokens preserving first-seen order without duplicates."""\n'
        "    seen: set[str] = set()\n"
        "    tokens: list[str] = []\n"
        "    for match in _WORD_RE.finditer(query.lower()):\n"
        "        tok = match.group(0)\n"
        "        if tok in _STOPWORDS or tok in seen:\n"
        "            continue\n"
        "        seen.add(tok)\n"
        "        tokens.append(tok)\n"
        "    return tokens\n"
    ),
    "src/textkit/whitespace.py": (
        '"""Whitespace normalization utilities (distractor module)."""\n\n'
        "from __future__ import annotations\n\n\n"
        "def collapse_blank_lines(text: str) -> str:\n"
        '    """Reduce consecutive blank lines down to a single empty line."""\n'
        "    out: list[str] = []\n"
        "    blank_seen = False\n"
        "    for line in text.splitlines():\n"
        "        if not line.strip():\n"
        "            if not blank_seen:\n"
        '                out.append("")\n'
        "            blank_seen = True\n"
        "        else:\n"
        "            blank_seen = False\n"
        "            out.append(line)\n"
        '    return "\\n".join(out)\n'
    ),
    "tests/test_slugs.py": (
        "from textkit.slugs import slugify_title\n\n\n"
        "def test_slugify_basic() -> None:\n"
        '    assert slugify_title("Hello World") == "hello-world"\n'
    ),
    "tests/test_truncate.py": (
        "from textkit.truncate import truncate_words\n\n\n"
        "def test_truncate_short_unchanged() -> None:\n"
        '    assert truncate_words("short", 10) == "short"\n'
    ),
    "tests/test_templates_csv.py": (
        "from textkit.csv_rows import format_csv_row\n"
        "from textkit.templates import render_template\n\n\n"
        "def test_basic_render_and_csv() -> None:\n"
        '    assert render_template("hi {{name}}", {"name": "ada"}) == "hi ada"\n'
        '    assert format_csv_row(["a", "b"]) == "a,b"\n'
    ),
    "tests/test_markdown_tokens.py": (
        "from textkit.markdown import extract_headings\n"
        "from textkit.whitespace import collapse_blank_lines\n\n\n"
        "def test_heading_and_blank_lines() -> None:\n"
        '    assert extract_headings("# Intro") == [(1, "Intro")]\n'
        '    assert collapse_blank_lines("a\\n\\n\\nb") == "a\\n\\nb"\n'
    ),
}


# ---------------------------------------------------------------------------
# Package 4: pathguard (normalize, glob, query strings, MIME, URL join, hashes)
# ---------------------------------------------------------------------------

_PATHGUARD_FILES: dict[str, str] = {
    "pyproject.toml": _pyproject("pathguard"),
    "src/pathguard/__init__.py": (
        '"""PathGuard safe path, URL, and manifest helpers."""\n\n'
        "from pathguard.normalize import normalize_rel_path\n\n"
        '__all__ = ["normalize_rel_path"]\n'
    ),
    "src/pathguard/errors.py": (
        '"""Path and URL validation errors."""\n\n'
        "class PathGuardError(ValueError):\n"
        '    """Raised when a path or URL violates safety invariants."""\n'
    ),
    "src/pathguard/normalize.py": (
        '"""POSIX relative path normalization."""\n\n'
        "from __future__ import annotations\n\n"
        "import posixpath\n\n"
        "from pathguard.errors import PathGuardError\n\n\n"
        "def normalize_rel_path(raw: str) -> str:\n"
        '    """Normalize a relative POSIX path and reject absolute or parent escapes."""\n'
        '    if not raw or "\\x00" in raw:\n'
        '        raise PathGuardError("empty or NUL path")\n'
        '    cleaned = raw.replace("\\\\", "/")\n'
        '    if cleaned.startswith("/"):\n'
        '        raise PathGuardError("absolute paths are rejected")\n'
        "    norm = posixpath.normpath(cleaned)\n"
        '    if norm in ("..", ".") or norm.startswith("../"):\n'
        '        raise PathGuardError("path traversal rejected")\n'
        "    return norm\n"
    ),
    "src/pathguard/globs.py": (
        '"""Extension and path-prefix glob matching."""\n\n'
        "from __future__ import annotations\n\n"
        "import fnmatch\n\n\n"
        "def matches_protected_glob(path: str, patterns: tuple[str, ...]) -> bool:\n"
        '    """Return True if normalized path matches any glob case-insensitively."""\n'
        '    norm = path.replace("\\\\", "/").lstrip("./").lower()\n'
        "    for raw_pat in patterns:\n"
        '        pat = raw_pat.replace("\\\\", "/").lstrip("./").lower()\n'
        '        if pat.endswith("/"):\n'
        "            if norm.startswith(pat) or norm == pat[:-1]:\n"
        "                return True\n"
        "        elif fnmatch.fnmatchcase(norm, pat):\n"
        "            return True\n"
        "    return False\n"
    ),
    "src/pathguard/querystring.py": (
        '"""Deterministic URL query string parsing."""\n\n'
        "from __future__ import annotations\n\n"
        "from urllib.parse import unquote_plus\n\n\n"
        "def parse_query_params(query: str) -> dict[str, list[str]]:\n"
        '    """Parse a query string into key -> list[values], keeping empty values."""\n'
        '    stripped = query.lstrip("?")\n'
        "    if not stripped:\n"
        "        return {}\n"
        "    params: dict[str, list[str]] = {}\n"
        '    for pair in stripped.split("&"):\n'
        "        if not pair:\n"
        "            continue\n"
        '        key, sep, val = pair.partition("=")\n'
        "        k = unquote_plus(key)\n"
        '        v = unquote_plus(val) if sep else ""\n'
        "        params.setdefault(k, []).append(v)\n"
        "    return params\n"
    ),
    "src/pathguard/mime.py": (
        '"""File extension to MIME type lookup."""\n\n'
        "from __future__ import annotations\n\n"
        "from pathlib import PurePosixPath\n\n"
        "_MIME_MAP: dict[str, str] = {\n"
        '    ".json": "application/json",\n'
        '    ".txt": "text/plain",\n'
        '    ".py": "text/x-python",\n'
        '    ".md": "text/markdown",\n'
        '    ".csv": "text/csv",\n'
        '    ".tar.gz": "application/gzip",\n'
        "}\n\n\n"
        "def detect_mime_type(filename: str) -> str:\n"
        '    """Return MIME type matching filename suffix (supporting compound .tar.gz)."""\n'
        "    lower = filename.strip().lower()\n"
        '    if lower.endswith(".tar.gz"):\n'
        '        return _MIME_MAP[".tar.gz"]\n'
        "    ext = PurePosixPath(lower).suffix\n"
        '    return _MIME_MAP.get(ext, "application/octet-stream")\n'
    ),
    "src/pathguard/urls.py": (
        '"""Safe base URL and relative segment joining."""\n\n'
        "from __future__ import annotations\n\n"
        "from pathguard.errors import PathGuardError\n\n\n"
        "def join_url_path(base_url: str, segment: str) -> str:\n"
        '    """Join a base HTTP(S) URL with a relative segment without double slashes."""\n'
        '    clean_base = base_url.strip().rstrip("/")\n'
        '    clean_seg = segment.strip().lstrip("/")\n'
        '    if "://" not in clean_base:\n'
        '        raise PathGuardError("base_url must include scheme")\n'
        "    if not clean_seg:\n"
        "        return clean_base\n"
        '    return f"{clean_base}/{clean_seg}"\n'
    ),
    "src/pathguard/checksum.py": (
        '"""SHA-256 manifest line parsing and comparison."""\n\n'
        "from __future__ import annotations\n\n"
        "import hashlib\n"
        "import hmac\n\n\n"
        "def verify_sha256_hex(data: bytes, expected_hex: str) -> bool:\n"
        '    """Constant-time case-insensitive verification of a SHA-256 digest."""\n'
        "    actual = hashlib.sha256(data).hexdigest()\n"
        "    return hmac.compare_digest(actual, expected_hex.strip().lower())\n\n\n"
        "def compute_manifest_line(path: str, data: bytes) -> str:\n"
        '    """Render a deterministic `<sha256>  <path>` checksum line."""\n'
        '    return f"{hashlib.sha256(data).hexdigest()}  {path}"\n'
    ),
    "src/pathguard/headers.py": (
        '"""Content-Disposition filename helpers (distractor module)."""\n\n'
        "from __future__ import annotations\n\n"
        "from pathlib import PurePosixPath\n\n\n"
        "def safe_download_name(path: str) -> str:\n"
        '    """Extract a basename safe for download headers."""\n'
        '    name = PurePosixPath(path.replace("\\\\", "/")).name\n'
        '    return name or "download"\n'
    ),
    "tests/test_normalize.py": (
        "from pathguard.normalize import normalize_rel_path\n\n\n"
        "def test_normalize_simple() -> None:\n"
        '    assert normalize_rel_path("src/./app.py") == "src/app.py"\n'
    ),
    "tests/test_globs.py": (
        "from pathguard.globs import matches_protected_glob\n\n\n"
        "def test_exact_match() -> None:\n"
        '    assert matches_protected_glob(".env", (".env",)) is True\n'
    ),
    "tests/test_urls_mime.py": (
        "from pathguard.mime import detect_mime_type\n"
        "from pathguard.urls import join_url_path\n\n\n"
        "def test_basic_mime_and_url() -> None:\n"
        '    assert detect_mime_type("notes.txt") == "text/plain"\n'
        '    assert join_url_path("https://api.example.com/", "v1/items") == "https://api.example.com/v1/items"\n'
    ),
    "tests/test_checksum_headers.py": (
        "import hashlib\n\n"
        "from pathguard.checksum import verify_sha256_hex\n"
        "from pathguard.headers import safe_download_name\n\n\n"
        "def test_verify_and_download_name() -> None:\n"
        '    digest = hashlib.sha256(b"abc").hexdigest()\n'
        "    assert verify_sha256_hex(b\"abc\", digest) is True\n"
        '    assert safe_download_name("dir/report.pdf") == "report.pdf"\n'
    ),
}


# ---------------------------------------------------------------------------
# Package 5: cartengine (inventory, tier pricing, promo, shipping, tax, bundles)
# ---------------------------------------------------------------------------

_CARTENGINE_FILES: dict[str, str] = {
    "pyproject.toml": _pyproject("cartengine"),
    "src/cartengine/__init__.py": (
        '"""CartEngine ecommerce pricing and fulfillment rules."""\n\n'
        "from cartengine.models import CartItem, PromoCode\n\n"
        '__all__ = ["CartItem", "PromoCode"]\n'
    ),
    "src/cartengine/errors.py": (
        '"""CartEngine domain exceptions."""\n\n'
        "class CartError(ValueError):\n"
        '    """Raised when a cart operation violates business rules."""\n'
    ),
    "src/cartengine/models.py": (
        '"""Cart line items and promotion models."""\n\n'
        "from __future__ import annotations\n\n"
        "from dataclasses import dataclass\n"
        "from decimal import Decimal\n\n\n"
        "@dataclass(frozen=True)\n"
        "class CartItem:\n"
        '    """Item placed inside a shopping cart."""\n\n'
        "    sku: str\n"
        "    quantity: int\n"
        "    unit_price: Decimal\n"
        "    weight_grams: int = 0\n"
        "    tax_exempt: bool = False\n\n\n"
        "@dataclass(frozen=True)\n"
        "class PromoCode:\n"
        '    """Promotional discount code metadata."""\n\n'
        "    code: str\n"
        "    percent_off: Decimal\n"
        "    stackable: bool = False\n"
    ),
    "src/cartengine/inventory.py": (
        '"""Stock reservation checks."""\n\n'
        "from __future__ import annotations\n\n"
        "from cartengine.errors import CartError\n\n\n"
        "def reserve_stock(available: int, reserved: int, requested: int) -> int:\n"
        '    """Reserve requested units if available - reserved >= requested; '
        'return new reserved."""\n'
        "    if available < 0 or reserved < 0 or requested <= 0:\n"
        '        raise CartError("invalid stock quantities")\n'
        "    free = available - reserved\n"
        "    if requested > free:\n"
        '        raise CartError("insufficient stock")\n'
        "    return reserved + requested\n"
    ),
    "src/cartengine/pricing.py": (
        '"""Volume tier unit pricing."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Sequence\n"
        "from decimal import Decimal\n\n"
        "from cartengine.errors import CartError\n\n\n"
        "def select_tier_price(quantity: int, tiers: Sequence[tuple[int, Decimal]]) -> Decimal:\n"
        '    """Pick the unit price for the highest (min_qty, price) tier '
        'where min_qty <= quantity."""\n'
        "    if quantity <= 0 or not tiers:\n"
        '        raise CartError("quantity must be positive and tiers non-empty")\n'
        "    eligible = [(min_q, price) for min_q, price in tiers if min_q <= quantity]\n"
        "    if not eligible:\n"
        '        raise CartError("no matching pricing tier")\n'
        "    return max(eligible, key=lambda pair: pair[0])[1]\n"
    ),
    "src/cartengine/promos.py": (
        '"""Promo code stacking rules."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Sequence\n"
        "from decimal import Decimal\n\n"
        "from cartengine.models import PromoCode\n\n\n"
        "def compute_effective_discount_percent(promos: Sequence[PromoCode]) -> Decimal:\n"
        '    """Combine stackable promos; if any non-stackable exists, take best single promo."""\n'
        "    if not promos:\n"
        '        return Decimal("0")\n'
        "    best_single = max(p.percent_off for p in promos)\n"
        "    stackable_sum = sum((p.percent_off for p in promos if p.stackable), Decimal(\"0\"))\n"
        "    combined = max(best_single, stackable_sum)\n"
        '    return min(Decimal("100"), combined)\n'
    ),
    "src/cartengine/shipping.py": (
        '"""Parcel weight and shipping band cost."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Sequence\n"
        "from decimal import Decimal\n\n"
        "from cartengine.models import CartItem\n\n\n"
        "def total_shipping_weight_grams(items: Sequence[CartItem]) -> int:\n"
        '    """Return sum of weight_grams * quantity across all cart items."""\n'
        "    return sum(item.weight_grams * item.quantity for item in items)\n\n\n"
        "def shipping_cost_for_weight(grams: int) -> Decimal:\n"
        '    """Compute flat shipping tier cost based on total grams."""\n'
        "    if grams <= 0:\n"
        '        return Decimal("0.00")\n'
        "    if grams <= 500:\n"
        '        return Decimal("5.00")\n'
        "    if grams <= 2000:\n"
        '        return Decimal("12.00")\n'
        '    return Decimal("20.00")\n'
    ),
    "src/cartengine/taxes.py": (
        '"""Tax exemption handling for carts."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Sequence\n"
        "from decimal import ROUND_HALF_UP, Decimal\n\n"
        "from cartengine.models import CartItem\n\n"
        'TWO_PLACES = Decimal("0.01")\n\n\n'
        "def compute_cart_tax(items: Sequence[CartItem], rate: Decimal) -> Decimal:\n"
        '    """Calculate tax solely on non-exempt items rounded half-up to cents."""\n'
        '    taxable = Decimal("0.00")\n'
        "    for item in items:\n"
        "        if not item.tax_exempt:\n"
        "            taxable += item.unit_price * item.quantity\n"
        "    return (taxable * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)\n"
    ),
    "src/cartengine/bundles.py": (
        '"""Bundle revenue allocation preserving total cents."""\n\n'
        "from __future__ import annotations\n\n"
        "from decimal import ROUND_DOWN, Decimal\n\n"
        "from cartengine.errors import CartError\n\n"
        'CENT = Decimal("0.01")\n\n\n'
        "def split_bundle_price(total: Decimal, parts: int) -> list[Decimal]:\n"
        '    """Split total evenly across parts, placing leftover cents on earlier shares."""\n'
        "    if parts <= 0:\n"
        '        raise CartError("parts must be positive")\n'
        "    base = (total / parts).quantize(CENT, rounding=ROUND_DOWN)\n"
        "    remainder_cents = int(((total - base * parts) * 100).to_integral_value())\n"
        "    shares: list[Decimal] = []\n"
        "    for idx in range(parts):\n"
        "        extra = CENT if idx < remainder_cents else Decimal(\"0.00\")\n"
        "        shares.append(base + extra)\n"
        "    return shares\n"
    ),
    "src/cartengine/catalog.py": (
        '"""SKU normalization utilities (distractor module)."""\n\n'
        "from __future__ import annotations\n\n\n"
        "def normalize_sku(raw_sku: str) -> str:\n"
        '    """Trim whitespace and uppercase a catalog SKU code."""\n'
        '    return raw_sku.strip().upper()\n'
    ),
    "tests/test_inventory.py": (
        "from cartengine.inventory import reserve_stock\n\n\n"
        "def test_reserve_basic() -> None:\n"
        "    assert reserve_stock(10, 2, 3) == 5\n"
    ),
    "tests/test_pricing.py": (
        "from decimal import Decimal\n\n"
        "from cartengine.pricing import select_tier_price\n\n\n"
        "def test_tier_select() -> None:\n"
        '    tiers = [(1, Decimal("10.00")), (10, Decimal("8.00"))]\n'
        '    assert select_tier_price(5, tiers) == Decimal("10.00")\n'
    ),
    "tests/test_shipping_taxes.py": (
        "from decimal import Decimal\n\n"
        "from cartengine.models import CartItem\n"
        "from cartengine.shipping import shipping_cost_for_weight\n\n\n"
        "def test_shipping_band() -> None:\n"
        '    assert shipping_cost_for_weight(400) == Decimal("5.00")\n'
        '    assert CartItem("X", 1, Decimal("1.00")).sku == "X"\n'
    ),
    "tests/test_bundles_catalog.py": (
        "from decimal import Decimal\n\n"
        "from cartengine.bundles import split_bundle_price\n"
        "from cartengine.catalog import normalize_sku\n\n\n"
        "def test_even_bundle_and_sku() -> None:\n"
        '    assert split_bundle_price(Decimal("9.00"), 3) == [\n'
        '        Decimal("3.00"), Decimal("3.00"), Decimal("3.00")\n'
        "    ]\n"
        '    assert normalize_sku(" ab-12 ") == "AB-12"\n'
    ),
}


# ---------------------------------------------------------------------------
# Package 6: statdesk (rolling avg, percentile, outlier, histogram, mean, streak)
# ---------------------------------------------------------------------------

_STATDESK_FILES: dict[str, str] = {
    "pyproject.toml": _pyproject("statdesk"),
    "src/statdesk/__init__.py": (
        '"""StatDesk lightweight numeric analytics helpers."""\n\n'
        "from statdesk.averages import weighted_mean\n\n"
        '__all__ = ["weighted_mean"]\n'
    ),
    "src/statdesk/errors.py": (
        '"""Analytics validation errors."""\n\n'
        "class MetricError(ValueError):\n"
        '    """Raised when input series violate statistical preconditions."""\n'
    ),
    "src/statdesk/averages.py": (
        '"""Rolling and weighted average computations."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Sequence\n\n"
        "from statdesk.errors import MetricError\n\n\n"
        "def rolling_average(values: Sequence[float], window: int) -> list[float]:\n"
        '    """Compute trailing simple moving averages of exact window size."""\n'
        "    if window <= 0:\n"
        '        raise MetricError("window must be positive")\n'
        "    if window > len(values):\n"
        "        return []\n"
        "    result: list[float] = []\n"
        "    for idx in range(window, len(values) + 1):\n"
        "        slice_vals = values[idx - window : idx]\n"
        "        result.append(sum(slice_vals) / window)\n"
        "    return result\n\n\n"
        "def weighted_mean(values: Sequence[float], weights: Sequence[float]) -> float:\n"
        '    """Compute weighted arithmetic mean; require matching lengths '
        'and positive weight sum."""\n'
        "    if not values or len(values) != len(weights):\n"
        '        raise MetricError("values and weights must be non-empty and equal length")\n'
        "    total_weight = sum(weights)\n"
        "    if total_weight <= 0:\n"
        '        raise MetricError("total weight must be positive")\n'
        "    return sum(v * w for v, w in zip(values, weights, strict=True)) / total_weight\n"
    ),
    "src/statdesk/percentiles.py": (
        '"""Linear-interpolation percentile calculator."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Sequence\n\n"
        "from statdesk.errors import MetricError\n\n\n"
        "def compute_percentile(values: Sequence[float], p: float) -> float:\n"
        '    """Compute percentile p in [0, 100] via linear interpolation."""\n'
        "    if not values:\n"
        '        raise MetricError("values must not be empty")\n'
        "    if p < 0 or p > 100:\n"
        '        raise MetricError("percentile p must be in [0, 100]")\n'
        "    ordered = sorted(values)\n"
        "    if len(ordered) == 1:\n"
        "        return float(ordered[0])\n"
        "    rank = (p / 100.0) * (len(ordered) - 1)\n"
        "    lo = int(rank)\n"
        "    hi = min(lo + 1, len(ordered) - 1)\n"
        "    frac = rank - lo\n"
        "    return float(ordered[lo] + frac * (ordered[hi] - ordered[lo]))\n"
    ),
    "src/statdesk/outliers.py": (
        '"""Z-score outlier detection helpers."""\n\n'
        "from __future__ import annotations\n\n"
        "import math\n"
        "from collections.abc import Sequence\n\n\n"
        "def detect_zscore_outliers(values: Sequence[float], "
        "threshold: float = 2.0) -> list[int]:\n"
        '    """Return indices whose population z-score strictly exceeds threshold."""\n'
        "    if len(values) < 2:\n"
        "        return []\n"
        "    mean = sum(values) / len(values)\n"
        "    variance = sum((v - mean) ** 2 for v in values) / len(values)\n"
        "    stddev = math.sqrt(variance)\n"
        "    if stddev == 0.0:\n"
        "        return []\n"
        "    return [idx for idx, val in enumerate(values) "
        "if abs(val - mean) / stddev > threshold]\n"
    ),
    "src/statdesk/histogram.py": (
        '"""Equal-width histogram binning."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Sequence\n\n"
        "from statdesk.errors import MetricError\n\n\n"
        "def build_histogram(values: Sequence[float], bins: int) -> list[int]:\n"
        '    """Bucket values into `bins` equal-width bins, placing max value in the last bin."""\n'
        "    if bins <= 0:\n"
        '        raise MetricError("bins must be positive")\n'
        "    if not values:\n"
        "        return [0] * bins\n"
        "    lo = min(values)\n"
        "    hi = max(values)\n"
        "    counts = [0] * bins\n"
        "    if lo == hi:\n"
        "        counts[0] = len(values)\n"
        "        return counts\n"
        "    span = hi - lo\n"
        "    for val in values:\n"
        "        idx = int(((val - lo) / span) * bins)\n"
        "        if idx >= bins:\n"
        "            idx = bins - 1\n"
        "        counts[idx] += 1\n"
        "    return counts\n"
    ),
    "src/statdesk/streaks.py": (
        '"""Consecutive success streak calculations."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Sequence\n\n\n"
        "def longest_passing_streak(flags: Sequence[bool]) -> int:\n"
        '    """Return the length of the longest consecutive run of True values."""\n'
        "    best = 0\n"
        "    current = 0\n"
        "    for flag in flags:\n"
        "        if flag:\n"
        "            current += 1\n"
        "            if current > best:\n"
        "                best = current\n"
        "        else:\n"
        "            current = 0\n"
        "    return best\n"
    ),
    "src/statdesk/ratios.py": (
        '"""Rate and ratio helpers (distractor module)."""\n\n'
        "from __future__ import annotations\n\n\n"
        "def safe_ratio(numerator: float, denominator: float, default: float = 0.0) -> float:\n"
        '    """Divide numerator by denominator, returning default when denominator is zero."""\n'
        "    if denominator == 0:\n"
        "        return default\n"
        "    return numerator / denominator\n"
    ),
    "src/statdesk/summary.py": (
        '"""Summary formatting helpers (distractor module)."""\n\n'
        "from __future__ import annotations\n\n"
        "from collections.abc import Sequence\n\n\n"
        "def range_spread(values: Sequence[float]) -> float:\n"
        '    """Return max - min for non-empty sequences, else 0.0."""\n'
        "    if not values:\n"
        "        return 0.0\n"
        "    return float(max(values) - min(values))\n"
    ),
    "tests/test_averages.py": (
        "from statdesk.averages import rolling_average\n\n\n"
        "def test_rolling_single() -> None:\n"
        "    assert rolling_average([10.0, 20.0], 2) == [15.0]\n"
    ),
    "tests/test_percentiles.py": (
        "from statdesk.percentiles import compute_percentile\n\n\n"
        "def test_median_odd() -> None:\n"
        "    assert compute_percentile([5.0, 1.0, 3.0], 50.0) == 3.0\n"
    ),
    "tests/test_outliers_histogram.py": (
        "from statdesk.outliers import detect_zscore_outliers\n"
        "from statdesk.ratios import safe_ratio\n\n\n"
        "def test_constant_series_no_outliers() -> None:\n"
        "    assert detect_zscore_outliers([4.0, 4.0, 4.0]) == []\n"
        "    assert safe_ratio(1.0, 0.0) == 0.0\n"
    ),
    "tests/test_streaks_summary.py": (
        "from statdesk.streaks import longest_passing_streak\n"
        "from statdesk.summary import range_spread\n\n\n"
        "def test_empty_streak_and_spread() -> None:\n"
        "    assert longest_passing_streak([]) == 0\n"
        "    assert range_spread([2.0, 7.0]) == 5.0\n"
    ),
}


_PACKAGES: dict[str, CuratedPackageSpec] = {
    "ledgerflow": CuratedPackageSpec(
        name="ledgerflow",
        repo_slug="repomedic-evals/ledgerflow",
        clean_files=_LEDGERFLOW_FILES,
        pass_to_pass_tests=(
            "tests/test_totals.py",
            "tests/test_discounts.py",
            "tests/test_refunds.py",
            "tests/test_aging_and_currency.py",
        ),
    ),
    "cronpulse": CuratedPackageSpec(
        name="cronpulse",
        repo_slug="repomedic-evals/cronpulse",
        clean_files=_CRONPULSE_FILES,
        pass_to_pass_tests=(
            "tests/test_parser.py",
            "tests/test_backoff.py",
            "tests/test_windows.py",
            "tests/test_tz_and_clamp.py",
        ),
    ),
    "textkit": CuratedPackageSpec(
        name="textkit",
        repo_slug="repomedic-evals/textkit",
        clean_files=_TEXTKIT_FILES,
        pass_to_pass_tests=(
            "tests/test_slugs.py",
            "tests/test_truncate.py",
            "tests/test_templates_csv.py",
            "tests/test_markdown_tokens.py",
        ),
    ),
    "pathguard": CuratedPackageSpec(
        name="pathguard",
        repo_slug="repomedic-evals/pathguard",
        clean_files=_PATHGUARD_FILES,
        pass_to_pass_tests=(
            "tests/test_normalize.py",
            "tests/test_globs.py",
            "tests/test_urls_mime.py",
            "tests/test_checksum_headers.py",
        ),
    ),
    "cartengine": CuratedPackageSpec(
        name="cartengine",
        repo_slug="repomedic-evals/cartengine",
        clean_files=_CARTENGINE_FILES,
        pass_to_pass_tests=(
            "tests/test_inventory.py",
            "tests/test_pricing.py",
            "tests/test_shipping_taxes.py",
            "tests/test_bundles_catalog.py",
        ),
    ),
    "statdesk": CuratedPackageSpec(
        name="statdesk",
        repo_slug="repomedic-evals/statdesk",
        clean_files=_STATDESK_FILES,
        pass_to_pass_tests=(
            "tests/test_averages.py",
            "tests/test_percentiles.py",
            "tests/test_outliers_histogram.py",
            "tests/test_streaks_summary.py",
        ),
    ),
}


# ---------------------------------------------------------------------------
# 36 Curated Bug Specs (6 bugs per package)
# ---------------------------------------------------------------------------

CURATED_BUG_SPECS: tuple[CuratedBugSpec, ...] = (
    # --- ledgerflow (6) ---
    CuratedBugSpec(
        case_id="ledgerflow-tax-exempt-items",
        package_name="ledgerflow",
        issue_number=101,
        issue_title="Sales tax is incorrectly charged on non-taxable invoice lines",
        issue_body=(
            "Invoices containing a mix of taxable goods and exempt services return "
            "an inflated tax figure. For example, a $100 taxable line plus a $50 "
            "exempt line at 10% tax produces $15.00 instead of $10.00."
        ),
        category="logic",
        target_file="src/ledgerflow/totals.py",
        ground_truth_symbols=("compute_tax_amount",),
        buggy_snippet=(
            "        if True:\n            taxable_base += item.unit_price * item.quantity\n"
        ),
        fixed_snippet=(
            "        if item.taxable:\n"
            "            taxable_base += item.unit_price * item.quantity\n"
        ),
        repro_test_filename="tests/test_repro_tax_exempt.py",
        repro_test_content=(
            "from datetime import date\nfrom decimal import Decimal\n"
            "from ledgerflow.models import Invoice, LineItem\n"
            "from ledgerflow.totals import compute_tax_amount\n\n\n"
            "def test_exempt_lines_excluded_from_tax() -> None:\n"
            "    inv = Invoice(\n"
            '        "inv-tax",\n'
            '        (LineItem("GOOD", 1, Decimal("100.00"), taxable=True),\n'
            '         LineItem("SVC", 1, Decimal("50.00"), taxable=False)),\n'
            "        date(2026, 2, 1),\n"
            "    )\n"
            '    assert compute_tax_amount(inv, Decimal("0.10")) == Decimal("10.00")\n'
        ),
    ),
    CuratedBugSpec(
        case_id="ledgerflow-discount-divisor",
        package_name="ledgerflow",
        issue_number=102,
        issue_title="Percentage discount returns a value 100x too large",
        issue_body=(
            "When customers apply a 20% promo discount to a $100 balance, billing "
            "shows $8000.00 instead of $80.00. It looks like the percentage factor "
            "is being applied without converting from percent to ratio."
        ),
        category="arithmetic",
        target_file="src/ledgerflow/discounts.py",
        ground_truth_symbols=("apply_percentage_discount",),
        buggy_snippet='    discounted = amount * (Decimal("100") - percent)\n',
        fixed_snippet='    discounted = amount * (Decimal("100") - percent) / Decimal("100")\n',
        repro_test_filename="tests/test_repro_pct_discount.py",
        repro_test_content=(
            "from decimal import Decimal\n"
            "from ledgerflow.discounts import apply_percentage_discount\n\n\n"
            "def test_twenty_percent_discount() -> None:\n"
            '    assert apply_percentage_discount(Decimal("100.00"), '
            'Decimal("20")) == Decimal("80.00")\n'
        ),
    ),
    CuratedBugSpec(
        case_id="ledgerflow-refund-exact-balance",
        package_name="ledgerflow",
        issue_number=103,
        issue_title="Full remaining refund request is rejected as exceeding balance",
        issue_body=(
            "A customer paid $100 and already received a $40 partial refund. Trying "
            "to refund the exact remaining $60 returns False instead of allowing "
            "the full balance to be refunded."
        ),
        category="boundary",
        target_file="src/ledgerflow/refunds.py",
        ground_truth_symbols=("validate_refund_amount",),
        buggy_snippet="    return request < remaining\n",
        fixed_snippet="    return request <= remaining\n",
        repro_test_filename="tests/test_repro_refund_exact.py",
        repro_test_content=(
            "from decimal import Decimal\n"
            "from ledgerflow.refunds import validate_refund_amount\n\n\n"
            "def test_exact_remaining_refund_allowed() -> None:\n"
            '    assert validate_refund_amount(Decimal("100.00"), '
            'Decimal("40.00"), Decimal("60.00")) is True\n'
        ),
    ),
    CuratedBugSpec(
        case_id="ledgerflow-currency-inverted-fx",
        package_name="ledgerflow",
        issue_number=104,
        issue_title="Cross-currency conversion multiplies by target FX rate instead of dividing",
        issue_body=(
            "Converting EUR to GBP using USD-base rates yields wrong totals. "
            "With rates EUR=1.20 USD and GBP=1.50 USD, converting 100 EUR should "
            "yield 80.00 GBP, but the billing service outputs 180.00 GBP."
        ),
        category="arithmetic",
        target_file="src/ledgerflow/currency.py",
        ground_truth_symbols=("convert_currency",),
        buggy_snippet="    converted = usd_value * rates_to_usd[dst]\n",
        fixed_snippet="    converted = usd_value / rates_to_usd[dst]\n",
        repro_test_filename="tests/test_repro_fx_conversion.py",
        repro_test_content=(
            "from decimal import Decimal\n"
            "from ledgerflow.currency import convert_currency\n\n\n"
            "def test_eur_to_gbp_via_usd() -> None:\n"
            '    rates = {"USD": Decimal("1.00"), "EUR": Decimal("1.20"), "GBP": Decimal("1.50")}\n'
            '    assert convert_currency(Decimal("100.00"), "EUR", "GBP", rates) '
            '== Decimal("80.00")\n'
        ),
    ),
    CuratedBugSpec(
        case_id="ledgerflow-aging-due-today",
        package_name="ledgerflow",
        issue_number=105,
        issue_title="Invoices due today are bucketed as 1-30 days overdue",
        issue_body=(
            "On the exact due date (`days_overdue == 0`), AR aging reports list "
            "the invoice in the `1-30` late bucket instead of `current`. Customers "
            "are prematurely receiving overdue reminders."
        ),
        category="boundary",
        target_file="src/ledgerflow/aging.py",
        ground_truth_symbols=("classify_aging_bucket",),
        buggy_snippet="    if days_overdue < 0:\n",
        fixed_snippet="    if days_overdue <= 0:\n",
        repro_test_filename="tests/test_repro_aging_due_today.py",
        repro_test_content=(
            "from datetime import date\n"
            "from ledgerflow.aging import classify_aging_bucket\n\n\n"
            "def test_due_today_is_current() -> None:\n"
            '    assert classify_aging_bucket(date(2026, 3, 15), date(2026, 3, 15)) == "current"\n'
        ),
    ),
    CuratedBugSpec(
        case_id="ledgerflow-subtotal-missing-qty",
        package_name="ledgerflow",
        issue_number=106,
        issue_title="Line items with quantity > 1 only contribute a single unit to subtotal",
        issue_body=(
            "An invoice with 3 units at $12.50 reports a subtotal of $12.50 rather "
            "than $37.50. Single-quantity tests missed it because multiplying by 1 "
            "masked the missing quantity factor."
        ),
        category="logic",
        target_file="src/ledgerflow/totals.py",
        ground_truth_symbols=("compute_subtotal",),
        buggy_snippet="        total += item.unit_price\n",
        fixed_snippet="        total += item.unit_price * item.quantity\n",
        repro_test_filename="tests/test_repro_subtotal_qty.py",
        repro_test_content=(
            "from datetime import date\nfrom decimal import Decimal\n"
            "from ledgerflow.models import Invoice, LineItem\n"
            "from ledgerflow.totals import compute_subtotal\n\n\n"
            "def test_subtotal_respects_quantity() -> None:\n"
            '    inv = Invoice("i2", (LineItem("X", 3, Decimal("12.50")),), date(2026, 1, 1))\n'
            '    assert compute_subtotal(inv) == Decimal("37.50")\n'
        ),
    ),
    # --- cronpulse (6) ---
    CuratedBugSpec(
        case_id="cronpulse-step-range-exclusive",
        package_name="cronpulse",
        issue_number=201,
        issue_title="Cron range expansion drops the upper bound minute",
        issue_body=(
            "Scheduling a job with `0-30/10` produces `[0, 10, 20]` and silently "
            "skips the 30-minute mark. Cron ranges are expected to be inclusive "
            "on both ends."
        ),
        category="off_by_one",
        target_file="src/cronpulse/parser.py",
        ground_truth_symbols=("parse_step_range",),
        buggy_snippet="    return list(range(lo, hi, step))\n",
        fixed_snippet="    return list(range(lo, hi + 1, step))\n",
        repro_test_filename="tests/test_repro_step_inclusive.py",
        repro_test_content=(
            "from cronpulse.parser import parse_step_range\n\n\n"
            "def test_inclusive_upper_bound() -> None:\n"
            '    assert parse_step_range("0-30/10", 0, 59) == [0, 10, 20, 30]\n'
        ),
    ),
    CuratedBugSpec(
        case_id="cronpulse-backoff-exponent",
        package_name="cronpulse",
        issue_number=202,
        issue_title="First retry already sleeps for double the configured base delay",
        issue_body=(
            "With `base_seconds=2.0` and `max_seconds=30.0`, attempt #1 sleeps "
            "4.0s instead of 2.0s and attempt #2 sleeps 8.0s instead of 4.0s. "
            "Retries are shifted up by one power of two."
        ),
        category="off_by_one",
        target_file="src/cronpulse/backoff.py",
        ground_truth_symbols=("compute_backoff_delay",),
        buggy_snippet="    raw = policy.base_seconds * (2 ** attempt)\n",
        fixed_snippet="    raw = policy.base_seconds * (2 ** (attempt - 1))\n",
        repro_test_filename="tests/test_repro_backoff_exp.py",
        repro_test_content=(
            "from cronpulse.backoff import compute_backoff_delay\n"
            "from cronpulse.models import RetryPolicy\n\n\n"
            "def test_first_attempt_uses_base_delay() -> None:\n"
            "    policy = RetryPolicy(base_seconds=2.0, max_seconds=30.0)\n"
            "    assert compute_backoff_delay(1, policy) == 2.0\n"
            "    assert compute_backoff_delay(2, policy) == 4.0\n"
        ),
    ),
    CuratedBugSpec(
        case_id="cronpulse-jitter-unbounded-negative",
        package_name="cronpulse",
        issue_number=203,
        issue_title="Bounded jitter can produce negative sleep durations at high factors",
        issue_body=(
            "When `unit_sample` is near 0.0 and `factor` is 1.0, jittered retry "
            "delays return values below zero or fail to subtract symmetrically. "
            "Wait: at `unit_sample=0.0, factor=0.5, delay=10.0`, we expect `5.0` "
            "but currently receive `0.0` because the offset drops `2.0 *` scaling."
        ),
        category="arithmetic",
        target_file="src/cronpulse/jitter.py",
        ground_truth_symbols=("apply_bounded_jitter",),
        buggy_snippet="    offset = (unit_sample - 1.0) * factor * delay\n",
        fixed_snippet="    offset = (2.0 * unit_sample - 1.0) * factor * delay\n",
        repro_test_filename="tests/test_repro_jitter_range.py",
        repro_test_content=(
            "from cronpulse.jitter import apply_bounded_jitter\n\n\n"
            "def test_jitter_midpoint_is_neutral() -> None:\n"
            "    assert apply_bounded_jitter(10.0, 0.5, 0.5) == 10.0\n"
            "    assert apply_bounded_jitter(10.0, 0.5, 1.0) == 15.0\n"
        ),
    ),
    CuratedBugSpec(
        case_id="cronpulse-adjacent-windows-overlap",
        package_name="cronpulse",
        issue_number=204,
        issue_title="Back-to-back scheduled job windows are flagged as overlapping",
        issue_body=(
            "Two consecutive half-open runs `[10:00, 10:05)` and `[10:05, 10:10)` "
            "share only a boundary instant, yet the overlap checker treats them "
            "as colliding and blocks dispatch of the second job."
        ),
        category="boundary",
        target_file="src/cronpulse/windows.py",
        ground_truth_symbols=("windows_overlap",),
        buggy_snippet="    return first.start <= second.end and second.start <= first.end\n",
        fixed_snippet="    return first.start < second.end and second.start < first.end\n",
        repro_test_filename="tests/test_repro_adjacent_windows.py",
        repro_test_content=(
            "from datetime import UTC, datetime\n"
            "from cronpulse.models import JobWindow\n"
            "from cronpulse.windows import windows_overlap\n\n\n"
            "def test_touching_windows_do_not_overlap() -> None:\n"
            "    a = JobWindow(datetime(2026, 1, 1, 10, 0, tzinfo=UTC), "
            "datetime(2026, 1, 1, 10, 5, tzinfo=UTC))\n"
            "    b = JobWindow(datetime(2026, 1, 1, 10, 5, tzinfo=UTC), "
            "datetime(2026, 1, 1, 10, 10, tzinfo=UTC))\n"
            "    assert windows_overlap(a, b) is False\n"
        ),
    ),
    CuratedBugSpec(
        case_id="cronpulse-clamp-ignores-maximum",
        package_name="cronpulse",
        issue_number=205,
        issue_title="Polling interval clamping enforces minimum but never caps at maximum",
        issue_body=(
            "Passing an interval of 999 seconds with bounds `[10, 60]` returns "
            "999 instead of 60, causing worker health polls to stall well past "
            "the configured ceiling."
        ),
        category="logic",
        target_file="src/cronpulse/clamp.py",
        ground_truth_symbols=("clamp_interval_seconds",),
        buggy_snippet="    if value > maximum:\n        return value\n",
        fixed_snippet="    if value > maximum:\n        return maximum\n",
        repro_test_filename="tests/test_repro_clamp_max.py",
        repro_test_content=(
            "from cronpulse.clamp import clamp_interval_seconds\n\n\n"
            "def test_clamp_caps_at_maximum() -> None:\n"
            "    assert clamp_interval_seconds(999, 10, 60) == 60\n"
        ),
    ),
    CuratedBugSpec(
        case_id="cronpulse-tz-offset-sign",
        package_name="cronpulse",
        issue_number=206,
        issue_title="Fixed timezone offset conversion shifts timestamps in the wrong direction",
        issue_body=(
            "Converting `2026-01-01T12:00:00Z` to UTC+02:00 (`offset_minutes=120`) "
            "produces `10:00+02:00` / wrong offset sign `-02:00` instead of "
            "`14:00+02:00`."
        ),
        category="logic",
        target_file="src/cronpulse/tz.py",
        ground_truth_symbols=("shift_to_utc_offset",),
        buggy_snippet="    target_tz = timezone(timedelta(minutes=-offset_minutes))\n",
        fixed_snippet="    target_tz = timezone(timedelta(minutes=offset_minutes))\n",
        repro_test_filename="tests/test_repro_tz_sign.py",
        repro_test_content=(
            "from datetime import UTC, datetime\n"
            "from cronpulse.tz import shift_to_utc_offset\n\n\n"
            "def test_positive_offset_moves_hour_forward() -> None:\n"
            "    shifted = shift_to_utc_offset(datetime(2026, 1, 1, 12, 0, tzinfo=UTC), 120)\n"
            "    assert shifted.hour == 14\n"
        ),
    ),
    # --- textkit (6) ---
    CuratedBugSpec(
        case_id="textkit-slug-keeps-trailing-hyphen",
        package_name="textkit",
        issue_number=301,
        issue_title="Generated URL slugs keep leading and trailing hyphens from punctuation",
        issue_body=(
            'Titles ending in punctuation like `"Hello World!"` produce '
            '`"hello-world-"` instead of `"hello-world"`.'
        ),
        category="string",
        target_file="src/textkit/slugs.py",
        ground_truth_symbols=("slugify_title",),
        buggy_snippet="    return collapsed\n",
        fixed_snippet='    return collapsed.strip("-")\n',
        repro_test_filename="tests/test_repro_slug_trim.py",
        repro_test_content=(
            "from textkit.slugs import slugify_title\n\n\n"
            "def test_slug_trims_outer_hyphens() -> None:\n"
            '    assert slugify_title("  Hello World!  ") == "hello-world"\n'
        ),
    ),
    CuratedBugSpec(
        case_id="textkit-truncate-exceeds-limit",
        package_name="textkit",
        issue_number=302,
        issue_title="Truncated preview text exceeds max_chars by the length of the ellipsis",
        issue_body=(
            'Truncating `"alpha beta gamma"` with `max_chars=12` and default '
            '`"..."` returns a string longer than 12 characters because the '
            "ellipsis width is not subtracted from the budget."
        ),
        category="off_by_one",
        target_file="src/textkit/truncate.py",
        ground_truth_symbols=("truncate_words",),
        buggy_snippet="    budget = max_chars\n",
        fixed_snippet="    budget = max_chars - len(ellipsis)\n",
        repro_test_filename="tests/test_repro_truncate_len.py",
        repro_test_content=(
            "from textkit.truncate import truncate_words\n\n\n"
            "def test_truncated_length_respects_max_chars() -> None:\n"
            '    out = truncate_words("alpha beta gamma", 12)\n'
            "    assert len(out) <= 12\n"
            '    assert out.endswith("...")\n'
        ),
    ),
    CuratedBugSpec(
        case_id="textkit-template-missing-key-silent",
        package_name="textkit",
        issue_number=303,
        issue_title="Missing template variables silently render empty strings instead of raising",
        issue_body=(
            "When a notification template references `{{username}}` but the context "
            "omits it, rendering silently emits an empty slot instead of raising "
            "`TextFormatError`."
        ),
        category="error_handling",
        target_file="src/textkit/templates.py",
        ground_truth_symbols=("render_template",),
        buggy_snippet='        if key not in context:\n            return ""\n',
        fixed_snippet=(
            "        if key not in context:\n"
            '            raise TextFormatError(f"missing template variable: {key}")\n'
        ),
        repro_test_filename="tests/test_repro_template_missing.py",
        repro_test_content=(
            "import pytest\n"
            "from textkit.errors import TextFormatError\n"
            "from textkit.templates import render_template\n\n\n"
            "def test_missing_key_raises() -> None:\n"
            "    with pytest.raises(TextFormatError):\n"
            '        render_template("hello {{username}}", {})\n'
        ),
    ),
    CuratedBugSpec(
        case_id="textkit-csv-inner-quote-escape",
        package_name="textkit",
        issue_number=304,
        issue_title="CSV cells containing double quotes are wrapped without doubling quotes",
        issue_body=(
            'Exporting `["say \\"hi\\"", "ok"]` emits invalid CSV '
            '`"say "hi"",ok` rather than RFC-4180 compliant `"say ""hi""",ok`.'
        ),
        category="escaping",
        target_file="src/textkit/csv_rows.py",
        ground_truth_symbols=("format_csv_row",),
        buggy_snippet="            escaped = text\n",
        fixed_snippet='            escaped = text.replace(\'"\', \'""\')\n',
        repro_test_filename="tests/test_repro_csv_quotes.py",
        repro_test_content=(
            "from textkit.csv_rows import format_csv_row\n\n\n"
            "def test_doubles_embedded_quotes() -> None:\n"
            '    assert format_csv_row([\'say "hi"\', "ok"]) == \'"say ""hi""",ok\'\n'
        ),
    ),
    CuratedBugSpec(
        case_id="textkit-markdown-code-fence-heading",
        package_name="textkit",
        issue_number=305,
        issue_title="Comment lines inside fenced code blocks are extracted as Markdown headings",
        issue_body=(
            "When extracting a table of contents from documentation containing "
            "Python code fences, `# a comment` lines inside triple backticks "
            "show up as level-1 headings."
        ),
        category="parsing",
        target_file="src/textkit/markdown.py",
        ground_truth_symbols=("extract_headings",),
        buggy_snippet="        if in_fence:\n            pass\n",
        fixed_snippet="        if in_fence:\n            continue\n",
        repro_test_filename="tests/test_repro_md_fence.py",
        repro_test_content=(
            "from textkit.markdown import extract_headings\n\n\n"
            "def test_ignores_comments_in_code_fence() -> None:\n"
            '    doc = "# Real\\n```python\\n# not a heading\\n```\\n## Second"\n'
            '    assert extract_headings(doc) == [(1, "Real"), (2, "Second")]\n'
        ),
    ),
    CuratedBugSpec(
        case_id="textkit-tokenizer-duplicates",
        package_name="textkit",
        issue_number=306,
        issue_title="Search tokenizer keeps duplicate terms despite docstring contract",
        issue_body=(
            'Tokenizing `"cache invalidation cache"` returns '
            '`["cache", "invalidation", "cache"]` instead of deduplicating '
            "repeated words while keeping first-seen order."
        ),
        category="logic",
        target_file="src/textkit/tokenizer.py",
        ground_truth_symbols=("tokenize_search_terms",),
        buggy_snippet="        if tok in _STOPWORDS:\n",
        fixed_snippet="        if tok in _STOPWORDS or tok in seen:\n",
        repro_test_filename="tests/test_repro_tok_dedup.py",
        repro_test_content=(
            "from textkit.tokenizer import tokenize_search_terms\n\n\n"
            "def test_deduplicates_preserving_order() -> None:\n"
            '    assert tokenize_search_terms("cache invalidation cache") == [\n'
            '        "cache", "invalidation"\n'
            "    ]\n"
        ),
    ),
    # --- pathguard (6) ---
    CuratedBugSpec(
        case_id="pathguard-reject-parent-escape",
        package_name="pathguard",
        issue_number=401,
        issue_title="Relative path normalizer allows ../ traversal escapes",
        issue_body=(
            'Calling the normalizer with `"../etc/passwd"` returns '
            '`"../etc/passwd"` instead of raising `PathGuardError`. Only bare '
            '`".."` is currently blocked.'
        ),
        category="security",
        target_file="src/pathguard/normalize.py",
        ground_truth_symbols=("normalize_rel_path",),
        buggy_snippet='    if norm in ("..", "."):\n',
        fixed_snippet='    if norm in ("..", ".") or norm.startswith("../"):\n',
        repro_test_filename="tests/test_repro_path_escape.py",
        repro_test_content=(
            "import pytest\n"
            "from pathguard.errors import PathGuardError\n"
            "from pathguard.normalize import normalize_rel_path\n\n\n"
            "def test_blocks_parent_traversal() -> None:\n"
            "    with pytest.raises(PathGuardError):\n"
            '        normalize_rel_path("../etc/passwd")\n'
        ),
    ),
    CuratedBugSpec(
        case_id="pathguard-glob-case-sensitive",
        package_name="pathguard",
        issue_number=402,
        issue_title="Protected glob check misses uppercase filenames on case-insensitive rules",
        issue_body=(
            'A rule for `".github/workflows/"` fails to match '
            '`".GitHub/Workflows/CI.yml"` because the candidate path is not '
            "lowercased before comparison."
        ),
        category="security",
        target_file="src/pathguard/globs.py",
        ground_truth_symbols=("matches_protected_glob",),
        buggy_snippet='    norm = path.replace("\\\\", "/").lstrip("./")\n',
        fixed_snippet='    norm = path.replace("\\\\", "/").lstrip("./").lower()\n',
        repro_test_filename="tests/test_repro_glob_case.py",
        repro_test_content=(
            "from pathguard.globs import matches_protected_glob\n\n\n"
            "def test_glob_case_insensitive() -> None:\n"
            '    assert matches_protected_glob(".GitHub/Workflows/CI.yml", '
            '(".github/workflows/",)) is True\n'
        ),
    ),
    CuratedBugSpec(
        case_id="pathguard-query-drops-empty-values",
        package_name="pathguard",
        issue_number=403,
        issue_title="Query parser silently drops keys with empty or bare flag values",
        issue_body=(
            'Parsing `"debug&mode="` returns `{}` because entries without a '
            "non-empty value are skipped. Both keys should remain present with "
            '`[""]`.'
        ),
        category="parsing",
        target_file="src/pathguard/querystring.py",
        ground_truth_symbols=("parse_query_params",),
        buggy_snippet="        if not sep or not val:\n            continue\n",
        fixed_snippet="        if not pair:\n            continue\n",
        repro_test_filename="tests/test_repro_query_empty.py",
        repro_test_content=(
            "from pathguard.querystring import parse_query_params\n\n\n"
            "def test_preserves_empty_and_flag_params() -> None:\n"
            '    assert parse_query_params("debug&mode=") == {"debug": [""], "mode": [""]}\n'
        ),
    ),
    CuratedBugSpec(
        case_id="pathguard-mime-tar-gz",
        package_name="pathguard",
        issue_number=404,
        issue_title="Compound .tar.gz archives fall back to application/octet-stream",
        issue_body=(
            'MIME detection returns `"application/octet-stream"` for '
            '`"bundle.tar.gz"` instead of `"application/gzip"` because only the '
            "final `.gz` suffix is inspected."
        ),
        category="parsing",
        target_file="src/pathguard/mime.py",
        ground_truth_symbols=("detect_mime_type",),
        buggy_snippet='    if lower.endswith(".tgz"):\n',
        fixed_snippet='    if lower.endswith(".tar.gz"):\n',
        repro_test_filename="tests/test_repro_mime_targz.py",
        repro_test_content=(
            "from pathguard.mime import detect_mime_type\n\n\n"
            "def test_tar_gz_mime() -> None:\n"
            '    assert detect_mime_type("bundle.tar.gz") == "application/gzip"\n'
        ),
    ),
    CuratedBugSpec(
        case_id="pathguard-url-double-slash",
        package_name="pathguard",
        issue_number=405,
        issue_title="URL path joining leaves double slashes when segment starts with /",
        issue_body=(
            'Joining `"https://api.example.com/"` with `"/v1/runs"` produces '
            '`"https://api.example.com//v1/runs"` instead of a single slash.'
        ),
        category="string",
        target_file="src/pathguard/urls.py",
        ground_truth_symbols=("join_url_path",),
        buggy_snippet="    clean_seg = segment.strip()\n",
        fixed_snippet='    clean_seg = segment.strip().lstrip("/")\n',
        repro_test_filename="tests/test_repro_url_slash.py",
        repro_test_content=(
            "from pathguard.urls import join_url_path\n\n\n"
            "def test_leading_slash_collapsed() -> None:\n"
            '    assert join_url_path("https://api.example.com/", "/v1/runs") == "https://api.example.com/v1/runs"\n'
        ),
    ),
    CuratedBugSpec(
        case_id="pathguard-checksum-uppercase",
        package_name="pathguard",
        issue_number=406,
        issue_title="SHA-256 verification fails on valid uppercase hex digests",
        issue_body=(
            "Manifest files generated by external tools emit uppercase SHA-256 "
            "digests, which fail verification even though the bytes match."
        ),
        category="logic",
        target_file="src/pathguard/checksum.py",
        ground_truth_symbols=("verify_sha256_hex",),
        buggy_snippet="    return hmac.compare_digest(actual, expected_hex.strip())\n",
        fixed_snippet="    return hmac.compare_digest(actual, expected_hex.strip().lower())\n",
        repro_test_filename="tests/test_repro_checksum_upper.py",
        repro_test_content=(
            "import hashlib\n"
            "from pathguard.checksum import verify_sha256_hex\n\n\n"
            "def test_uppercase_digest_accepted() -> None:\n"
            '    expected = hashlib.sha256(b"payload").hexdigest().upper()\n'
            '    assert verify_sha256_hex(b"payload", expected) is True\n'
        ),
    ),
    # --- cartengine (6) ---
    CuratedBugSpec(
        case_id="cartengine-reserve-ignores-reserved",
        package_name="cartengine",
        issue_number=501,
        issue_title="Stock reservation allows overselling already-reserved inventory",
        issue_body=(
            "With 10 units in stock and 7 already reserved, requesting 5 more "
            "succeeds and pushes reserved stock to 12. Only unreserved units "
            "should be allocatable."
        ),
        category="logic",
        target_file="src/cartengine/inventory.py",
        ground_truth_symbols=("reserve_stock",),
        buggy_snippet="    free = available\n",
        fixed_snippet="    free = available - reserved\n",
        repro_test_filename="tests/test_repro_oversell.py",
        repro_test_content=(
            "import pytest\n"
            "from cartengine.errors import CartError\n"
            "from cartengine.inventory import reserve_stock\n\n\n"
            "def test_cannot_oversell_reserved_stock() -> None:\n"
            "    with pytest.raises(CartError):\n"
            "        reserve_stock(10, 7, 5)\n"
        ),
    ),
    CuratedBugSpec(
        case_id="cartengine-tier-selects-lowest",
        package_name="cartengine",
        issue_number=502,
        issue_title=(
            "Bulk orders receive the entry-tier price instead of "
            "the highest qualifying tier"
        ),
        issue_body=(
            "Ordering 12 units with tiers `[(1, 10.00), (10, 8.00)]` charges "
            "$10.00 per unit instead of $8.00 because the smallest threshold "
            "is selected instead of the largest qualifying threshold."
        ),
        category="logic",
        target_file="src/cartengine/pricing.py",
        ground_truth_symbols=("select_tier_price",),
        buggy_snippet="    return min(eligible, key=lambda pair: pair[0])[1]\n",
        fixed_snippet="    return max(eligible, key=lambda pair: pair[0])[1]\n",
        repro_test_filename="tests/test_repro_bulk_tier.py",
        repro_test_content=(
            "from decimal import Decimal\n"
            "from cartengine.pricing import select_tier_price\n\n\n"
            "def test_selects_highest_qualifying_tier() -> None:\n"
            '    tiers = [(1, Decimal("10.00")), (10, Decimal("8.00"))]\n'
            '    assert select_tier_price(12, tiers) == Decimal("8.00")\n'
        ),
    ),
    CuratedBugSpec(
        case_id="cartengine-promo-exceeds-100",
        package_name="cartengine",
        issue_number=503,
        issue_title="Stackable promo codes can combine above 100 percent discount",
        issue_body=(
            "Applying two stackable 60% codes yields an effective discount of "
            "120% rather than clamping at 100%."
        ),
        category="boundary",
        target_file="src/cartengine/promos.py",
        ground_truth_symbols=("compute_effective_discount_percent",),
        buggy_snippet="    return combined\n",
        fixed_snippet='    return min(Decimal("100"), combined)\n',
        repro_test_filename="tests/test_repro_promo_cap.py",
        repro_test_content=(
            "from decimal import Decimal\n"
            "from cartengine.models import PromoCode\n"
            "from cartengine.promos import compute_effective_discount_percent\n\n\n"
            "def test_stackable_discount_capped_at_100() -> None:\n"
            '    promos = [PromoCode("A", Decimal("60"), True), '
            'PromoCode("B", Decimal("60"), True)]\n'
            '    assert compute_effective_discount_percent(promos) == Decimal("100")\n'
        ),
    ),
    CuratedBugSpec(
        case_id="cartengine-shipping-ignores-qty",
        package_name="cartengine",
        issue_number=504,
        issue_title="Shipping weight calculation ignores item quantity",
        issue_body=(
            "A cart with 4 identical 300g items computes total weight as 300g "
            "instead of 1200g, undercharging parcel shipping."
        ),
        category="logic",
        target_file="src/cartengine/shipping.py",
        ground_truth_symbols=("total_shipping_weight_grams",),
        buggy_snippet="    return sum(item.weight_grams for item in items)\n",
        fixed_snippet="    return sum(item.weight_grams * item.quantity for item in items)\n",
        repro_test_filename="tests/test_repro_ship_weight.py",
        repro_test_content=(
            "from decimal import Decimal\n"
            "from cartengine.models import CartItem\n"
            "from cartengine.shipping import total_shipping_weight_grams\n\n\n"
            "def test_weight_multiplies_by_quantity() -> None:\n"
            '    items = [CartItem("BOOK", 4, Decimal("10.00"), weight_grams=300)]\n'
            "    assert total_shipping_weight_grams(items) == 1200\n"
        ),
    ),
    CuratedBugSpec(
        case_id="cartengine-tax-exemption-inverted",
        package_name="cartengine",
        issue_number=505,
        issue_title="Cart tax calculation charges exempt items and skips taxable ones",
        issue_body=(
            "Tax-exempt groceries are being taxed while normal taxable items show "
            "$0.00 tax. The exemption predicate appears inverted."
        ),
        category="logic",
        target_file="src/cartengine/taxes.py",
        ground_truth_symbols=("compute_cart_tax",),
        buggy_snippet="        if item.tax_exempt:\n",
        fixed_snippet="        if not item.tax_exempt:\n",
        repro_test_filename="tests/test_repro_cart_tax.py",
        repro_test_content=(
            "from decimal import Decimal\n"
            "from cartengine.models import CartItem\n"
            "from cartengine.taxes import compute_cart_tax\n\n\n"
            "def test_tax_only_non_exempt() -> None:\n"
            "    items = [\n"
            '        CartItem("BOOK", 1, Decimal("20.00"), tax_exempt=False),\n'
            '        CartItem("MILK", 1, Decimal("10.00"), tax_exempt=True),\n'
            "    ]\n"
            '    assert compute_cart_tax(items, Decimal("0.10")) == Decimal("2.00")\n'
        ),
    ),
    CuratedBugSpec(
        case_id="cartengine-bundle-loses-remainder-cents",
        package_name="cartengine",
        issue_number=506,
        issue_title="Splitting a $10.00 bundle across 3 items drops a penny",
        issue_body=(
            "Allocating `Decimal('10.00')` into 3 shares returns three "
            "`3.33` entries summing to `9.99`. The leftover cent should be "
            "assigned to the first share (`3.34, 3.33, 3.33`)."
        ),
        category="arithmetic",
        target_file="src/cartengine/bundles.py",
        ground_truth_symbols=("split_bundle_price",),
        buggy_snippet='        extra = Decimal("0.00")\n',
        fixed_snippet='        extra = CENT if idx < remainder_cents else Decimal("0.00")\n',
        repro_test_filename="tests/test_repro_bundle_cents.py",
        repro_test_content=(
            "from decimal import Decimal\n"
            "from cartengine.bundles import split_bundle_price\n\n\n"
            "def test_bundle_preserves_total() -> None:\n"
            '    shares = split_bundle_price(Decimal("10.00"), 3)\n'
            '    assert shares == [Decimal("3.34"), Decimal("3.33"), Decimal("3.33")]\n'
            '    assert sum(shares) == Decimal("10.00")\n'
        ),
    ),
    # --- statdesk (6) ---
    CuratedBugSpec(
        case_id="statdesk-rolling-drops-last-window",
        package_name="statdesk",
        issue_number=601,
        issue_title="Trailing moving average omits the final window",
        issue_body=(
            "For `[1, 2, 3, 4]` with `window=2`, the output is `[1.5, 2.5]` "
            "instead of `[1.5, 2.5, 3.5]`. The loop stops one element early."
        ),
        category="off_by_one",
        target_file="src/statdesk/averages.py",
        ground_truth_symbols=("rolling_average",),
        buggy_snippet="    for idx in range(window, len(values)):\n",
        fixed_snippet="    for idx in range(window, len(values) + 1):\n",
        repro_test_filename="tests/test_repro_rolling_end.py",
        repro_test_content=(
            "from statdesk.averages import rolling_average\n\n\n"
            "def test_includes_final_window() -> None:\n"
            "    assert rolling_average([1.0, 2.0, 3.0, 4.0], 2) == [1.5, 2.5, 3.5]\n"
        ),
    ),
    CuratedBugSpec(
        case_id="statdesk-weighted-mean-divides-by-len",
        package_name="statdesk",
        issue_number=602,
        issue_title="Weighted mean divides by item count instead of total weight",
        issue_body=(
            "Computing weighted mean of `[10, 20]` with weights `[1, 3]` returns "
            "`35.0` instead of `17.5` because the numerator is divided by "
            "`len(values)` instead of the sum of weights."
        ),
        category="arithmetic",
        target_file="src/statdesk/averages.py",
        ground_truth_symbols=("weighted_mean",),
        buggy_snippet=(
            "    return sum(v * w for v, w in zip(values, weights, strict=True)) / len(values)\n"
        ),
        fixed_snippet=(
            "    return sum(v * w for v, w in zip(values, weights, strict=True)) / total_weight\n"
        ),
        repro_test_filename="tests/test_repro_weighted_mean.py",
        repro_test_content=(
            "from statdesk.averages import weighted_mean\n\n\n"
            "def test_weighted_mean_normalizes_by_weight_sum() -> None:\n"
            "    assert weighted_mean([10.0, 20.0], [1.0, 3.0]) == 17.5\n"
        ),
    ),
    CuratedBugSpec(
        case_id="statdesk-percentile-unsorted-input",
        package_name="statdesk",
        issue_number=603,
        issue_title="Percentile calculation assumes caller already sorted input",
        issue_body=(
            "Passing `[40, 10, 30, 20]` with `p=25` returns `32.5` instead of "
            "`17.5` because the input sequence is indexed without sorting first."
        ),
        category="logic",
        target_file="src/statdesk/percentiles.py",
        ground_truth_symbols=("compute_percentile",),
        buggy_snippet="    ordered = list(values)\n",
        fixed_snippet="    ordered = sorted(values)\n",
        repro_test_filename="tests/test_repro_percentile_unsorted.py",
        repro_test_content=(
            "from statdesk.percentiles import compute_percentile\n\n\n"
            "def test_percentile_handles_unsorted_values() -> None:\n"
            "    assert compute_percentile([40.0, 10.0, 30.0, 20.0], 25.0) == 17.5\n"
        ),
    ),
    CuratedBugSpec(
        case_id="statdesk-outlier-misses-negative-spike",
        package_name="statdesk",
        issue_number=604,
        issue_title="Z-score outlier detector misses extreme negative spikes",
        issue_body=(
            "A large downward anomaly like `-100` in `[10, 10, 10, 10, 10, -100]` "
            "is never flagged because the z-score comparison drops `abs(...)`."
        ),
        category="logic",
        target_file="src/statdesk/outliers.py",
        ground_truth_symbols=("detect_zscore_outliers",),
        buggy_snippet=(
            "    return [idx for idx, val in enumerate(values) "
            "if (val - mean) / stddev > threshold]\n"
        ),
        fixed_snippet=(
            "    return [idx for idx, val in enumerate(values) "
            "if abs(val - mean) / stddev > threshold]\n"
        ),
        repro_test_filename="tests/test_repro_neg_outlier.py",
        repro_test_content=(
            "from statdesk.outliers import detect_zscore_outliers\n\n\n"
            "def test_detects_negative_outlier() -> None:\n"
            "    assert detect_zscore_outliers([10.0, 10.0, 10.0, 10.0, 10.0, -100.0]) == [5]\n"
        ),
    ),
    CuratedBugSpec(
        case_id="statdesk-histogram-max-index-error",
        package_name="statdesk",
        issue_number=605,
        issue_title="Histogram raises IndexError for the maximum value in the series",
        issue_body=(
            "Building a 4-bin histogram for `[0, 1, 2, 10]` crashes with "
            "`IndexError: list index out of range` when bucketing `10` because "
            "`idx == bins` is not clamped to `bins - 1`."
        ),
        category="boundary",
        target_file="src/statdesk/histogram.py",
        ground_truth_symbols=("build_histogram",),
        buggy_snippet="        if idx > bins:\n            idx = bins - 1\n",
        fixed_snippet="        if idx >= bins:\n            idx = bins - 1\n",
        repro_test_filename="tests/test_repro_hist_max.py",
        repro_test_content=(
            "from statdesk.histogram import build_histogram\n\n\n"
            "def test_max_value_lands_in_last_bin() -> None:\n"
            "    assert build_histogram([0.0, 1.0, 2.0, 10.0], 4) == [3, 0, 0, 1]\n"
        ),
    ),
    CuratedBugSpec(
        case_id="statdesk-streak-forgets-reset",
        package_name="statdesk",
        issue_number=606,
        issue_title="Longest passing streak counts total True flags instead of consecutive runs",
        issue_body=(
            "For `[True, True, False, True]`, the streak helper reports `3` "
            "instead of `2` because a `False` entry never resets the running "
            "counter."
        ),
        category="logic",
        target_file="src/statdesk/streaks.py",
        ground_truth_symbols=("longest_passing_streak",),
        buggy_snippet="        else:\n            pass\n",
        fixed_snippet="        else:\n            current = 0\n",
        repro_test_filename="tests/test_repro_streak_reset.py",
        repro_test_content=(
            "from statdesk.streaks import longest_passing_streak\n\n\n"
            "def test_false_resets_streak() -> None:\n"
            "    assert longest_passing_streak([True, True, False, True]) == 2\n"
        ),
    ),
)

_SPECS_BY_ID: dict[str, CuratedBugSpec] = {spec.case_id: spec for spec in CURATED_BUG_SPECS}


def _case_buggy_and_fixed(spec: CuratedBugSpec) -> tuple[str, str]:
    """Return (buggy_content, fixed_content) for any curated bug spec."""
    pkg = _PACKAGES[spec.package_name]
    fixed_content = pkg.clean_files[spec.target_file]
    if spec.fixed_snippet not in fixed_content:
        raise ValueError(f"fixed_snippet not found in {spec.target_file} for {spec.case_id}")
    if spec.buggy_snippet == spec.fixed_snippet:
        raise ValueError(f"buggy_snippet equals fixed_snippet for {spec.case_id}")
    buggy_content = fixed_content.replace(spec.fixed_snippet, spec.buggy_snippet, 1)
    return buggy_content, fixed_content


def get_curated_case_files(case_id: str) -> dict[str, str]:
    """Return the exact buggy baseline file map for a curated benchmark case."""
    spec = _SPECS_BY_ID.get(case_id)
    if spec is None:
        raise ValueError(f"Unknown curated case_id: {case_id!r}")
    pkg = _PACKAGES[spec.package_name]
    files = dict(pkg.clean_files)
    buggy_content, _ = _case_buggy_and_fixed(spec)
    files[spec.target_file] = buggy_content
    return files


def materialize_curated_case_repo(case_id: str, dest_root: Path) -> tuple[Path, str]:
    """Create a deterministic local git repo for one curated case; return `(repo_dir, sha)`."""
    spec = _SPECS_BY_ID.get(case_id)
    if spec is None:
        raise ValueError(f"Unknown curated case_id: {case_id!r}")
    repo_dir = dest_root / case_id
    _remove_dir(repo_dir)
    repo_dir.mkdir(parents=True, exist_ok=True)

    files = get_curated_case_files(case_id)
    for rel_path in sorted(files):
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(files[rel_path].replace("\r\n", "\n"))

    env = _build_git_env()
    _run_git(repo_dir, ["init", "-b", "main"], env)
    _run_git(repo_dir, ["config", "core.autocrlf", "false"], env)
    _run_git(repo_dir, ["config", "core.fileMode", "false"], env)
    _run_git(repo_dir, ["config", "core.hooksPath", os.devnull], env)
    _run_git(repo_dir, ["add", "--all"], env)
    _run_git(repo_dir, ["commit", "-m", f"Initial commit for {case_id}"], env)
    commit_sha = validate_commit_sha(_run_git(repo_dir, ["rev-parse", "HEAD"], env))
    return repo_dir, commit_sha


def materialize_curated_suite(dest_root: Path) -> dict[str, tuple[Path, str]]:
    """Materialize all 36 curated case repositories under `dest_root`."""
    dest_root.mkdir(parents=True, exist_ok=True)
    results: dict[str, tuple[Path, str]] = {}
    for spec in CURATED_BUG_SPECS:
        results[spec.case_id] = materialize_curated_case_repo(spec.case_id, dest_root)
    return results


def build_curated_dataset(work_root: Path) -> BenchmarkDataset:
    """Materialize all 36 curated repos to obtain exact deterministic SHAs and return dataset."""
    materialized = materialize_curated_suite(work_root)
    cases: list[BenchmarkCase] = []
    for spec in CURATED_BUG_SPECS:
        pkg = _PACKAGES[spec.package_name]
        _, commit_sha = materialized[spec.case_id]
        buggy_content, fixed_content = _case_buggy_and_fixed(spec)
        gold_patch = _make_modify_diff(spec.target_file, buggy_content, fixed_content)
        repro_patch = _make_new_file_diff(spec.repro_test_filename, spec.repro_test_content)
        cases.append(
            BenchmarkCase(
                case_id=spec.case_id,
                source="curated",
                repo_slug=pkg.repo_slug,
                repo_url=None,
                commit_sha=commit_sha,
                issue_number=spec.issue_number,
                issue_title=spec.issue_title,
                issue_body=spec.issue_body,
                category=spec.category,
                ground_truth_files=[spec.target_file],
                ground_truth_symbols=list(spec.ground_truth_symbols),
                fail_to_pass_tests=[spec.repro_test_filename],
                pass_to_pass_tests=list(pkg.pass_to_pass_tests),
                gold_patch=gold_patch,
                repro_test_patch=repro_patch,
                metadata={
                    "package_name": spec.package_name,
                    "repro_test_file": spec.repro_test_filename,
                },
            )
        )
    return BenchmarkDataset(
        schema_version=1,
        dataset_name=CURATED_DATASET_NAME,
        description=CURATED_DATASET_DESCRIPTION,
        cases=cases,
    )
