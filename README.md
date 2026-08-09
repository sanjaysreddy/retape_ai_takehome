# Settlement Feasibility & Fee Engine — Take-home

Welcome, and thanks for taking the time. The full problem is in
[`ASSIGNMENT.md`](./ASSIGNMENT.md). This README is just orientation.

## The task in one line

Given a client's escrow account, a settlement offer, and a creditor's rules,
decide whether the offer is affordable (and schedule it, collecting our fee as
early as allowed) or — if not — compute the minimum extra funding needed.

## Setup

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
```

## Layout

```
hiring_takehome/
├── ASSIGNMENT.md            # full specification — read this
├── feasibility/
│   ├── models.py            # data models, JSON loaders, date/EOM helpers (provided)
│   └── engine.py            # >>> implement evaluate_offer here <<< (+ Result shape)
├── cases/                   # four example cases (client.json / offer.json / creditor_rules.json)
│   ├── case1_feasible_even
│   ├── case2_infeasible_minima
│   ├── case3_balloon
│   └── case4_tiers
├── tests/
│   ├── test_smoke.py        # scaffolding sanity tests (pass out of the box)
│   └── test_cases.py        # example expectations — make these pass, then add your own
├── run.py                   # python run.py cases/<case>
└── requirements.txt
```

## Run

```bash
# evaluate a single case (prints the Result as JSON)
python run.py cases/case1_feasible_even

# tests
pytest -q
```

Out of the box, `tests/test_smoke.py` passes and `tests/test_cases.py` fails —
the latter is your target. Go beyond those four cases with your own tests.

## What to submit

Your implementation, your tests, and a short README section describing:
- your approach and the alternatives you considered,
- **your interpretation of the payment shapes** (even / staircase / balloon — we
  left these loosely defined on purpose),
- assumptions you made, and known edge cases / limitations.

Budget ~5–6 hours. Prefer a correct, well-tested core over breadth. When in
doubt, write down your assumption and keep going.

---

## Submission

### Approach

The engine in `feasibility/engine.py` is built as a deterministic 4-step pipeline:

**Step 1 — Timeline & Term Bounds**
Generate monthly cadence dates from `first_payment_date` through `last_draft_date`. Cap the number of candidate terms:
```
k_max = min(N, max_payments, max_terms)
```
Iterate over all term lengths k from 1 to k_max.

**Step 2 — Creditor Payment Vector Generation**
For each k, build a minimum floor vector M where each position's floor is the max of: base `min_payment_cents`, the token pay rule (once `max_token_pays` payments have been placed at the base minimum, future payments must strictly exceed it), and any applicable tier step-up. Then generate valid payment vectors based on the active shape flag (see below).

**Step 3 — Escrow Cash Flow Simulation & Greedy Fee Allocation**
Simulate the escrow account chronologically. On each date, credits land before debits (same-day ordering). Mandatory outflows on creditor payment dates are: creditor payment + bank fee. After mandatory outflows, any surplus is greedily taken as program fee up to the remaining uncollected amount. If balance goes negative at any point, the candidate is infeasible.

**Step 4 — Objective Ranking & Infeasibility Solver**
Among all feasible candidates, pick the one that collects the most program fee on Date 1 (primary), then chronologically date by date (first tie-breaker), then by shorter term k (second tie-breaker).

If no feasible plan exists, binary search finds the minimum Lump Sum L (one-time deposit) and minimum Monthly Increment X (uniform addition to every future draft), each evaluated against guardrails.

**Alternative considered:** A greedy single-pass approach (always pick the cheapest valid k) was considered but discarded — it does not guarantee front-loading the fee optimally across all candidate shapes and term lengths. The loop-over-k approach is more exhaustive but correct.

---

### Interpretation of Payment Shapes

Shape rules apply **exclusively to creditor payments**. Bank and program fees are handled separately. Shapes are evaluated in strict priority order:

**`even_pays = true` → shape: `"even"`**
Divide offer total as equally as possible across k payments. If not evenly divisible, the remainder cents are added one cent at a time to the *latest* payments, keeping the sequence non-decreasing. `max_segments` is ignored.

**`is_ballooning_allowed = true` → shape: `"balloon"`**
Early payments p_1 through p_{k-1} are set to their position floors (minimum allowed values). The final payment absorbs the entire remaining balance. This keeps early outflows small, freeing up cash for fee collection early. `max_segments` is ignored.

**Neither set → shape: `"staircase"`**
Start from the minimum floor vector M. Distribute any remaining debt (offer_total - sum(M)) across step points, subject to non-decreasing order and at most `max_segments` distinct payment levels. With `max_segments=1`, all payments must be identical — a flat staircase.

The economic intuition: by keeping creditor payments low early, we leave more cash free in the escrow account for greedy program fee collection. The balloon shape exploits this most aggressively; the staircase gives a middle ground.

Token pays and tiers interact with balloons naturally — the prefix of a balloon uses the same floor logic (capped by `max_token_pays` and tier step-ups), and the final payment must be >= the last prefix payment (non-decreasing).

---

### Assumptions

1. **Front-loaded fee is the objective.** The ranking waterfall is: highest fee on Date 1 first, then earlier fee collection date by date, then shorter duration k.

2. **Same-day credit ordering.** Draft credits landing on date D are applied before any debits on the same date. This allows a draft and a creditor payment on the same day to be feasible as long as the credit covers the debit.

3. **Fee-only months carry no bank fee.** A cadence date that carries only program fee (no creditor payment) incurs zero bank fee. Bank fee is strictly per creditor payment date.

4. **Program fee cannot be collected before the first creditor payment date.** The same date is allowed.

5. **Round-half-up for all money calculations.** Python's default `round()` uses banker's rounding (half-to-even), which would give wrong results on 0.5-cent values. We use `math.floor(x + 0.5)` explicitly.

6. **Committed ledger debits are fixed.** Debit entries in the client ledger from previously settled debts are treated as immovable outflows. The engine never modifies or skips them.

7. **Binary search is valid for Part 2.** Feasibility is monotonically non-decreasing as L or X increases (more money is always weakly better). Binary search over integer cents finds the exact minimum.

---

### Known Edge Cases & Limitations

- **Horizon is inclusive.** Payments and fees scheduled on `last_draft_date` itself are valid.
- **Zero program fee.** When `program_fee_pct = 0`, the engine produces a valid schedule with all `program_fee_cents = 0`.
- **k=1 single payment.** If the full offer total can be paid in one shot and the balance supports it, the engine returns a one-row schedule.
- **max_segments=1 with staircase.** Forces all k payments to be identical — equivalent in effect to even pays, but governed by staircase logic.
- **Guardrail violations are reported, not blocked.** When the minimum L or X exceeds the guardrail, the result still reports the amount along with `within_guardrail: false` and an explicit reason string.
- **No cross-creditor scheduling.** The engine evaluates one offer at a time. Inter-offer ordering is out of scope.

