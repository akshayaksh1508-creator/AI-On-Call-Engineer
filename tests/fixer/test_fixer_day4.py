
"""Tests for evidence-driven repair generation without corrected fixtures."""

from pathlib import Path
from textwrap import indent

import pytest
from fastapi import HTTPException

from contracts.models import Evidence, Hypothesis
from fixer.fixer import Fixer, FixValidationError


@pytest.fixture
def fixer(tmp_path):
    return Fixer(tmp_path, allowed_paths=("target-app/",))


def make_hypothesis(cause: str) -> Hypothesis:
    return Hypothesis(
        cause=cause,
        category="code",
        confidence=0.95,
        evidence_ids=["ev_test"],
    )


@pytest.mark.parametrize(
    ("cause", "before", "expected"),
    [
        (
            "TypeError NoneType discount code",
            'discount_code = discount["code"]',
            "if discount is not None and (",
        ),
        (
            "IndexError in paginate_records",
            "_next_check = records[end]",
            "if start >= len(records): return []",
        ),
        (
            "Payment declined with wrong status code",
            'return PaymentResponse(payment_id="", order_id=req.order_id, status="DECLINED", amount=req.amount, currency=req.currency)',
            'raise HTTPException(status_code=402, detail="Payment declined: Transaction exceeds safety limit or card declined")',
        ),
        (
            "ISO timestamp parser rejects trailing 'Z'",
            'return datetime.strptime(ts_str, "%Y-%m-%dT%H:%M:%S%z")',
            'return datetime.fromisoformat(ts_str.replace("Z", "+00:00"))',
        ),
        (
            "ZeroDivisionError division by zero",
            "return total_discount / total_items",
            "if total_items <= 0:",
        ),
    ],
)
def test_generates_candidate_without_corrected_fixture(
    fixer,
    cause,
    before,
    expected,
):
    hypothesis = make_hypothesis(cause)

    patch, rationale = fixer.generate_candidate_diff(
        before,
        "target-app/services/test/app.py",
        hypothesis,
    )

    assert patch
    assert expected in patch
    assert rationale


def test_unknown_fault_is_not_guessed(fixer):
    hypothesis = make_hypothesis("Unknown database connection failure")

    with pytest.raises(FixValidationError):
        fixer.generate_candidate_diff(
            "def connect():\n    pass\n",
            "target-app/services/test/app.py",
            hypothesis,
        )


def test_generator_does_not_need_patched_fixture(fixer):
    hypothesis = make_hypothesis("TypeError NoneType discount code")

    source = 'discount_code = discount["code"]'

    patch, _ = fixer.generate_candidate_diff(
        source,
        "target-app/services/test/app.py",
        hypothesis,
    )

    assert "patched_app.py" not in patch
    assert 'discount.get("code")' in patch


def test_discount_repair_handles_none_malformed_and_valid_values(fixer):
    repaired, _ = Fixer._generate_repair(
        'discount_code = discount["code"]',
        make_hypothesis("TypeError NoneType discount code"),
    )
    namespace = {"HTTPException": HTTPException}
    exec(
        "def get_discount_code(discount):\n"
        + indent(repaired, "    ")
        + "\n    return discount_code\n",
        namespace,
    )
    get_discount_code = namespace["get_discount_code"]

    assert get_discount_code(None) is None
    assert get_discount_code({"code": "VIP50"}) == "VIP50"
    for malformed in ([], "malformed", {"code": 7}, {}):
        with pytest.raises(HTTPException) as exc_info:
            get_discount_code(malformed)
        assert exc_info.value.status_code == 422


def test_discount_repair_preserves_indentation_in_application_source():
    source = (
        "async def create_order():\n"
        "    discount_code = discount[\"code\"]\n"
        "    if discount_code == \"VIP50\":\n"
        "        return True\n"
    )

    repaired, _ = Fixer._generate_repair(
        source,
        make_hypothesis("TypeError NoneType discount code"),
    )

    compile(repaired, "<repaired-orders-app>", "exec")
