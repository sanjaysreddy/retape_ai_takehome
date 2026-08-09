"""Example expectations for the four provided cases + custom edge-case test suite.

These assert the verdict, the pay shape, Part 2 minima, and rigorous edge cases
(token pay limits, same-day credit ordering, fee compliance, and guardrails).
"""

from __future__ import annotations

from datetime import date

import pytest

from feasibility.engine import evaluate_offer
from feasibility.models import (
    Client,
    CreditorRules,
    LedgerEntry,
    Offer,
    load_case,
    offer_total_cents,
    program_fee_cents,
)


def _run(case: str):
    client, offer, rules = load_case(f"cases/{case}")
    return evaluate_offer(client, offer, rules)


def test_case1_feasible_even():
    r = _run("case1_feasible_even")
    assert r.feasible is True
    assert r.pay_shape_used == "even"
    assert r.schedule is not None
    # balance must never go negative
    assert all(row.balance_cents >= 0 for row in r.schedule)


def test_case2_infeasible_minima():
    r = _run("case2_infeasible_minima")
    assert r.feasible is False
    af = r.additional_funds
    assert af is not None
    assert af.lump_sum.amount_cents == 10000
    assert af.lump_sum.within_guardrail is True
    assert af.monthly_increment.amount_cents == 2500
    assert af.monthly_increment.num_drafts == 5
    assert af.monthly_increment.within_guardrail is True


def test_case3_requires_balloon():
    r = _run("case3_balloon")
    assert r.feasible is True
    # this creditor allows ballooning; the solver defers payment into a final balloon
    assert r.pay_shape_used == "balloon"


def test_case4_tiered_minimums():
    r = _run("case4_tiers")
    assert r.feasible is True
    assert r.pay_shape_used == "staircase"
    # payments 7+ must respect the $50 tier floor
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    assert all(p >= 5000 for p in payments[6:])


# ---------------------------------------------------------------------------
# Custom Edge-Case Tests (Testing Engine Depth & Resilience)
# ---------------------------------------------------------------------------

def test_fee_timing_and_no_bank_fee_on_fee_only_months():
    """Edge Case 1: Program fee timing compliance & zero bank fee on fee-only dates."""
    client, offer, rules = load_case("cases/case1_feasible_even")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.schedule is not None

    expected_total_fee = program_fee_cents(offer, rules)
    actual_total_fee = sum(row.program_fee_cents for row in r.schedule)
    assert actual_total_fee == expected_total_fee

    for row in r.schedule:
        # Fee cannot land before first payment date
        assert row.date >= (offer.first_payment_date or client.first_draft_date)
        # Fee-only months (0 creditor payment) must incur NO bank fee
        if row.creditor_payment_cents == 0:
            assert row.bank_fee_cents == 0


def test_token_pay_cap_enforcement():
    """Edge Case 2: Ensure token pay cap (max_token_pays) is strictly enforced."""
    client, offer, rules = load_case("cases/case4_tiers")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.schedule is not None

    token_pays = [
        row.creditor_payment_cents
        for row in r.schedule
        if row.creditor_payment_cents == rules.min_payment_cents
    ]
    assert len(token_pays) <= rules.max_token_pays


def test_part2_guardrail_rejections():
    """Edge Case 3: Verify guardrail rejections (within_guardrail=False) on extreme debt."""
    client = Client(
        draft_amount_cents=1000,  # $10/mo draft
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 6, 1),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[
            LedgerEntry(date(2026, i, 1), 1000, "credit") for i in range(1, 7)
        ],
    )
    offer = Offer(
        creditor="HugeDebtCo",
        current_balance_cents=1_000_000,  # $10,000 debt
        original_balance_cents=1_000_000,
        settlement_pct=0.5,  # $5,000 offer total
        first_payment_date=date(2026, 1, 31),
    )
    rules = CreditorRules(
        max_terms=4,
        max_payments=4,
        min_payment_cents=2500,
        max_token_pays=4,
        min_payment_tiers=[],
        even_pays=False,
        is_ballooning_allowed=False,
        max_segments=2,
        bank_fee_cents=500,
        program_fee_pct=0.2,
    )

    r = evaluate_offer(client, offer, rules)
    assert r.feasible is False
    assert r.additional_funds is not None
    af = r.additional_funds
    # Massive increment required exceeds 40% draft / $100 guardrail limit
    assert af.monthly_increment.within_guardrail is False
    assert "exceeds guardrail" in af.monthly_increment.reason


