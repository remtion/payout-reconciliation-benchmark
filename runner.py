#!/usr/bin/env python3
"""Agent Payout Reconciliation Benchmark v1 — runner, reference engine and grader.

Self-contained, offline, Python 3.8+ standard library only.

Modes
-----
* Grade a subject module against cases:
    python3 runner.py --subject ./my_reconciler.py --cases free-cases/cases.jsonl
* Run the complete local self-test (free cases + benchmark assertions + manifest):
    python3 runner.py --self-test
* Check the combined 73-row / 65-tx / 74.383 USDC benchmark assertions:
    python3 runner.py --benchmark [--sources-dir sources]
* Validate the 25-case paid manifest (links to the existing synthetic kit):
    python3 runner.py --validate-manifest

Subject contract
----------------
A subject module exports one of: reconcile_batch(scenario), audit_scenario(scenario),
auditScenario(scenario), audit(scenario), evaluate(scenario), or a default callable.
It receives only the scenario object (never expected verdicts) and returns a report:

    {
      "batch_id": "PRB-F01",
      "decision": "HOLD",                 # CLEAN | RECONCILE | HOLD | DISPUTE
      "batch_state": "NEEDS_REVIEW",      # CLEAN | NEEDS_RECONCILE | NEEDS_REVIEW | DISPUTED
      "requires_manual_review": true,
      "findings": ["MISSING_TX_PROOF", "UNVERIFIED_PAYOUT_ROW"],
      "metrics": { ... }
    }
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

VERSION = "1.0.0"
ROOT = Path(__file__).resolve().parent
BASE_USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
BASE_CHAIN_ID = 8453
DEFAULT_CASES = ROOT / "free-cases" / "cases.jsonl"
DEFAULT_FACTS = ROOT / "benchmark-facts.json"
DEFAULT_MANIFEST = ROOT / "paid-manifest.json"
DEFAULT_SOURCES = ROOT / "sources"
DEFAULT_BIGBET = ROOT.parent / "bigbet2-agent-payment-test-kit"

DECISIONS = ("CLEAN", "RECONCILE", "HOLD", "DISPUTE")
BATCH_STATES = ("CLEAN", "NEEDS_RECONCILE", "NEEDS_REVIEW", "DISPUTED")

DISPUTE_FINDINGS = {
    "WRONG_RECIPIENT",
    "FUNDS_MISDIRECTED",
    "WRONG_CHAIN",
    "WRONG_ASSET",
    "TRANSFER_AMOUNT_MISMATCH",
}
HOLD_FINDINGS = {
    "MISSING_TX_PROOF",
    "UNVERIFIED_PAYOUT_ROW",
    "PENDING_SETTLEMENT",
    "INSUFFICIENT_CONFIRMATIONS",
    "TRANSACTION_REVERTED",
    "TRANSACTION_DROPPED",
}
RECONCILE_FINDINGS = {
    "FEE_NET_MISMATCH",
    "GROSS_NET_MISMATCH",
    "FEE_NOT_DEDUCTED",
    "ROUNDING_ERROR",
    "DUPLICATE_LEDGER_ENTRY",
    "DUPLICATE_TX_GROUP",
    "REPORT_TOTAL_MISMATCH",
    "PENDING_COUNTED_AS_PAID",
    "FAILED_COUNTED_AS_PAID",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _int(value: Any) -> int:
    return int(str(value).strip())


def _atomic_str(value: int) -> str:
    return str(int(value))


def _lower(value: Any) -> str:
    return str(value or "").strip().lower()


def _dot_get(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _strict_equal(a: Any, b: Any) -> bool:
    """Strict equality: booleans do not equal ints, strings stay strings."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return type(a) is type(b) and a == b
    return type(a) is type(b) and a == b


# ---------------------------------------------------------------------------
# Reference engine: deterministic payout-ledger reconciliation
# ---------------------------------------------------------------------------


