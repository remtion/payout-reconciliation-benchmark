# Free Cases — MIT

These five clean-room cases are the free public subset of **Agent Payout
Reconciliation Benchmark v1**. They are authored from scratch with synthetic
addresses, synthetic transaction hashes and synthetic amounts. No third-party
ledger row, answer text or wallet list is copied.

| Case | Category | What it catches | Expected |
|---|---|---|---|
| `PRB-F01` | `missing_proof` | A ledger row marked paid without a transaction hash | `HOLD` / `NEEDS_REVIEW` |
| `PRB-F02` | `fee_net_accounting` | Clean single payment: gross − 15% fee = net, matching the Base transfer | `CLEAN` / `CLEAN` |
| `PRB-F03` | `aggregated_payout` | Four rows share one aggregated transfer; sum matches, individual attribution is not proven | `CLEAN` / `CLEAN` (aggregate-only finding) |
| `PRB-F04` | `duplicate_ledger` | One payment is booked twice in the ledger | `RECONCILE` / `NEEDS_RECONCILE` |
| `PRB-F05` | `misdirected_transfer` | Confirmed transfer paid a different recipient than the ledger payee | `DISPUTE` / `DISPUTED` |

## Files

- `cases.jsonl` — cases with `scenario` and `expected` (used by `runner.py`)
- `cases.json` — same cases as a JSON array
- `expected_verdicts.json` — `case_id -> expected` map

## Run

```bash
python3 runner.py --cases free-cases/cases.jsonl
```

License: MIT (see the root `LICENSE`). Not affiliated with any third-party
platform named in the benchmark documentation.
