"""Settlement Feasibility & Fee Engine.

Evaluates debt settlement offers, generates payment schedules, and computes
minimum additional funding (Lump Sum & Monthly Increment) when infeasible.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from feasibility.models import (
    Client,
    CreditorRules,
    LedgerEntry,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
    offer_total_cents,
    program_fee_cents,
)

# ---------------------------------------------------------------------------
# Public Output Models
# ---------------------------------------------------------------------------


@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    amount_cents: int
    within_guardrail: bool
    reason: str
    date: date | None = None
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out: dict = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:

            def format_option(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": format_option(self.additional_funds.lump_sum),
                "monthly_increment": format_option(self.additional_funds.monthly_increment),
            }
        return out


@dataclass(frozen=True)
class _CandidatePlan:
    pay_shape: str
    schedule: list[ScheduleRow]
    fee_on_first_date: int


# ===========================================================================
# STEP 1: Timeline & Cadence Helpers
# ===========================================================================


def _generate_cadence_dates(first_payment: date, horizon: date) -> list[date]:
    """Generate all monthly cadence dates from first_payment up to horizon."""
    if first_payment > horizon:
        return []

    max_months = (horizon.year - first_payment.year) * 12 + (horizon.month - first_payment.month) + 1
    all_dates = monthly_payment_dates(first_payment, max_months)

    cadence_dates = []
    for d in all_dates:
        if d <= horizon:
            cadence_dates.append(d)

    return cadence_dates


# ===========================================================================
# STEP 2: Creditor Payment Vector Generators
# ===========================================================================


def _calculate_payment_floor(position: int, tokens_at_min: int, rules: CreditorRules) -> int:
    """Calculate minimum floor at payment position (base min, token pay limit, tiers)."""
    floor = rules.min_payment_cents
    if tokens_at_min >= rules.max_token_pays:
        floor = max(floor, rules.min_payment_cents + 1)
    for from_payment, min_cents in rules.min_payment_tiers:
        if position >= from_payment:
            floor = max(floor, min_cents)
    return floor


def _build_min_payment_vector(k: int, rules: CreditorRules) -> list[int]:
    """Build base minimum floor vector M for k payments."""
    payments: list[int] = []
    tokens_at_min = 0
    for position in range(1, k + 1):
        floor = _calculate_payment_floor(position, tokens_at_min, rules)
        payments.append(floor)
        if floor == rules.min_payment_cents:
            tokens_at_min += 1
    return payments


def _is_valid_creditor_schedule(payments: list[int], rules: CreditorRules) -> bool:
    """Validate payment vector against creditor floors, non-decreasing order, and caps."""
    if not payments:
        return False

    tokens_at_min = 0
    for position, amount in enumerate(payments, start=1):
        floor = _calculate_payment_floor(position, tokens_at_min, rules)
        if amount < floor:
            return False
        if amount == rules.min_payment_cents:
            tokens_at_min += 1
        elif tokens_at_min > rules.max_token_pays and amount <= rules.min_payment_cents:
            return False
        if position > 1 and amount < payments[position - 2]:
            return False

    if rules.even_pays:
        base = payments[0]
        for amount in payments:
            if amount not in (base, base + 1):
                return False

    if not rules.even_pays and not rules.is_ballooning_allowed:
        if len(set(payments)) > rules.max_segments:
            return False

    return True


def _generate_even_payments(k: int, total: int) -> list[int] | None:
    """Generate equal payments, adding remainder cents to latest payments."""
    base = total // k
    remainder = total % k
    payments = [base] * k
    for idx in range(k - remainder, k):
        payments[idx] += 1
    return payments


def _generate_balloon_payments(k: int, total: int, rules: CreditorRules) -> list[int] | None:
    """Generate balloon payment vector (early minimums + final balloon)."""
    if k < 1:
        return None
    if k == 1:
        payments = [total]
        return payments if _is_valid_creditor_schedule(payments, rules) else None

    prefix: list[int] = []
    tokens_at_min = 0
    for position in range(1, k):
        floor = _calculate_payment_floor(position, tokens_at_min, rules)
        prefix.append(floor)
        if floor == rules.min_payment_cents:
            tokens_at_min += 1

    last = total - sum(prefix)
    last_floor = _calculate_payment_floor(k, tokens_at_min, rules)
    if last < prefix[-1] or last < last_floor:
        return None

    payments = prefix + [last]
    return payments if _is_valid_creditor_schedule(payments, rules) else None


def _distribute_staircase_extra(mins: list[int], extra: int, start: int) -> list[int] | None:
    """Distribute extra debt across step points in staircase mode."""
    payments = mins[:]
    tail = len(payments) - start
    if tail <= 0:
        return None
    per = extra // tail
    rem = extra % tail
    for idx in range(start, len(payments)):
        payments[idx] += per
    for idx in range(len(payments) - rem, len(payments)):
        payments[idx] += 1
    return payments


def _generate_staircase_candidates(k: int, total: int, rules: CreditorRules) -> list[list[int]]:
    """Generate candidate staircase vectors respecting max_segments."""
    mins = _build_min_payment_vector(k, rules)
    if sum(mins) > total:
        return []

    candidates: list[list[int]] = []
    extra = total - sum(mins)

    if extra == 0:
        if _is_valid_creditor_schedule(mins, rules):
            candidates.append(mins)
        return candidates

    seen: set[tuple[int, ...]] = set()
    for start in range(k):
        payments = _distribute_staircase_extra(mins, extra, start)
        if payments is None:
            continue
        if not _is_valid_creditor_schedule(payments, rules):
            continue
        key = tuple(payments)
        if key not in seen:
            seen.add(key)
            candidates.append(payments)

    return candidates


def _generate_creditor_payment_vectors(k: int, total: int, rules: CreditorRules) -> list[list[int]]:
    """Generate payment vectors based on mutually exclusive shape flags."""
    if rules.even_pays:
        payments = _generate_even_payments(k, total)
        return [payments] if payments and _is_valid_creditor_schedule(payments, rules) else []

    if rules.is_ballooning_allowed:
        payments = _generate_balloon_payments(k, total, rules)
        return [payments] if payments else []

    return _generate_staircase_candidates(k, total, rules)


def _determine_pay_shape(payments: list[int], rules: CreditorRules) -> str:
    """Determine shape string: 'even', 'balloon', or 'staircase'."""
    if rules.even_pays:
        return "even"
    if rules.is_ballooning_allowed and len(payments) >= 2 and payments[-1] > payments[-2]:
        return "balloon"
    return "staircase"


# ===========================================================================
# STEP 3: Escrow Cash Flow Simulation & Fee Allocation
# ===========================================================================


def _get_future_draft_entries(client: Client, draft_increment: int = 0) -> list[LedgerEntry]:
    """Extract future client draft credit entries with optional increment."""
    entries: list[LedgerEntry] = []
    for entry in client.ledger:
        if entry.date <= client.as_of_date or entry.type != "credit":
            continue
        amount = entry.amount_cents + draft_increment
        entries.append(LedgerEntry(entry.date, amount, "credit"))
    return entries


def _get_committed_debit_entries(client: Client) -> list[LedgerEntry]:
    """Extract committed fixed debit entries dated after as_of_date."""
    return [entry for entry in client.ledger if entry.date > client.as_of_date and entry.type == "debit"]


def _build_simulated_ledger(
    client: Client,
    draft_increment: int,
    lump_sum: int,
    lump_date: date | None,
) -> list[LedgerEntry]:
    """Construct full simulated ledger including future drafts and optional lump sum."""
    entries: list[LedgerEntry] = []
    entries.extend(_get_future_draft_entries(client, draft_increment))
    entries.extend(_get_committed_debit_entries(client))
    if lump_sum > 0 and lump_date is not None:
        entries.append(LedgerEntry(lump_date, lump_sum, "credit"))
    return entries


def _calculate_balance_before_debits(
    client: Client,
    ledger: list[LedgerEntry],
    target: date,
    prior_debits: dict[date, tuple[int, int, int]],
) -> int | None:
    """Calculate running balance on target date after credits but before debits."""
    credits: dict[date, int] = defaultdict(int)
    for entry in ledger:
        if entry.date <= client.as_of_date:
            continue
        if entry.type == "credit":
            credits[entry.date] += entry.amount_cents
        else:
            credits[entry.date] -= entry.amount_cents

    balance = client.current_balance_cents
    all_dates = sorted(set(credits.keys()) | set(prior_debits.keys()))
    for d in all_dates:
        if d > target:
            break
        balance += credits.get(d, 0)
        if d == target:
            break
        if d in prior_debits:
            creditor, fee, bank = prior_debits[d]
            balance -= creditor + fee + bank
            if balance < 0:
                return None
    return balance


def _allocate_program_fees_greedily(
    client: Client,
    ledger: list[LedgerEntry],
    cadence: list[date],
    creditor_by_date: dict[date, int],
    bank_by_date: dict[date, int],
    total_fee: int,
) -> dict[date, int] | None:
    """Greedily allocate program fee across cadence dates from available cash."""
    if total_fee == 0:
        return {}

    fee_by_date: dict[date, int] = {}
    prior_debits: dict[date, tuple[int, int, int]] = {}
    remaining_fee = total_fee

    for d in cadence:
        balance = _calculate_balance_before_debits(client, ledger, d, prior_debits)
        if balance is None:
            return None

        creditor = creditor_by_date.get(d, 0)
        bank = bank_by_date.get(d, 0)
        must_pay = creditor + bank
        if balance < must_pay:
            return None

        max_fee_today = balance - must_pay
        take_fee = min(remaining_fee, max_fee_today)
        if take_fee > 0:
            fee_by_date[d] = take_fee
            remaining_fee -= take_fee
        prior_debits[d] = (creditor, take_fee, bank)

    if remaining_fee > 0:
        return None
    return fee_by_date


def _simulate_cash_flow(
    client: Client,
    ledger: list[LedgerEntry],
    creditor_by_date: dict[date, int],
    fee_by_date: dict[date, int],
    bank_by_date: dict[date, int],
    schedule_dates: list[date],
) -> tuple[bool, list[ScheduleRow]]:
    """Simulate escrow account ledger day-by-day with same-day ordering."""
    credits: dict[date, int] = defaultdict(int)
    for entry in ledger:
        if entry.date <= client.as_of_date:
            continue
        if entry.type == "credit":
            credits[entry.date] += entry.amount_cents
        else:
            credits[entry.date] -= entry.amount_cents

    debits: dict[date, list[tuple[int, int, int]]] = defaultdict(list)
    for d in schedule_dates:
        creditor = creditor_by_date.get(d, 0)
        fee = fee_by_date.get(d, 0)
        bank = bank_by_date.get(d, 0)
        if creditor or fee or bank:
            debits[d].append((creditor, fee, bank))

    all_dates = sorted(set(credits.keys()) | set(debits.keys()))
    balance = client.current_balance_cents
    rows: list[ScheduleRow] = []

    for d in all_dates:
        # Same-day ordering: Add credits first
        balance += credits.get(d, 0)

        day_creditor = 0
        day_fee = 0
        day_bank = 0
        for creditor, fee, bank in debits.get(d, []):
            day_creditor += creditor
            day_fee += fee
            day_bank += bank
            balance -= creditor + fee + bank
            if balance < 0:
                return False, []

        if day_creditor or day_fee or day_bank:
            rows.append(
                ScheduleRow(
                    date=d,
                    creditor_payment_cents=day_creditor,
                    program_fee_cents=day_fee,
                    bank_fee_cents=day_bank,
                    balance_cents=balance,
                )
            )

    return True, rows


def _evaluate_plan_candidate(
    client: Client,
    rules: CreditorRules,
    cadence: list[date],
    payments: list[int],
    draft_increment: int,
    lump_sum: int,
    lump_date: date | None,
    total_fee: int,
) -> _CandidatePlan | None:
    """Test a single payment vector candidate against escrow cash flow."""
    k = len(payments)
    payment_dates = cadence[:k]
    creditor_by_date = {payment_dates[i]: payments[i] for i in range(k)}
    bank_by_date = {d: rules.bank_fee_cents for d in payment_dates}

    ledger = _build_simulated_ledger(client, draft_increment, lump_sum, lump_date)
    fee_by_date = _allocate_program_fees_greedily(
        client, ledger, cadence, creditor_by_date, bank_by_date, total_fee
    )
    if fee_by_date is None:
        return None

    used_dates = sorted(set(payment_dates) | {d for d, fee in fee_by_date.items() if fee > 0})
    ok, rows = _simulate_cash_flow(
        client,
        ledger,
        creditor_by_date,
        fee_by_date,
        bank_by_date,
        used_dates,
    )
    if not ok:
        return None

    first_date = cadence[0]
    fee_on_first = fee_by_date.get(first_date, 0)
    return _CandidatePlan(_determine_pay_shape(payments, rules), rows, fee_on_first)


def _find_best_feasible_plan(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    draft_increment: int = 0,
    lump_sum: int = 0,
    lump_date: date | None = None,
) -> _CandidatePlan | None:
    """Find optimal plan that maximizes front-loaded program fee collection."""
    first_payment = offer.first_payment_date or default_first_payment_date(client)
    horizon = client.last_draft_date
    cadence = _generate_cadence_dates(first_payment, horizon)
    if not cadence:
        return None

    max_k = min(len(cadence), rules.max_payments, rules.max_terms)
    total = offer_total_cents(offer)
    total_fee = program_fee_cents(offer, rules)

    best: _CandidatePlan | None = None
    for k in range(1, max_k + 1):
        for payments in _generate_creditor_payment_vectors(k, total, rules):
            if sum(payments) != total:
                continue
            plan = _evaluate_plan_candidate(
                client,
                rules,
                cadence,
                payments,
                draft_increment,
                lump_sum,
                lump_date,
                total_fee,
            )
            if plan is None:
                continue
            if best is None or plan.fee_on_first_date > best.fee_on_first_date:
                best = plan
    return best


# ===========================================================================
# STEP 4: Part 2 Infeasibility Solvers
# ===========================================================================


def _get_lump_sum_candidate_dates(client: Client, cadence: list[date]) -> list[date]:
    """Gather candidate lump sum dates <= horizon."""
    dates = {client.first_draft_date, client.as_of_date}
    dates.update(entry.date for entry in client.ledger if entry.date <= client.last_draft_date)
    dates.update(d for d in cadence if d <= client.last_draft_date)
    return sorted(d for d in dates if d <= client.last_draft_date)


def _calculate_lump_guardrail(offer_total: int) -> int:
    """Lump sum guardrail cap: 65% of offer total."""
    return round(0.65 * offer_total)


def _calculate_increment_guardrail(draft_amount: int) -> int:
    """Monthly increment guardrail cap: max($100, 40% of draft amount)."""
    return max(10000, round(0.40 * draft_amount))


def _count_future_drafts(client: Client) -> int:
    """Count future client drafts dated after as_of_date."""
    return sum(
        1
        for entry in client.ledger
        if entry.date > client.as_of_date and entry.type == "credit"
    )


def _find_minimum_lump_sum(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
) -> FundsOption:
    """Binary search for minimum one-time Lump Sum deposit L."""
    first_payment = offer.first_payment_date or default_first_payment_date(client)
    cadence = _generate_cadence_dates(first_payment, client.last_draft_date)
    offer_total = offer_total_cents(offer)
    limit = _calculate_lump_guardrail(offer_total)

    best_amount: int | None = None
    best_date: date | None = None

    for lump_date in _get_lump_sum_candidate_dates(client, cadence):
        lo, hi = 0, 1
        while _find_best_feasible_plan(client, offer, rules, lump_sum=hi, lump_date=lump_date) is None:
            hi *= 2
            if hi > 10_000_000:
                break
        else:
            while lo < hi:
                mid = (lo + hi) // 2
                if _find_best_feasible_plan(client, offer, rules, lump_sum=mid, lump_date=lump_date):
                    hi = mid
                else:
                    lo = mid + 1
            if _find_best_feasible_plan(client, offer, rules, lump_sum=lo, lump_date=lump_date):
                if best_amount is None or lo < best_amount or (lo == best_amount and lump_date < best_date):
                    best_amount = lo
                    best_date = lump_date

    if best_amount is None:
        return FundsOption(
            amount_cents=0,
            within_guardrail=True,
            reason="no feasible lump sum found",
            date=client.first_draft_date,
        )

    within = best_amount <= limit
    reason = "" if within else f"exceeds guardrail of {limit} cents"
    return FundsOption(
        amount_cents=best_amount,
        within_guardrail=within,
        reason=reason,
        date=best_date,
    )


def _find_minimum_monthly_increment(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
) -> FundsOption:
    """Binary search for minimum uniform monthly draft increment X."""
    num_drafts = _count_future_drafts(client)
    limit = _calculate_increment_guardrail(client.draft_amount_cents)

    lo, hi = 0, 1
    while _find_best_feasible_plan(client, offer, rules, draft_increment=hi) is None:
        hi *= 2
        if hi > 10_000_000:
            break
    else:
        while lo < hi:
            mid = (lo + hi) // 2
            if _find_best_feasible_plan(client, offer, rules, draft_increment=mid):
                hi = mid
            else:
                lo = mid + 1
        amount = lo
        within = amount <= limit
        reason = "" if within else f"exceeds guardrail of {limit} cents"
        return FundsOption(
            amount_cents=amount,
            within_guardrail=within,
            reason=reason,
            num_drafts=num_drafts,
        )

    return FundsOption(
        amount_cents=0,
        within_guardrail=True,
        reason="no feasible increment found",
        num_drafts=num_drafts,
    )


# ===========================================================================
# MAIN ENTRY POINT
# ===========================================================================


def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    """Evaluate a single offer. See ASSIGNMENT.md for the full specification.

    Return a Result with feasible=True and a schedule when the offer fits, or
    feasible=False with additional_funds (minimum lump sum AND minimum monthly
    increment) when it does not.
    """
    plan = _find_best_feasible_plan(client, offer, rules)
    if plan is not None:
        return Result(
            feasible=True,
            pay_shape_used=plan.pay_shape,
            schedule=plan.schedule,
            additional_funds=None,
        )

    return Result(
        feasible=False,
        pay_shape_used=None,
        schedule=None,
        additional_funds=AdditionalFunds(
            lump_sum=_find_minimum_lump_sum(client, offer, rules),
            monthly_increment=_find_minimum_monthly_increment(client, offer, rules),
        ),
    )