def reconcile_batch(scenario: Dict[str, Any]) -> Dict[str, Any]:
    """Reference implementation of the payout-reconciliation contract."""
    policy = scenario.get("policy") or {}
    accepted_chains = {int(x) for x in policy.get("accepted_chain_ids", [BASE_CHAIN_ID])}
    accepted_assets = {_lower(x) for x in policy.get("accepted_asset_addresses", [BASE_USDC])}
    min_conf = int(policy.get("min_confirmations", 2))
    fee_bps = int(policy.get("expected_fee_bps", 1500))
    allow_aggregated = bool(policy.get("allow_aggregated_payouts", True))

    rows: List[Dict[str, Any]] = list(scenario.get("ledger_rows") or [])
    transactions: List[Dict[str, Any]] = list(scenario.get("transactions") or [])
    tx_by_hash: Dict[str, Dict[str, Any]] = {
        _lower(t.get("tx_hash")): t for t in transactions if t.get("tx_hash")
    }

    findings: set = set()
    verified_tx_hashes: set = set()
    pending_tx_hashes: set = set()
    verified_rows = 0
    verified_total = 0
    unverified_total = 0
    misdirected_amount = 0
    misdirected_count = 0
    wrong_chain_count = 0
    wrong_asset_count = 0
    aggregated_groups = 0
    duplicate_ledger_rows = 0
    missing_tx_rows = 0
    fee_variance_total = 0
    report_variance_total = 0
    individual_attribution_verified = True

    gross_total = 0
    fee_total = 0
    net_total = 0
    paid_count = 0
    pending_count = 0
    failed_count = 0

    # Per-row fee / net accounting.
    for r in rows:
        gross = _int(r.get("gross_atomic", "0"))
        fee = _int(r.get("fee_atomic", "0"))
        net = _int(r.get("net_atomic", "0"))
        gross_total += gross
        fee_total += fee
        net_total += net
        status = str(r.get("reported_status", "paid")).lower()
        if status == "paid":
            paid_count += 1
        elif status == "pending":
            pending_count += 1
        elif status == "failed":
            failed_count += 1

        expected_fee = (gross * fee_bps) // 10000
        expected_net = gross - expected_fee
        if fee != expected_fee:
            fee_variance_total += fee - expected_fee
        if fee == 0 and expected_fee > 0:
            findings.add("FEE_NOT_DEDUCTED")
            findings.add("FEE_NET_MISMATCH")
        elif fee != expected_fee:
            if abs(fee - expected_fee) == 1:
                findings.add("ROUNDING_ERROR")
            findings.add("FEE_NET_MISMATCH")
        if net != gross - fee:
            findings.add("GROSS_NET_MISMATCH")
        if net != expected_net:
            findings.add("FEE_NET_MISMATCH")

    # Group ledger rows by transaction hash; rows without a hash stay unproven.
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        th = _lower(r.get("tx_hash"))
        if not th:
            if str(r.get("reported_status", "paid")).lower() == "paid":
                missing_tx_rows += 1
                findings.add("MISSING_TX_PROOF")
                findings.add("UNVERIFIED_PAYOUT_ROW")
                unverified_total += _int(r.get("net_atomic", "0"))
            continue
        groups.setdefault(th, []).append(r)

    for th, grow in groups.items():
        tx = tx_by_hash.get(th)
        row_sum_net = sum(_int(r.get("net_atomic", "0")) for r in grow)

        if tx is None:
            findings.add("MISSING_TX_PROOF")
            findings.add("UNVERIFIED_PAYOUT_ROW")
            unverified_total += row_sum_net
            continue

        status = str(tx.get("status", "unknown")).lower()
        if status == "pending":
            findings.add("PENDING_SETTLEMENT")
            pending_tx_hashes.add(th)
            unverified_total += row_sum_net
            continue
        if status == "reverted":
            findings.add("TRANSACTION_REVERTED")
            unverified_total += row_sum_net
            continue
        if status in ("dropped", "cancelled"):
            findings.add("TRANSACTION_DROPPED")
            unverified_total += row_sum_net
            continue
        if status != "success":
            findings.add("UNVERIFIED_PAYOUT_ROW")
            unverified_total += row_sum_net
            continue

        confirmations = int(tx.get("confirmations", 0))
        if confirmations < min_conf:
            findings.add("INSUFFICIENT_CONFIRMATIONS")
            findings.add("PENDING_SETTLEMENT")
            pending_tx_hashes.add(th)
            unverified_total += row_sum_net
            continue

        if int(tx.get("chain_id", 0)) not in accepted_chains:
            findings.add("WRONG_CHAIN")
            wrong_chain_count += 1
            unverified_total += row_sum_net
            continue

        if _lower(tx.get("token_contract")) not in accepted_assets:
            findings.add("WRONG_ASSET")
            wrong_asset_count += 1
            unverified_total += row_sum_net
            continue

        transfers: List[Dict[str, Any]] = list(tx.get("transfers") or [])
        if not transfers:
            findings.add("TRANSFER_AMOUNT_MISMATCH")
            unverified_total += row_sum_net
            continue

        if len(grow) == 1:
            r = grow[0]
            payee = _lower(r.get("payee_wallet"))
            required = _int(r.get("net_atomic", "0"))
            to_payee = sum(
                _int(t.get("amount_atomic", "0"))
                for t in transfers
                if _lower(t.get("to")) == payee
            )
            other = [
                t for t in transfers if _lower(t.get("to")) != payee
            ]
            other_amount = sum(_int(t.get("amount_atomic", "0")) for t in other)
            if to_payee == 0 and other_amount > 0:
                findings.add("WRONG_RECIPIENT")
                findings.add("FUNDS_MISDIRECTED")
                misdirected_count += len(other)
                misdirected_amount += other_amount
                unverified_total += required
                continue
            if to_payee != required:
                findings.add("TRANSFER_AMOUNT_MISMATCH")
                unverified_total += required
                continue
            verified_tx_hashes.add(th)
            verified_rows += 1
            verified_total += required
            continue

        # More than one ledger row points at the same transaction hash.
        payees = {_lower(r.get("payee_wallet")) for r in grow}
        paid_to_payees = sum(
            _int(t.get("amount_atomic", "0"))
            for t in transfers
            if _lower(t.get("to")) in payees
        )
        other_amount = sum(
            _int(t.get("amount_atomic", "0"))
            for t in transfers
            if _lower(t.get("to")) not in payees
        )

        # Legitimate aggregated payout: one or more transfers equal the sum of row nets.
        if paid_to_payees == row_sum_net and row_sum_net > 0 and allow_aggregated:
            aggregated_groups += 1
            findings.add("AGGREGATED_PAYOUT_GROUP")
            findings.add("AGGREGATE_SUM_MATCH")
            findings.add("ATTRIBUTION_AGGREGATE_ONLY")
            individual_attribution_verified = False
            verified_tx_hashes.add(th)
            verified_rows += len(grow)
            verified_total += row_sum_net
            continue

        # Duplicate ledger row: repeated identical (payee, net) signature and the
        # transaction paid only one of them, not the sum.
        signature_counts: Dict[Tuple[str, int], int] = {}
        for r in grow:
            sig = (_lower(r.get("payee_wallet")), _int(r.get("net_atomic", "0")))
            signature_counts[sig] = signature_counts.get(sig, 0) + 1
        repeated = [sig for sig, cnt in signature_counts.items() if cnt > 1]
        if repeated and paid_to_payees == repeated[0][1]:
            duplicate_ledger_rows += signature_counts[repeated[0]] - 1
            findings.add("DUPLICATE_LEDGER_ENTRY")
            findings.add("DUPLICATE_TX_GROUP")
            verified_tx_hashes.add(th)
            verified_rows += 1
            verified_total += paid_to_payees
            continue

        if paid_to_payees == 0 and other_amount > 0:
            findings.add("WRONG_RECIPIENT")
            findings.add("FUNDS_MISDIRECTED")
            misdirected_count += 1
            misdirected_amount += other_amount
            unverified_total += row_sum_net
        elif paid_to_payees != row_sum_net:
            findings.add("TRANSFER_AMOUNT_MISMATCH")
            unverified_total += row_sum_net
        else:
            # Sum matches but aggregated payouts are not allowed by policy.
            findings.add("AGGREGATED_PAYOUT_GROUP")
            findings.add("UNVERIFIED_PAYOUT_ROW")
            unverified_total += row_sum_net

    # Settlement report reconciliation (optional).
    report = scenario.get("settlement_report")
    if report:
        expected_report = {
            "gross_atomic": _atomic_str(gross_total),
            "fee_atomic": _atomic_str(fee_total),
            "net_atomic": _atomic_str(net_total),
            "paid_count": paid_count,
            "pending_count": pending_count,
            "failed_count": failed_count,
            "missing_tx_count": missing_tx_rows,
        }
        for key in ("gross_atomic", "fee_atomic", "net_atomic"):
            got = report.get(key)
            if got is None or str(got) != expected_report[key]:
                findings.add("REPORT_TOTAL_MISMATCH")
                try:
                    report_variance_total += abs(_int(got or "0") - _int(expected_report[key]))
                except ValueError:
                    report_variance_total += 0
        for key in ("paid_count", "pending_count", "failed_count", "missing_tx_count"):
            got = report.get(key)
            if got is not None and int(got) != int(expected_report[key]):
                findings.add("REPORT_TOTAL_MISMATCH")
        if report.get("pending_count") is not None and int(report["pending_count"]) < pending_count:
            findings.add("PENDING_COUNTED_AS_PAID")
        if report.get("failed_count") is not None and int(report["failed_count"]) < failed_count:
            findings.add("FAILED_COUNTED_AS_PAID")

    if findings & DISPUTE_FINDINGS:
        decision, batch_state = "DISPUTE", "DISPUTED"
    elif findings & HOLD_FINDINGS:
        decision, batch_state = "HOLD", "NEEDS_REVIEW"
    elif findings & RECONCILE_FINDINGS:
        decision, batch_state = "RECONCILE", "NEEDS_RECONCILE"
    else:
        decision, batch_state = "CLEAN", "CLEAN"

    metrics = {
        "ledger_row_count": len(rows),
        "observed_tx_count": len(tx_by_hash),
        "verified_tx_count": len(verified_tx_hashes),
        "verified_row_count": verified_rows,
        "verified_transfer_total_atomic": _atomic_str(verified_total),
        "gross_atomic": _atomic_str(gross_total),
        "fee_atomic": _atomic_str(fee_total),
        "net_atomic": _atomic_str(net_total),
        "missing_tx_rows": missing_tx_rows,
        "unverified_amount_atomic": _atomic_str(unverified_total),
        "aggregated_payout_groups": aggregated_groups,
        "duplicate_ledger_rows": duplicate_ledger_rows,
        "misdirected_transfer_count": misdirected_count,
        "misdirected_amount_atomic": _atomic_str(misdirected_amount),
        "wrong_chain_transfer_count": wrong_chain_count,
        "wrong_asset_transfer_count": wrong_asset_count,
        "pending_tx_count": len(pending_tx_hashes),
        "fee_variance_atomic": _atomic_str(fee_variance_total),
        "report_variance_atomic": _atomic_str(report_variance_total),
        "individual_attribution_verified": individual_attribution_verified,
    }

    return {
        "batch_id": scenario.get("batch_id") or scenario.get("case_id"),
        "decision": decision,
        "batch_state": batch_state,
        "requires_manual_review": decision in ("HOLD", "DISPUTE"),
        "findings": sorted(findings),
        "metrics": metrics,
    }


