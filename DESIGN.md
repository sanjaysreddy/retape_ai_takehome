# Settlement Feasibility Engine — Low-Level Design Document

This document describes the internal architecture and decision logic of the
settlement feasibility engine implemented in `feasibility/engine.py`.

---

## 1. System Pipeline Overview

```
                       ┌───────────────────────────────┐
                       │ evaluate_offer(client, offer) │
                       └───────────────┬───────────────┘
                                       │
           ┌───────────────────────────┴───────────────────────────┐
           ▼                                                       ▼
┌──────────────────────┐                                 ┌───────────────────┐
│   Feasible Path      │                                 │  Infeasible Path  │
└──────────┬───────────┘                                 └─────────┬─────────┘
           │                                                       │
 ┌─────────┴─────────────────────────┐                   ┌─────────┴─────────┐
 ▼                                   ▼                   ▼                   ▼
Step 1: Timeline & Bounds      Step 2: Vectors     Step 4A: Lump Sum   Step 4B: Increment
k in [1..k_max]                [p1..pk] by shape   Binary Search L     Binary Search X
                               (even/balloon/stair) Check 65% limit    Check 40% limit
                                     │
                                     ▼
                       Step 3: Escrow Simulator
                       Same-day credit ordering
                       Deduct mandatory debits
                       Greedily collect program fee
                                     │
                                     ▼
                       Objective Ranking
                       Rank by front-loaded fee
                       (Date 1 fee -> date-by-date -> min k)
```

---

## 2. Step 1 — Timeline & Term Bounds Calculation

### Cadence Dates
Generate monthly payment dates starting at `first_payment_date` through
`last_draft_date` (the horizon). Let N be the count of available cadence dates.

If `first_payment_date` is omitted, it defaults to the end of the month of
`first_draft_date` (using the helper `default_first_payment_date`).

### Term Cap
```
k_max = min(N, max_payments, max_terms)
```
Candidate term lengths range from k = 1 up to k_max. The engine iterates over
every k in this range.

### Candidate Ranking Waterfall
Among all valid feasible schedules across tested term lengths:

1. **Primary Metric — Date 1 Program Fee:**
   Rank schedules by the amount of program fee collected on the first creditor
   payment date. Higher fee on Date 1 ranks higher.

2. **First Tie-Breaker — Chronological Fee Collection:**
   If two schedules collect the same fee on Date 1, compare date-by-date from
   Date 2 onward. The schedule that collects fees earlier or higher on
   subsequent dates ranks higher.

3. **Second Tie-Breaker — Shorter Duration:**
   If fee collection profiles are identical across all dates, select the
   schedule with fewer payment terms k (finishes paying the creditor sooner).

---

## 3. Step 2 — Creditor Payment Vector Generation

### Scope
Shape rules (`even`, `balloon`, `staircase`) apply **exclusively to
`creditor_payment_cents`**. Bank fees and program fees are tracked separately
and are never part of the payment shape.

### Minimum Floor Vector (M)
For candidate term k, build a floor vector M of length k. Each position's floor
is the maximum of three components:

```
m_i = max(min_payment_cents, token_pay_rule, applicable_tier)
```

- **Base minimum:** `min_payment_cents` applies to every position.
- **Token pay rule:** At most `max_token_pays` payments may sit exactly at
  `min_payment_cents`. Once that count is reached, every subsequent payment
  must strictly exceed it (floor bumps to `min_payment_cents + 1`).
- **Tier rules:** If position i (1-based) is >= `from_payment_number`, the
  floor is raised to at least `tier_min_cents`.

**Instant elimination:** If `sum(M) > offer_total_cents`, term length k cannot
produce a valid schedule and is discarded immediately without simulation.

### Shape Flag Priority (Mutually Exclusive)

**Priority 1 — `even_pays = true` (shape: `"even"`)**
- Base payment = `floor(offer_total / k)`
- Remainder R = `offer_total % k` is distributed as +1 cent to the **latest**
  R payments. This keeps the sequence non-decreasing (Constraint 7).
- `max_segments` is ignored.

