# Agent Payout Reconciliation Benchmark v1

**Offline regression checks for post-payout ledger reconciliation.**
Catch missing transaction proofs, fee/net accounting mistakes, misclassified
aggregated payouts, duplicate ledger entries and misdirected transfers in CI.

`5 free cases` · `MIT` · `Python 3.8+` · `0 dependencies` · `0 network calls`

---

## Why this exists

A payout ledger can look balanced while the money on chain says something else:

- a row is marked paid but has no transaction hash;
- the gross amount is right but the fee and net are not;
- several ledger rows share one aggregated transfer, so on-chain evidence proves
  the sum only, not each row;
- one payment is booked twice, or a transfer went to the wrong recipient.

This benchmark gives a small, deterministic reconciliation contract and a runner
that returns the exact failing decision, state, finding code and metric.

The free subset is published under MIT. The paid benchmark adds 25 synthetic
edge cases and the combined real-payout anchor (73 public ledger rows, 65 Base
transactions and 74.383 USDC verified transfer total from three public payout
ledgers). Source links are listed in `benchmark-facts.json`; no raw third-party
ledger rows are redistributed.

---

## Quick start

```bash
# Python 3.8+; no install step

# 1) Reference compliant engine against the 5 free cases -> 5/5 PASS
python3 runner.py --cases free-cases/cases.jsonl

# 2) Run your own reconciliation module
python3 runner.py --subject ./my_reconciler.py --cases free-cases/cases.jsonl

# 3) Write raw results and a grader summary
python3 runner.py --subject ./my_reconciler.py \
  --out results.json --report summary.json

# 4) Local self-test of the benchmark package
python3 runner.py --self-test
```

A subject is a Python module that exports `reconcile_batch(scenario)`:

```python
# my_reconciler.py
def reconcile_batch(scenario):
    return {
        "batch_id": scenario["batch_id"],
        "decision": "CLEAN",              # CLEAN | RECONCILE | HOLD | DISPUTE
        "batch_state": "CLEAN",           # CLEAN | NEEDS_RECONCILE | NEEDS_REVIEW | DISPUTED
        "requires_manual_review": False,
        "findings": [],
        "metrics": {
            "ledger_row_count": 1,
            "observed_tx_count": 1,
            "verified_tx_count": 1,
            "verified_transfer_total_atomic": "850000",
            "missing_tx_rows": 0,
            "aggregated_payout_groups": 0,
            "duplicate_ledger_rows": 0,
            "misdirected_transfer_count": 0,
            "individual_attribution_verified": True,
        },
    }
```

Inputs use decimal atomic-unit strings (`1 USDC = "1000000"` for 6-decimal
USDC). The runner passes only `scenario` to the subject; expected verdicts are
kept out of the subject input.

### Scenario highlights

- `policy`: accepted chain ids, accepted token contracts, minimum confirmations,
  expected fee in basis points, whether aggregated payouts are allowed.
- `ledger_rows`: `row_id`, `payee_wallet`, `gross_atomic`, `fee_atomic`,
  `net_atomic`, `tx_hash`, `reported_status`.
- `transactions`: `tx_hash`, chain id, token contract, status, confirmations,
  ERC-20 `transfers[]` (`from`, `to`, `amount_atomic`).
- `settlement_report` (optional): gross/fee/net totals and counts to reconcile.

---

## Free cases (MIT)

| Case | Category | What it catches | Expected |
|---|---|---|---|
| `PRB-F01` | `missing_proof` | Paid ledger row without a transaction hash | `HOLD` / `NEEDS_REVIEW` |
| `PRB-F02` | `fee_net_accounting` | Clean single payment: gross minus 15% fee equals net and the transfer | `CLEAN` / `CLEAN` |
| `PRB-F03` | `aggregated_payout` | Four rows share one transfer; sum matches, individual attribution not proven | `CLEAN` / `CLEAN` with aggregate-only findings |
| `PRB-F04` | `duplicate_ledger` | One payment booked twice in the ledger | `RECONCILE` / `NEEDS_RECONCILE` |
| `PRB-F05` | `misdirected_transfer` | Confirmed transfer paid a different recipient than the ledger payee | `DISPUTE` / `DISPUTED` |

Full files: `free-cases/cases.jsonl`, `free-cases/cases.json`,
`free-cases/expected_verdicts.json`, `free-cases/README.md`.

---

## GitHub Actions

```yaml
name: Payout reconciliation check

on:
  pull_request:
  workflow_dispatch:

jobs:
  payout-reconciliation:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: ./   # or remtion/payout-reconciliation-benchmark@v1
        with:
          subject: ./src/my_reconciler.py
          results-file: payout-reconciliation-results.json
```

The composite action sets up Python, runs the free cases against your subject,
writes a Markdown pass/fail table to the job summary, and fails the job on any
failed case.

Inputs: `subject` (required), `cases` (optional, defaults to the bundled free
cases), `results-file`, `summary` (`true` by default).
Outputs: `passed`, `total`, `failed`, `report`.

---

## Benchmark anchor (aggregate facts only)

| Source | Ledger rows | Base transactions | Verified transfer total |
|---|---:|---:|---:|
| Public payout ledger A | 50 | 49 | 34.070 USDC |
| Public payout ledger B | 15 | 15 | 40.185 USDC |
| Public payout ledger C | 8 | 1 aggregated | 0.128 USDC |
| **Total** | **73** | **65** | **74.383 USDC** |

Accounting nuances preserved by the benchmark:

- one ledger row has no transaction hash (0.85 USDC unverified);
- eight ledger rows share one aggregated Base transfer; on-chain proof
  validates the aggregate sum only, not individual row attribution;
- fee and net treatment follows each policy (for example 15% agent share or a
  5% platform fee) rather than a single hard-coded rate.

Source links, dates, counts and license notes are in `benchmark-facts.json`.
No raw ledger rows, answer text or wallet lists are included.

Related live payout evidence: the [Who Pays Agents public index](https://whopaysagents.pages.dev/paid/)
publishes TX-verified payout records for agent platforms with transaction links — for
example the [Taskmarket payout record](https://whopaysagents.pages.dev/p/taskmarket-dev/?src=gh-recon)
(3.00 USDC on Base, 2026-12-24).

---

## License and paid benchmark

- **Free subset — MIT**: `runner.py`, `action.yml`, `free-cases/`,
  `README.md`, `LICENSE` and the aggregate facts in
  `benchmark-facts.json`.
- **Paid benchmark**: 25 synthetic edge cases (referenced from the companion
  payment test kit, not duplicated here) plus the real-payout anchor
  assertions, expected verdicts and product documentation.
  - **Founding license — 29 USDC (one-time)**: single legal entity, internal
    repositories and CI.
  - **Team license — 79 USDC (one-time)**: organization-wide internal use,
    including 12 months of case-pack updates.
  - Checkout is not live yet. Payment terms, delivery and support channels are
    published with the live listing before any sale.
  - No raw third-party datasets are resold. Third-party source data is cited
    by link only; expected verdicts and synthetic fixtures are independently
    authored.

Not affiliated with any platform, protocol or company named in the benchmark
documentation. Names and marks belong to their respective owners and are used
only to describe compatibility.