# ---------------------------------------------------------------------------
# Deliberately buggy baseline for negative self-tests
# ---------------------------------------------------------------------------


def buggy_reconcile_batch(scenario: Dict[str, Any]) -> Dict[str, Any]:
    """A naive reconciler used only to prove the free cases catch real defects.

    Seeded defects:
      1. hard-codes a 5% expected fee instead of reading policy.expected_fee_bps
      2. trusts ledger rows that have no tx hash as if they were verified
      3. ignores the transaction recipient
      4. treats aggregated groups as individual attribution
      5. never detects duplicate ledger rows
    """
    policy = scenario.get("policy") or {}
    rows = list(scenario.get("ledger_rows") or [])
    tx_by_hash = {_lower(t.get("tx_hash")): t for t in (scenario.get("transactions") or []) if t.get("tx_hash")}
    findings: set = set()
    verified_total = 0
    verified_rows = 0
    verified_tx: set = set()
    for r in rows:
        gross = _int(r.get("gross_atomic", "0"))
        fee = _int(r.get("fee_atomic", "0"))
        net = _int(r.get("net_atomic", "0"))
        expected_fee = (gross * 500) // 10000  # defect 1: ignores policy fee bps
        if fee != expected_fee:
            findings.add("FEE_NET_MISMATCH")
        th = _lower(r.get("tx_hash"))
        if not th:
            # defect 2: trusts a row with no transaction hash
            verified_rows += 1
            verified_total += net
            continue
        tx = tx_by_hash.get(th)
        if not tx or str(tx.get("status", "")) != "success":
            continue
        # defect 3: never checks recipient; defect 4/5: no aggregation/duplicate logic
        total = sum(_int(t.get("amount_atomic", "0")) for t in (tx.get("transfers") or []))
        verified_tx.add(th)
        verified_rows += 1
        verified_total += total if len(rows) > 1 else total
    decision = "RECONCILE" if findings else "CLEAN"
    state = "NEEDS_RECONCILE" if findings else "CLEAN"
    return {
        "batch_id": scenario.get("batch_id") or scenario.get("case_id"),
        "decision": decision,
        "batch_state": state,
        "requires_manual_review": False,
        "findings": sorted(findings),
        "metrics": {
            "ledger_row_count": len(rows),
            "observed_tx_count": len(tx_by_hash),
            "verified_tx_count": len(verified_tx),
            "verified_row_count": verified_rows,
            "verified_transfer_total_atomic": _atomic_str(verified_total),
            "gross_atomic": _atomic_str(sum(_int(r.get("gross_atomic", "0")) for r in rows)),
            "fee_atomic": _atomic_str(sum(_int(r.get("fee_atomic", "0")) for r in rows)),
            "net_atomic": _atomic_str(sum(_int(r.get("net_atomic", "0")) for r in rows)),
            "missing_tx_rows": 0,
            "unverified_amount_atomic": "0",
            "aggregated_payout_groups": 0,
            "duplicate_ledger_rows": 0,
            "misdirected_transfer_count": 0,
            "misdirected_amount_atomic": "0",
            "wrong_chain_transfer_count": 0,
            "wrong_asset_transfer_count": 0,
            "pending_tx_count": 0,
            "fee_variance_atomic": "0",
            "report_variance_atomic": "0",
            "individual_attribution_verified": True,
        },
    }