**Priority 2 — `is_ballooning_allowed = true` (shape: `"balloon"`)**
- Early payments p_1 through p_{k-1} are set to their position floors.
- Final payment p_k = `offer_total - sum(p_1..p_{k-1})`.
- The final payment must be >= p_{k-1} (non-decreasing) and >= its floor.
- `max_segments` is ignored.

**Priority 3 — Neither set (shape: `"staircase"`)**
- Start from the minimum floor vector M.
- Unallocated extra debt E = `offer_total - sum(M)`.
- Distribute E across one or more step points by adding E evenly from a
  chosen step index onward.
- Enforce non-decreasing order (p_1 <= p_2 <= ... <= p_k).
- Enforce at most `max_segments` distinct payment amounts.

The economic intuition: keeping creditor payments as low as the rules allow
early on leaves more cash in the escrow account for greedy program fee
collection. Balloon achieves this most aggressively; staircase is a middle
ground.

---

## 4. Step 3 — Escrow Cash Flow Simulation & Fee Allocation

### Simulation Scope
Process all ledger and scheduled entries chronologically up to the horizon
(`last_draft_date`).

### Same-Day Ordering
On any date where both credits and debits occur, **credits are applied before
debits**. This allows a client draft and a creditor payment landing on the same
date to be feasible as long as the draft amount covers the payment.

### Mandatory Outflows
On each creditor payment date D_i, deduct:
```
creditor_payment + bank_fee_cents
```

### Greedy Program Fee Collection
After mandatory outflows, any remaining surplus on date D is taken as program
fee up to the uncollected remainder:
```
fee_today = min(uncollected_program_fee, balance - mandatory_outflows)
```
Fee collection is front-loaded: as much fee as possible is collected as early
as possible.

### Feasibility Check
If the running balance drops below zero at any point during the simulation, the
candidate plan is **infeasible** and is discarded.

### Success Criteria
- Running balance >= 0 at every date.
- 100% of the total program fee is collected on or before the horizon date.

---

## 5. Step 4 — Part 2 Infeasibility Solver

When no feasible plan exists under the client's current ledger, two independent
extra-funding options are computed.

### Lump Sum (L)
A single one-time deposit added to the escrow on a chosen date.

- **Outer loop:** Iterate over all candidate dates (client draft dates, cadence
  dates) that are <= the horizon.
- **Inner binary search:** For each candidate date, binary search over integer
  cents [0, upper_bound] to find the minimum L such that a feasible plan exists.
- **Selection:** Choose the smallest L across all candidate dates. Ties are
  broken by the earlier date (an earlier deposit is weakly more useful).
- **Guardrail:** `L <= round(0.65 * offer_total_cents)`. If L exceeds this,
  `within_guardrail` is set to `false` with an explicit reason string.

### Monthly Increment (X)
A uniform addition to every future client draft (all drafts dated after
`as_of_date`).

- **Binary search:** Find the minimum X such that increasing every future draft
  by X makes a feasible plan exist.
- **Reporting:** The count of affected drafts N_future_drafts is reported.
- **Guardrail:** `X <= max(10000 cents, round(0.40 * draft_amount_cents))`. If
  X exceeds this, `within_guardrail` is set to `false` with an explicit reason.

### Why Binary Search Is Valid
Feasibility is monotonically non-decreasing with respect to extra funds. Adding
more money (larger L or X) can never make a previously feasible plan infeasible.
This makes binary search over integer cents correct and efficient.

---

## 6. Key Implementation Decisions

| Decision | Rationale |
|---|---|
| Round-half-up via `math.floor(x + 0.5)` | Python's `round()` uses banker's rounding (half-to-even). The assignment requires round-half-up explicitly. |
| Loop over all k from 1 to k_max | Exhaustive search ensures we find the globally optimal plan, not just a locally valid one. |
| Greedy fee allocation on each date | Maximizes front-loading by taking as much fee as possible on every cadence date before the surplus carries forward. |
| Committed ledger debits are immutable | Debit entries in the ledger represent previously settled debts and must be respected as fixed outflows. |
| Fee-only months incur no bank fee | Bank fee is tied strictly to creditor payments, per the assignment spec (Constraint 5). |