def test_same_day_ordering_and_horizon_bound():
    """Edge Case 4: Same-day credit-before-debit ordering and strict horizon bounding."""
    for case_name in ["case1_feasible_even", "case3_balloon", "case4_tiers"]:
        client, offer, rules = load_case(f"cases/{case_name}")
        r = evaluate_offer(client, offer, rules)
        assert r.feasible is True
        assert r.schedule is not None
        for row in r.schedule:
            # Balance must never dip below 0
            assert row.balance_cents >= 0
            # Nothing scheduled past horizon
            assert row.date <= client.last_draft_date


def test_balance_hits_exactly_zero():
    """A valid schedule where the escrow balance lands on exactly
    $0.00 on a payment date. The engine must accept zero as non-negative.
    """
    # Jan 1: credit $200. Jan 31: pay $150 creditor + $10 bank + $40 fee = $200 exactly → balance $0.
    client = Client(
        draft_amount_cents=20000,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 2, 1),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[
            LedgerEntry(date(2026, 1, 1), 20000, "credit"),
            LedgerEntry(date(2026, 2, 1), 20000, "credit"),
        ],
    )
    offer = Offer(
        creditor="ZeroBalanceCo",
        current_balance_cents=20000,
        original_balance_cents=20000,
        settlement_pct=0.75,     # offer_total = round(0.75 * 20000) = 15000
        first_payment_date=date(2026, 1, 31),
    )
    rules = CreditorRules(
        max_terms=3, max_payments=3, min_payment_cents=5000, max_token_pays=3,
        min_payment_tiers=[], even_pays=True, is_ballooning_allowed=False,
        max_segments=1, bank_fee_cents=1000, program_fee_pct=0.2,
        # program_fee = round(0.2 * 20000) = 4000
        # k=1: pay 15000 + 1000 + 4000 = 20000 = draft → balance $0.00
    )
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.schedule is not None
    # At least one row must have balance exactly $0.00
    assert any(row.balance_cents == 0 for row in r.schedule)
    # All balances must remain non-negative
    assert all(row.balance_cents >= 0 for row in r.schedule)


def test_non_zero_starting_balance_enables_feasibility():
    """Client has a pre-existing escrow balance (current_balance_cents > 0)
    that is needed to make the offer feasible. Without it the offer would fail.
    """
    # Starting balance = $40. Draft = $100 on Jan 1.
    # Jan 31 needs: $100 creditor + $10 bank + $30 fee = $140.
    # Credits by Jan 31: $40 (starting) + $100 (draft) = $140. Exact fit.
    client = Client(
        draft_amount_cents=10000,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 2, 1),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=4000,   # $40 pre-existing balance
        ledger=[
            LedgerEntry(date(2026, 1, 1), 10000, "credit"),
            LedgerEntry(date(2026, 2, 1), 10000, "credit"),
        ],
    )
    offer = Offer(
        creditor="HeadstartCo",
        current_balance_cents=10000,
        original_balance_cents=10000,
        settlement_pct=1.0,   # offer_total = 10000
        first_payment_date=date(2026, 1, 31),
    )
    rules = CreditorRules(
        max_terms=2, max_payments=2, min_payment_cents=5000, max_token_pays=2,
        min_payment_tiers=[], even_pays=True, is_ballooning_allowed=False,
        max_segments=1, bank_fee_cents=1000, program_fee_pct=0.3,
        # program_fee = round(0.3 * 10000) = 3000
        # k=1: 10000 + 1000 + 3000 = 14000. Have 4000 + 10000 = 14000. ✓
    )
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.schedule is not None
    assert all(row.balance_cents >= 0 for row in r.schedule)