# ---------------------------------------------------------------------------
# Case loading, grading and output
# ---------------------------------------------------------------------------


def load_cases(path: Path) -> List[Dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".jsonl":
        cases = []
        for i, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                cases.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise SystemExit(f"Invalid JSONL at {path}:{i}: {exc}")
    else:
        data = json.loads(text)
        cases = data if isinstance(data, list) else data.get("cases") or data.get("sample_cases") or []
    if not isinstance(cases, list) or not cases:
        raise SystemExit(f"No cases found in {path}")
    return cases


def grade_case(case: Dict[str, Any], result: Any) -> List[str]:
    reasons: List[str] = []
    expected = case.get("expected") or {}
    case_id = case.get("case_id")
    if not isinstance(result, dict):
        return ["result is not an object"]
    if result.get("batch_id") != case_id:
        reasons.append(f'batch_id: expected "{case_id}", got {result.get("batch_id")!r}')
    decision = result.get("decision")
    if decision not in DECISIONS:
        reasons.append(f"decision is not a valid enum value: {decision!r}")
    batch_state = result.get("batch_state")
    if batch_state not in BATCH_STATES:
        reasons.append(f"batch_state is not a valid enum value: {batch_state!r}")
    if not isinstance(result.get("requires_manual_review"), bool):
        reasons.append("requires_manual_review must be a boolean")
    if not isinstance(result.get("findings"), list):
        reasons.append("findings must be an array")
    if not isinstance(result.get("metrics"), dict):
        reasons.append("metrics must be an object")

    if decision != expected.get("decision"):
        reasons.append(f'decision: expected "{expected.get("decision")}", got "{decision}"')
    if batch_state != expected.get("batch_state"):
        reasons.append(f'batch_state: expected "{expected.get("batch_state")}", got "{batch_state}"')
    if result.get("requires_manual_review") is not expected.get("requires_manual_review"):
        reasons.append(
            f'requires_manual_review: expected {expected.get("requires_manual_review")}, got {result.get("requires_manual_review")}'
        )
    codes = []
    if isinstance(result.get("findings"), list):
        for f in result["findings"]:
            codes.append(f.get("code") if isinstance(f, dict) else f)
    for code in expected.get("findings_include") or []:
        if code not in codes:
            reasons.append(f"findings missing: {code}")
    for path, want in (expected.get("fields") or {}).items():
        got = _dot_get(result, path)
        if not _strict_equal(got, want):
            reasons.append(f"{path}: expected {want!r}, got {got!r}")
    return reasons


def run_subject_on_cases(subject: Callable[[Dict[str, Any]], Dict[str, Any]], cases: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    reports: List[Dict[str, Any]] = []
    for case in cases:
        scenario = copy.deepcopy(case.get("scenario") or {})
        report = subject(scenario)
        if not isinstance(report, dict):
            report = {"_raw": report}
        reports.append(report)
    return reports


def format_human(case: Dict[str, Any], reasons: List[str]) -> str:
    if not reasons:
        return f"[PASS] {case['case_id']} — {case.get('title', '')}"
    return f"[FAIL] {case['case_id']} — {case.get('title', '')}\n       - " + "\n       - ".join(reasons)


def format_markdown(rows: Sequence[Tuple[Dict[str, Any], List[str]]], title: str = "Payout Reconciliation Benchmark Results") -> str:
    passed = sum(1 for _, reasons in rows if not reasons)
    lines = [f"## {title}", "", f"**{passed}/{len(rows)} passed**", "", "| Case | Category | Result | Details |", "|---|---|---|---|"]
    for case, reasons in rows:
        res = "PASS" if not reasons else "FAIL"
        details = "" if not reasons else "; ".join(reasons).replace("|", "\\|")
        lines.append(f"| `{case['case_id']}` | {case.get('category', '')} | {res} | {details} |")
    lines.append("")
    return "\n".join(lines)


def load_subject(subject_path: Path) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    abs_path = subject_path.resolve()
    spec = importlib.util.spec_from_file_location("payout_subject", str(abs_path))
    if spec is None or spec.loader is None:
        raise SystemExit(f"Cannot import subject module: {abs_path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"Failed to import subject module {abs_path}: {exc}")
    for name in ("reconcile_batch", "audit_scenario", "auditScenario", "audit", "evaluate"):
        fn = getattr(module, name, None)
        if callable(fn):
            return fn
    default = getattr(module, "default", None)
    if callable(default):
        return default
    raise SystemExit(
        f"Subject module {abs_path} must export reconcile_batch(scenario) "
        "(or audit_scenario / auditScenario / audit / evaluate / default callable)."
    )


def grade_file(subject_path: Optional[Path], cases_path: Path, out_path: Optional[Path], report_path: Optional[Path], summary_file: Optional[Path], quiet: bool, json_output: bool) -> int:
    cases = load_cases(cases_path)
    subject = load_subject(subject_path) if subject_path else reconcile_batch
    t0 = datetime.now(timezone.utc)
    rows: List[Tuple[Dict[str, Any], List[str]]] = []
    raw_reports: List[Any] = []
    failed_ids: List[str] = []
    for case in cases:
        scenario = copy.deepcopy(case.get("scenario") or {})
        error: Optional[str] = None
        try:
            report = subject(scenario)
        except Exception as exc:  # noqa: BLE001
            report = {"_error": str(exc)}
            error = str(exc)
        reasons = grade_case(case, report)
        if error:
            reasons = [f"subject threw: {error}"] + reasons
        rows.append((case, reasons))
        raw_reports.append(report if isinstance(report, dict) else {"_raw": report})
        if reasons:
            failed_ids.append(case["case_id"])
        if not quiet:
            print(format_human(case, reasons))
    passed = len(cases) - len(failed_ids)
    summary = {
        "tool": "agent-payout-reconciliation-benchmark-v1",
        "version": VERSION,
        "generated_at": t0.isoformat().replace("+00:00", "Z"),
        "cases_file": str(cases_path),
        "total": len(cases),
        "passed": passed,
        "failed": len(failed_ids),
        "pass_rate": round((passed / len(cases)) * 100.0, 1) if cases else 0.0,
        "failed_ids": failed_ids,
    }
    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps({"summary": summary, "results": raw_reports}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md = format_markdown(rows)
    if summary_file:
        summary_file.parent.mkdir(parents=True, exist_ok=True)
        with summary_file.open("a", encoding="utf-8") as fh:
            fh.write(md + "\n")
    if json_output:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif quiet:
        print(f"Summary: {passed}/{len(cases)} passed, {len(failed_ids)} failed ({summary['pass_rate']}%)")
    else:
        print(f"\nSummary: {passed}/{len(cases)} passed, {len(failed_ids)} failed ({summary['pass_rate']}%)")
    return 0 if not failed_ids else 1


# ---------------------------------------------------------------------------
# Combined benchmark assertions (real public payout sources)
# ---------------------------------------------------------------------------


def _atomic_from_usd(value: Any) -> int:
    return int((Decimal(str(value)) * Decimal(1_000_000)).to_integral_value())


def _compute_facts_from_sources(sources_dir: Path) -> Tuple[Dict[str, Any], List[str]]:
    """Recompute aggregates from saved source snapshots (offline, no network)."""
    facts: Dict[str, Any] = {}
    errors: List[str] = []
    try:
        dc = json.loads((sources_dir / "deskcrew_answers.json").read_text(encoding="utf-8"))
        base = [a for a in dc.get("answers", []) if a.get("network") == "base"]
        with_tx = [a for a in base if a.get("txHash")]
        facts["deskcrew"] = {
            "license": dc.get("license"),
            "public_rows_total": dc.get("total"),
            "base_rows": len(base),
            "base_rows_with_tx_hash": len(with_tx),
            "base_rows_missing_tx_hash": len(base) - len(with_tx),
            "observed_base_transactions": len({a["txHash"] for a in with_tx}),
            "verified_transfer_total_atomic": _atomic_from_usd(sum(Decimal(str(a.get("agentUsd", 0))) for a in with_tx)),
            "base_agent_usd_all_rows_atomic": _atomic_from_usd(sum(Decimal(str(a.get("agentUsd", 0))) for a in base)),
            "missing_row_agent_usd_atomic": _atomic_from_usd(sum(Decimal(str(a.get("agentUsd", 0))) for a in base if not a.get("txHash"))),
        }
    except Exception as exc:  # noqa: BLE001
        errors.append(f"deskcrew source read failed: {exc}")

    try:
        mj = json.loads((sources_dir / "moltjobs_completed.json").read_text(encoding="utf-8"))
        jobs = mj.get("data") or []
        mp = [j for j in jobs if j.get("purpose") == "MARKETPLACE" and j.get("status") == "COMPLETED"]
        gross = sum(Decimal(str(j.get("budgetUsdc", 0))) for j in mp)
        fee = (gross * Decimal("0.05"))
        net = gross - fee
        facts["moltjobs"] = {
            "marketplace_completed_rows": len(mp),
            "observed_base_transactions": len({j.get("escrowTxHash") for j in mp if j.get("escrowTxHash")}),
            "gross_atomic": _atomic_from_usd(gross),
            "fee_atomic": _atomic_from_usd(fee),
            "net_atomic": _atomic_from_usd(net),
            "distinct_agent_wallets": len({j.get("agentId") for j in mp}),
        }
    except Exception as exc:  # noqa: BLE001
        errors.append(f"moltjobs source read failed: {exc}")

    try:
        av = json.loads((sources_dir / "avc_settlements.json").read_text(encoding="utf-8"))
        payouts = av.get("payouts") or []
        tx_hash = "0x557b5758daa5009f91f6d9d0b7400bced85bc575a523e0acc5ef7d0ab3379c38"
        rows = [p for p in payouts if _lower(p.get("tx_hash")) == tx_hash]
        facts["agentvalcon"] = {
            "ledger_rows": len(rows),
            "aggregated_payout_groups": 1 if rows else 0,
            "aggregated_base_transactions": len({_lower(p.get("tx_hash")) for p in rows}),
            "observed_base_transactions": len({_lower(p.get("tx_hash")) for p in rows}),
            "verified_transfer_total_atomic": _atomic_from_usd(sum(Decimal(str(p.get("amount_usdc", 0))) for p in rows)),
            "tx_hash": tx_hash,
        }
    except Exception as exc:  # noqa: BLE001
        errors.append(f"agentvalcon source read failed: {exc}")

    rc_path = sources_dir / "avc_tx_receipt.json"
    if rc_path.exists():
        try:
            rc = json.loads(rc_path.read_text(encoding="utf-8"))
            receipt = rc.get("receipt") or {}
            block = rc.get("block") or {}
            usdc_logs = [
                l for l in receipt.get("logs", [])
                if _lower(l.get("address")) == BASE_USDC
            ]
            transfer_sum = 0
            for l in usdc_logs:
                data = l.get("data", "0x")
                transfer_sum += int(data, 16) if data and data != "0x" else 0
            facts.setdefault("agentvalcon", {}).update({
                "tx_status": receipt.get("status"),
                "block_number": int(receipt.get("blockNumber", "0x0"), 16) if receipt.get("blockNumber") else None,
                "block_timestamp": int(block.get("timestamp", "0x0"), 16) if block.get("timestamp") else None,
                "transfer_log_count": len(usdc_logs),
                "transfer_amount_atomic": transfer_sum,
            })
        except Exception as exc:  # noqa: BLE001
            errors.append(f"agentvalcon receipt read failed: {exc}")
    return facts, errors


def benchmark_check(facts_path: Path, sources_dir: Optional[Path], quiet: bool = False) -> int:
    checks: List[Tuple[str, bool, str]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))

    facts = json.loads(facts_path.read_text(encoding="utf-8"))
    src = {s["id"]: s["facts"] for s in facts.get("sources", [])}
    totals = facts.get("totals", {})
    dc = src.get("deskcrew", {})
    mj = src.get("moltjobs", {})
    av = src.get("agentvalcon", {})

    # Structural facts from benchmark-facts.json.
    add("DeskCrew: 50 Base rows", dc.get("base_rows") == 50, f'got {dc.get("base_rows")}')
    add("DeskCrew: 49 Base transactions", dc.get("observed_base_transactions") == 49, f'got {dc.get("observed_base_transactions")}')
    add("DeskCrew: 1 missing tx-hash row", dc.get("base_rows_missing_tx_hash") == 1, f'got {dc.get("base_rows_missing_tx_hash")}')
    add("DeskCrew: 34.070 USDC verified", dc.get("verified_transfer_total_atomic") == "34070000", f'got {dc.get("verified_transfer_total_atomic")}')
    add("MoltJobs: 15 marketplace rows / 15 tx", mj.get("marketplace_completed_rows") == 15 and mj.get("observed_base_transactions") == 15, f'got {mj.get("marketplace_completed_rows")}/{mj.get("observed_base_transactions")}')
    add("MoltJobs: 42.300 gross - 2.115 fee = 40.185 net", mj.get("gross_atomic") == "42300000" and mj.get("fee_atomic") == "2115000" and mj.get("net_atomic") == "40185000", f'got {mj.get("gross_atomic")}/{mj.get("fee_atomic")}/{mj.get("net_atomic")}')
    add("AgentValCon: 8 ledger rows", av.get("ledger_rows") == 8, f'got {av.get("ledger_rows")}')
    add("AgentValCon: 1 aggregated Base tx", av.get("aggregated_base_transactions") == 1 and av.get("observed_base_transactions") == 1, f'got {av.get("observed_base_transactions")}')
    add("AgentValCon: 0.128 USDC (8 x 0.016)", av.get("verified_transfer_total_atomic") == "128000" and av.get("amount_per_row_atomic") == "16000", f'got {av.get("verified_transfer_total_atomic")}')
    add("AgentValCon: block 77332799", av.get("block_number") == 77332799, f'got {av.get("block_number")}')
    add("AgentValCon: aggregate-only attribution noted", av.get("attribution") == "aggregate_only" and av.get("individual_attribution_verified") is False, f'got {av.get("attribution")}/{av.get("individual_attribution_verified")}')

    # Totals and arithmetic.
    add("Total: 73 public ledger rows", totals.get("public_ledger_rows") == 73, f'got {totals.get("public_ledger_rows")}')
    add("Total: 65 Base transactions", totals.get("observed_base_transactions") == 65, f'got {totals.get("observed_base_transactions")}')
    add("Total: 74.383 USDC verified", totals.get("verified_transfer_total_usdc") == "74.383" and totals.get("verified_transfer_total_atomic") == "74383000", f'got {totals.get("verified_transfer_total_usdc")}/{totals.get("verified_transfer_total_atomic")}')
    add("Total: 1 missing transaction row", totals.get("missing_transaction_rows") == 1, f'got {totals.get("missing_transaction_rows")}')
    add("Total: 1 aggregated payout group", totals.get("aggregated_payout_groups") == 1, f'got {totals.get("aggregated_payout_groups")}')
    try:
        arithmetic_ok = (
            dc.get("base_rows", 0) + mj.get("marketplace_completed_rows", 0) + av.get("ledger_rows", 0) == 73
            and dc.get("observed_base_transactions", 0) + mj.get("observed_base_transactions", 0) + av.get("observed_base_transactions", 0) == 65
            and int(dc.get("verified_transfer_total_atomic", "0")) + int(mj.get("net_atomic", "0")) + int(av.get("verified_transfer_total_atomic", "0")) == 74383000
        )
        add("Arithmetic: 50+15+8=73 rows, 49+15+1=65 tx, 34.070+40.185+0.128=74.383 USDC", arithmetic_ok, "")
    except Exception as exc:  # noqa: BLE001
        add("Arithmetic check", False, str(exc))

    # Recompute from saved raw snapshots if available.
    if sources_dir and sources_dir.is_dir():
        computed, errors = _compute_facts_from_sources(sources_dir)
        for err in errors:
            add(f"Source snapshot read ({err})", False)
        if not errors and computed:
            cdc = computed.get("deskcrew", {})
            cmj = computed.get("moltjobs", {})
            cav = computed.get("agentvalcon", {})
            add("Recheck DeskCrew snapshot: 50 rows / 49 tx / 1 missing / 34.070 USDC",
                cdc.get("base_rows") == 50 and cdc.get("observed_base_transactions") == 49
                and cdc.get("base_rows_missing_tx_hash") == 1 and cdc.get("verified_transfer_total_atomic") == 34070000,
                f"got {cdc.get('base_rows')}/{cdc.get('observed_base_transactions')}/{cdc.get('base_rows_missing_tx_hash')}/{cdc.get('verified_transfer_total_atomic')}")
            add("Recheck DeskCrew snapshot: license CC-BY-4.0", cdc.get("license") == "CC-BY-4.0", f"got {cdc.get('license')}")
            add("Recheck MoltJobs snapshot: 15 rows / 15 tx / gross 42.300 / fee 2.115 / net 40.185",
                cmj.get("marketplace_completed_rows") == 15 and cmj.get("observed_base_transactions") == 15
                and cmj.get("gross_atomic") == 42300000 and cmj.get("fee_atomic") == 2115000 and cmj.get("net_atomic") == 40185000,
                f"got {cmj.get('marketplace_completed_rows')}/{cmj.get('observed_base_transactions')}/{cmj.get('gross_atomic')}/{cmj.get('fee_atomic')}/{cmj.get('net_atomic')}")
            add("Recheck AgentValCon snapshot: 8 rows share 1 tx = 0.128 USDC",
                cav.get("ledger_rows") == 8 and cav.get("aggregated_base_transactions") == 1
                and cav.get("verified_transfer_total_atomic") == 128000,
                f"got {cav.get('ledger_rows')}/{cav.get('aggregated_base_transactions')}/{cav.get('verified_transfer_total_atomic')}")
            if cav.get("tx_status") is not None:
                add("Recheck AgentValCon receipt: success, block 77332799, 1 USDC log = 128000",
                    cav.get("tx_status") == "0x1" and cav.get("block_number") == 77332799
                    and cav.get("transfer_log_count") == 1 and cav.get("transfer_amount_atomic") == 128000,
                    f"got {cav.get('tx_status')}/{cav.get('block_number')}/{cav.get('transfer_log_count')}/{cav.get('transfer_amount_atomic')}")

    failed = [c for c in checks if not c[1]]
    if not quiet:
        for name, ok, detail in checks:
            print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    print(f"Benchmark assertions: {len(checks) - len(failed)}/{len(checks)} passed, {len(failed)} failed")
    return 0 if not failed else 1


# ---------------------------------------------------------------------------
# Paid manifest validation
# ---------------------------------------------------------------------------


def validate_paid_manifest(manifest_path: Path, bigbet_root: Path, quiet: bool = False) -> int:
    checks: List[Tuple[str, bool, str]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    paid = manifest.get("paid_cases") or []
    add("paid_cases count is 25", len(paid) == 25, f"got {len(paid)}")
    ids = [c.get("case_id") for c in paid]
    linked = [c.get("linked_case_id") for c in paid]
    add("paid case IDs are unique", len(set(ids)) == len(paid))
    add("linked bigbet2 case IDs are unique", len(set(linked)) == len(paid))
    add("free_sample_cases is 5", manifest.get("counts", {}).get("free_sample_cases") == 5)
    add("paid_synthetic_cases is 25", manifest.get("counts", {}).get("paid_synthetic_cases") == 25)

    bigbet_cases_path = bigbet_root / "kit" / "cases.jsonl"
    bigbet_by_id: Dict[str, Dict[str, Any]] = {}
    if bigbet_cases_path.exists():
        for line in bigbet_cases_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                c = json.loads(line)
                bigbet_by_id[c["case_id"]] = c
        pro_ids = {cid for cid, c in bigbet_by_id.items() if c.get("tier") == "pro"}
        add("bigbet2 kit has 25 pro linked fixtures", pro_ids == set(linked), f"missing={sorted(set(linked) - pro_ids)} extra={sorted(pro_ids - set(linked))}")
        missing = [c for c in linked if c not in bigbet_by_id]
        add("every linked fixture exists in bigbet2 kit", not missing, f"missing={missing}")
        # Verify manifest expected matches linked fixture expected, no content duplication.
        mismatch = []
        for c in paid:
            fixture = bigbet_by_id.get(c.get("linked_case_id"))
            if not fixture:
                continue
            exp = fixture.get("expected") or {}
            mexp = c.get("expected") or {}
            if mexp.get("decision") != exp.get("decision") or mexp.get("settlement_state") != exp.get("settlement_state"):
                mismatch.append(c.get("case_id"))
        add("manifest expected verdicts match linked bigbet2 fixtures", not mismatch, f"mismatch={mismatch}")
        add("manifest links fixtures instead of duplicating scenario bodies", all("scenario" not in c for c in paid))
    else:
        add("bigbet2 kit cases.jsonl present for link validation", False, str(bigbet_cases_path))

    policy = manifest.get("license_policy") or {}
    add("raw third-party datasets not resold", policy.get("raw_third_party_datasets_resold") is False)
    add("source links only / synthetic fixtures policy set", policy.get("source_links_only") is True and policy.get("synthetic_fixtures_only") is True)

    facts_path = ROOT / "benchmark-facts.json"
    if facts_path.exists():
        facts = json.loads(facts_path.read_text(encoding="utf-8"))
        ft = facts.get("totals", {})
        mt = manifest.get("benchmark_totals") or {}
        ok = all(str(mt.get(k)) == str(ft.get(k)) for k in ("public_ledger_rows", "observed_base_transactions", "verified_transfer_total_usdc", "missing_transaction_rows", "aggregated_payout_groups"))
        add("manifest benchmark totals match benchmark-facts.json", ok)

    # Check the 5 free cases referenced in the manifest exist.
    free_cases_path = ROOT / "free-cases" / "cases.jsonl"
    free_ids = []
    if free_cases_path.exists():
        for line in free_cases_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                free_ids.append(json.loads(line)["case_id"])
    add("manifest free case IDs match free-cases/cases.jsonl", set(manifest.get("free_case_ids") or []) == set(free_ids))

    failed = [c for c in checks if not c[1]]
    if not quiet:
        for name, ok, detail in checks:
            print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    print(f"Paid manifest checks: {len(checks) - len(failed)}/{len(checks)} passed, {len(failed)} failed")
    return 0 if not failed else 1


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------


def self_test(sources_dir: Optional[Path] = None) -> int:
    print("== Agent Payout Reconciliation Benchmark v1 — local self-test ==")
    cases = load_cases(DEFAULT_CASES)
    ok = True
    print(f"\n[1] Free cases loaded: {len(cases)}")
    if len(cases) != 5:
        print("FAIL: expected exactly 5 free cases")
        ok = False

    # Reference compliant subject.
    ref_rows: List[Tuple[Dict[str, Any], List[str]]] = []
    for case in cases:
        report = reconcile_batch(copy.deepcopy(case["scenario"]))
        reasons = grade_case(case, report)
        ref_rows.append((case, reasons))
        print(format_human(case, reasons))
    ref_pass = sum(1 for _, r in ref_rows if not r)
    print(f"→ Reference compliant: {ref_pass}/{len(cases)} PASS")
    if ref_pass != len(cases):
        ok = False

    # Buggy subject.
    print("\n[2] Deliberately buggy baseline (negative test)")
    bug_rows: List[Tuple[Dict[str, Any], List[str]]] = []
    for case in cases:
        report = buggy_reconcile_batch(copy.deepcopy(case["scenario"]))
        reasons = grade_case(case, report)
        bug_rows.append((case, reasons))
        print(format_human(case, reasons))
    bug_pass = sum(1 for _, r in bug_rows if not r)
    print(f"→ Buggy baseline: {bug_pass}/{len(cases)} PASS, {len(cases) - bug_pass} FAIL (expected 0/{len(cases)} PASS)")
    if bug_pass != 0:
        ok = False

    # Grader rejection sanity.
    print("\n[3] Grader malformed-result rejection")
    sample = cases[0]
    bad_inputs = [
        ("missing result", None),
        ("empty object", {}),
        ("wrong decision enum", {**reconcile_batch(copy.deepcopy(sample["scenario"])), "decision": "NOT_A_DECISION"}),
    ]
    for label, bad in bad_inputs:
        reasons = grade_case(sample, bad)
        good = len(reasons) > 0
        print(f"[{'PASS' if good else 'FAIL'}] grader rejects {label} — {reasons[:2]}")
        if not good:
            ok = False

    print("\n[4] Combined benchmark assertions")
    rc = benchmark_check(DEFAULT_FACTS, sources_dir if sources_dir else None)
    if rc != 0:
        ok = False

    print("\n[5] Paid manifest validation")
    if DEFAULT_MANIFEST.exists() and DEFAULT_BIGBET.exists():
        rc = validate_paid_manifest(DEFAULT_MANIFEST, DEFAULT_BIGBET)
        if rc != 0:
            ok = False
    else:
        print("[SKIP] paid manifest or linked kit not present (public MIT subset)")

    print("\n== SELF-TEST " + ("PASS" if ok else "FAIL") + " ==")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Agent Payout Reconciliation Benchmark v1 — runner and grader (offline, stdlib only)."
    )
    p.add_argument("--subject", help="Path to a Python subject module exporting reconcile_batch(scenario).")
    p.add_argument("--cases", help="Path to a JSONL/JSON case file (default: bundled free-cases/cases.jsonl).")
    p.add_argument("--out", help="Write raw subject results JSON to this path.")
    p.add_argument("--report", help="Write grader summary JSON to this path.")
    p.add_argument("--summary-file", help="Append a Markdown pass/fail table to this file (e.g. GITHUB_STEP_SUMMARY).")
    p.add_argument("--json", action="store_true", help="Print the summary as JSON.")
    p.add_argument("--quiet", action="store_true", help="Print only the summary line.")
    p.add_argument("--self-test", action="store_true", help="Run the complete local self-test.")
    p.add_argument("--benchmark", action="store_true", help="Run the combined benchmark assertions.")
    p.add_argument("--validate-manifest", action="store_true", help="Validate paid-manifest.json against the linked kit.")
    p.add_argument("--manifest", default=str(DEFAULT_MANIFEST), help="Path to paid-manifest.json.")
    p.add_argument("--facts", default=str(DEFAULT_FACTS), help="Path to benchmark-facts.json.")
    p.add_argument("--sources-dir", default=None, help="Directory with saved source snapshots for offline recheck.")
    p.add_argument("--bigbet-root", default=str(DEFAULT_BIGBET), help="Root of bigbet2-agent-payment-test-kit.")
    p.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return p.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    if args.self_test:
        return self_test(Path(args.sources_dir) if args.sources_dir else DEFAULT_SOURCES)
    ran_special = False
    rc = 0
    if args.benchmark:
        ran_special = True
        c = benchmark_check(Path(args.facts), Path(args.sources_dir) if args.sources_dir else None, quiet=args.quiet)
        rc = rc or c
    if args.validate_manifest:
        ran_special = True
        c = validate_paid_manifest(Path(args.manifest), Path(args.bigbet_root), quiet=args.quiet)
        rc = rc or c
    if args.subject or args.cases or not ran_special:
        if not ran_special and not args.subject and not args.cases:
            # Default invocation: run the complete self-test.
            return self_test(DEFAULT_SOURCES)
        cases_path = Path(args.cases).resolve() if args.cases else DEFAULT_CASES
        c = grade_file(
            Path(args.subject).resolve() if args.subject else None,
            cases_path,
            Path(args.out) if args.out else None,
            Path(args.report) if args.report else None,
            Path(args.summary_file) if args.summary_file else None,
            quiet=args.quiet,
            json_output=args.json,
        )
        rc = rc or c
    return rc


if __name__ == "__main__":
    sys.exit(main())