def test_default_first_payment_date_falls_on_end_of_month():
    """When first_payment_date is omitted (None), the engine must
    default to the end of the month of first_draft_date. Verify the first
    schedule row lands on that end-of-month date.
    """
    client = Client(
        draft_amount_cents=30000,
        draft_day=15,
        first_draft_date=date(2026, 1, 15),   # mid-month draft start
        last_draft_date=date(2026, 3, 15),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[
            LedgerEntry(date(2026, 1, 15), 30000, "credit"),
            LedgerEntry(date(2026, 2, 15), 30000, "credit"),
            LedgerEntry(date(2026, 3, 15), 30000, "credit"),
        ],
    )
    offer = Offer(
        creditor="DefaultDateCo",
        current_balance_cents=20000,
        original_balance_cents=20000,
        settlement_pct=1.0,
        first_payment_date=None,   # defaults to end of Jan → Jan 31
    )
    rules = CreditorRules(
        max_terms=3, max_payments=3, min_payment_cents=5000, max_token_pays=3,
        min_payment_tiers=[], even_pays=True, is_ballooning_allowed=False,
        max_segments=1, bank_fee_cents=0, program_fee_pct=0.0,
    )
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.schedule is not None
    # First scheduled row must fall on Jan 31 (end of first_draft_date month)
    first_date = min(row.date for row in r.schedule)
    assert first_date == date(2026, 1, 31)


def test_tier_floor_steps_up_at_exact_boundary_position():
    """Tier floor [from_payment_number=3, min_cents=10000] means
    payments 1 and 2 may be at base minimum ($50), but payment 3 onward must be
    >= $100. Verify the tier kicks in at the correct position.
    """
    client = Client(
        draft_amount_cents=15000,
        draft_day=1,
        first_draft_date=date(2026, 1, 1),
        last_draft_date=date(2026, 5, 1),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=0,
        ledger=[LedgerEntry(date(2026, i, 1), 15000, "credit") for i in range(1, 6)],
    )
    offer = Offer(
        creditor="TierBoundaryCo",
        current_balance_cents=30000,
        original_balance_cents=30000,
        settlement_pct=1.0,   # offer_total = 30000
        first_payment_date=date(2026, 1, 31),
    )
    rules = CreditorRules(
        max_terms=4, max_payments=4,
        min_payment_cents=5000,        # base minimum $50
        max_token_pays=4,
        min_payment_tiers=[(3, 10000)],  # from payment 3 onward: floor $100
        even_pays=False, is_ballooning_allowed=False,
        max_segments=2, bank_fee_cents=0, program_fee_pct=0.0,
    )
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.schedule is not None
    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    # Payments 1 and 2 may be at or above $50 (base min)
    assert payments[0] >= 5000
    assert payments[1] >= 5000
    # Payment 3 onward must be at least $100 (tier floor)
    for p in payments[2:]:
        assert p >= 10000


def test_creditor_payments_sum_exactly_to_offer_total():
    """For every feasible case, the creditor payments must sum
    exactly to offer_total_cents. This is Constraint 2 of the assignment spec.
    """
    for case_name in ["case1_feasible_even", "case3_balloon", "case4_tiers"]:
        client, offer, rules = load_case(f"cases/{case_name}")
        r = evaluate_offer(client, offer, rules)
        assert r.feasible is True
        total_paid = sum(row.creditor_payment_cents for row in r.schedule)
        expected = offer_total_cents(offer)
        assert total_paid == expected, (
            f"{case_name}: expected creditor sum {expected}, got {total_paid}"
        )


def test_even_pays_remainder_goes_to_latest_payments():
    """Even-pays with indivisible offer_total: the spec says distribute the
    remainder cents onto the LATEST payments so the sequence stays non-decreasing.
    Max difference between any two payments must be exactly 1 cent.

    Case 1 has offer_total=50000 cents, k=6:
      50000 // 6 = 8333, remainder = 2
      → 4 payments of 8333 then 2 payments of 8334
    """
    client, offer, rules = load_case("cases/case1_feasible_even")
    r = evaluate_offer(client, offer, rules)
    assert r.feasible is True
    assert r.pay_shape_used == "even"

    payments = [row.creditor_payment_cents for row in r.schedule if row.creditor_payment_cents > 0]
    total = sum(payments)
    k = len(payments)

    # Constraint 2: exact sum
    assert total == offer_total_cents(offer)

    # Constraint 7: "as equal as possible" — max spread is exactly 1 cent
    assert max(payments) - min(payments) <= 1

    # Constraint 3: non-decreasing (smaller payments first, larger ones last)
    for i in range(len(payments) - 1):
        assert payments[i] <= payments[i + 1], (
            f"Non-decreasing violated at position {i}: {payments[i]} > {payments[i+1]}"
        )

    # Remainder goes to LATEST payments: verify base and remainder counts
    base = total // k
    remainder = total % k
    assert payments.count(base + 1) == remainder       # last `remainder` payments get +1 cent
    assert payments.count(base) == k - remainder       # first k-remainder payments get base


