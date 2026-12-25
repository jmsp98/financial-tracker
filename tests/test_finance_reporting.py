"""Synthetic tests for reconcile_imported_period. All data is invented.

Run with: venv/bin/python -m pytest tests/test_finance_reporting.py
"""

from datetime import date
from decimal import Decimal

import pytest

from src.finance_reporting import reconcile_imported_period
from src.financial_flows import Correction
from src.statement_coverage import (
    Account,
    Statement,
    StatementCoverage,
    Transaction as CovTransaction,
)

START = date(2025, 3, 1)
END = date(2025, 3, 31)
TODAY = date(2025, 4, 10)


def row(account, on, amount, desc, **extra):
    base = {
        "account_id": account,
        "date": on,
        "amount": amount,
        "description": desc,
    }
    base.update(extra)
    return base


BANK = "chk"
CARD = "amex"


def march_rows():
    """Ledger sign: bank inflow +, card purchase -, card credit +."""
    return [
        row(BANK, "2025-03-02", "2000.00", "ACME PAYROLL", category="salary"),
        row(BANK, "2025-03-05", "-50.00", "TESCO STORES", category="groceries"),
        row(BANK, "2025-03-10", "-300.00", "AMEX PAYMENT", category="transfers"),
        row(
            CARD,
            "2025-03-04",
            "-120.00",
            "SHOP ALPHA",
            account_kind="credit_card",
            category="groceries",
        ),
        row(
            CARD, "2025-03-11", "300.00", "PAYMENT RECEIVED", account_kind="credit_card"
        ),
        row(
            CARD,
            "2025-03-20",
            "-80.00",
            "SHOP BETA",
            account_kind="credit_card",
            category="dining",
        ),
    ]


def march_coverage(card_months=True):
    """Coverage from the same statements as the rows: opening + movements = closing."""
    statements = [
        Statement(BANK, START, END, Decimal("1000.00"), Decimal("2650.00")),
    ]
    if card_months:
        statements.append(
            Statement(CARD, START, END, Decimal("-200.00"), Decimal("-100.00"))
        )
    accounts = [Account(BANK, "asset"), Account(CARD, "liability")]
    txns = [
        CovTransaction(
            r["account_id"], date.fromisoformat(r["date"]), Decimal(r["amount"])
        )
        for r in march_rows()
    ]
    return StatementCoverage(accounts, statements, txns, today=TODAY)


def reconcile(rows, **kw):
    kw.setdefault("start", START)
    kw.setdefault("end", END)
    return reconcile_imported_period(rows, **kw)


def flows(result):
    return {r.source_ref: r.flow for r in result.period.transactions}


# --- Happy path -------------------------------------------------------------


def test_matched_card_payment_is_counted_once():
    result = reconcile(march_rows(), coverage=march_coverage())
    p = result.period
    assert p.income.amount == Decimal("2000.00")
    # Card purchases counted once: 50 + 120 + 80. Payment is not spending.
    assert p.spending.amount == Decimal("250.00")
    assert p.savings.amount == Decimal("1750.00")
    assert p.coverage_complete is True
    assert "card_payment" in set(flows(result).values())
    assert result.warnings == ()


def test_payment_credit_on_card_is_not_unclassified_inflow():
    result = reconcile(march_rows(), coverage=march_coverage())
    labels = [item.kind for item in result.period.needs_review]
    assert "unclassified_inflow" not in labels


def test_income_categories_and_refunds_map():
    rows = march_rows() + [
        row(BANK, "2025-03-15", "10.00", "DIVIDEND ACME", category="dividends"),
        row(BANK, "2025-03-16", "25.00", "MYSTERY CREDIT"),  # unhinted: not income
        row(
            CARD,
            "2025-03-18",
            "40.00",
            "SHOP BETA REFUND",
            account_kind="credit_card",
            category="refunds",
        ),
    ]
    result = reconcile(rows, coverage=march_coverage())
    assert result.period.income.amount == Decimal("2010.00")
    # Refund reduces spending: 250 - 40
    assert result.period.spending.amount == Decimal("210.00")
    assert result.period.coverage_complete is True


def test_card_identified_by_payment_method_without_account_kind():
    rows = [
        row(CARD, "2025-03-04", "-120.00", "SHOP ALPHA", payment_method="AMEX"),
    ]
    result = reconcile(rows, coverage=march_coverage())
    assert result.period.spending.amount == Decimal("120.00")
    assert result.period.transactions[0].source == "card"


# --- Coverage ---------------------------------------------------------------


def test_missing_card_statement_marks_coverage_incomplete():
    result = reconcile(march_rows(), coverage=march_coverage(card_months=False))
    assert result.period.coverage_complete is False
    # Both legs verify a movement but do not identify a settlement period.
    # Include known card purchases provisionally, never a second £300 payment.
    assert result.period.spending.amount == Decimal("250.00")


def test_verified_repayment_does_not_become_spending_without_settlement_date():
    rows = [
        row(
            CARD,
            "2025-02-10",
            "-300.00",
            "Example purchase",
            account_kind="credit_card",
        ),
        row(BANK, "2025-03-10", "-300.00", "AMEX PAYMENT"),
        row(
            CARD, "2025-03-11", "300.00", "PAYMENT RECEIVED", account_kind="credit_card"
        ),
    ]
    result = reconcile_imported_period(
        rows,
        start=date(2025, 2, 1),
        end=date(2025, 3, 31),
    )

    assert result.period.spending.amount == Decimal("300.00")
    assert not result.period.coverage_complete


def test_no_coverage_supplied_is_incomplete_and_warned():
    result = reconcile(march_rows())
    assert result.period.coverage_complete is False
    assert any("No statement coverage" in w for w in result.warnings)


# --- Card payment evidence ----------------------------------------------


def test_ambiguous_bank_debits_warn_and_are_not_paired():
    rows = march_rows() + [
        row(BANK, "2025-03-12", "-300.00", "AMEX DIRECT DEBIT"),
    ]
    result = reconcile(rows, coverage=march_coverage())
    assert any("Ambiguous" in w for w in result.warnings)
    assert "card_payment" not in set(flows(result).values())


def test_unmatched_card_credit_warns():
    rows = [r for r in march_rows() if r["description"] != "AMEX PAYMENT"]
    result = reconcile(rows, coverage=march_coverage())
    assert any("no matching bank debit" in w for w in result.warnings)


def test_bank_debit_outside_window_does_not_match():
    rows = march_rows()
    rows[2] = row(BANK, "2025-03-25", "-300.00", "AMEX PAYMENT")
    result = reconcile(rows, coverage=march_coverage())
    assert any("no matching bank debit" in w for w in result.warnings)


def test_explicit_card_payment_hint_is_used_with_settled_on():
    rows = [
        row(BANK, "2025-03-02", "2000.00", "ACME PAYROLL", category="salary"),
        row(
            BANK,
            "2025-03-10",
            "-300.00",
            "BANK TRANSFER 9",
            flow_hint="card_payment",
            related_account_id=CARD,
            settled_on="2025-03-10",
        ),
        row(CARD, "2025-03-04", "-120.00", "SHOP ALPHA", account_kind="credit_card"),
    ]
    result = reconcile(rows, coverage=march_coverage())
    assert result.warnings == ()
    assert result.period.spending.amount == Decimal("120.00")


# --- Duplicates and history ---------------------------------------------


def test_identical_rows_are_preserved_as_separate_occurrences():
    rows = [
        row(BANK, "2025-03-05", "-5.00", "COFFEE"),
        row(BANK, "2025-03-05", "-5.00", "COFFEE"),
    ]
    result = reconcile(rows, coverage=march_coverage())
    assert result.period.spending.amount == Decimal("10.00")
    refs = {r.source_ref for r in result.period.transactions}
    assert len(refs) == 2


def test_refs_are_stable_across_reimport_order():
    rows = march_rows()
    a = reconcile(rows, coverage=march_coverage()).period
    b = reconcile(list(rows), coverage=march_coverage()).period
    assert [r.source_ref for r in a.transactions] == [
        r.source_ref for r in b.transactions
    ]


def test_selects_period_from_full_history():
    rows = march_rows() + [
        row(BANK, "2025-02-20", "-999.00", "OLD BILL"),
    ]
    result = reconcile(rows, coverage=march_coverage())
    assert all(r.posted_on >= START for r in result.period.transactions)
    assert result.period.spending.amount == Decimal("250.00")


def test_overrides_pass_through_and_ignore_orphans():
    result = reconcile(
        march_rows(),
        coverage=march_coverage(),
        overrides=[Correction("c-1", "missing-fp", "ignore")],
    )
    kinds = {item.kind for item in result.period.needs_review}
    assert "orphaned_correction" in kinds


# --- Adapter errors -----------------------------------------------------


@pytest.mark.parametrize(
    "bad, message",
    [
        (row("", "2025-03-01", "-1", "X"), "missing account_id"),
        (
            {
                k: v
                for k, v in row(BANK, "2025-03-01", "-1", "X").items()
                if k != "date"
            },
            "missing date",
        ),
        (row(BANK, "2025-03-01", "abc", "X"), "malformed amount"),
        (row(BANK, "2025-03-01", True, "X"), "malformed amount"),
        (row(BANK, "2025-13-01", "-1", "X"), "malformed date"),
        (row(BANK, "2025-03-01", "NaN", "X"), "non-finite"),
        ("not-a-row", "expected a mapping"),
    ],
)
def test_malformed_rows_raise_with_index(bad, message):
    rows = [row(BANK, "2025-03-01", "-1", "OK"), bad]
    with pytest.raises(ValueError, match=f"row 1: .*{message}"):
        reconcile(rows, coverage=march_coverage())


def test_legacy_float_amount_is_normalised_via_str():
    result = reconcile(
        [row(BANK, "2025-03-05", -0.1, "TINY")], coverage=march_coverage()
    )
    assert result.period.spending.amount == Decimal("0.1")


def test_end_before_start_is_rejected():
    with pytest.raises(ValueError):
        reconcile([], start=END, end=START)


def test_unknown_flow_hint_is_rejected():
    with pytest.raises(ValueError, match="unknown flow_hint"):
        reconcile([row(BANK, "2025-03-05", "-1", "X", flow_hint="bogus")])


# --- End-to-end combined balance with the same rows ----------------------


def test_combined_balance_matches_reconciled_statements():
    rows = march_rows()
    coverage = march_coverage()
    result = reconcile(rows, coverage=coverage)
    assert result.period.coverage_complete is True

    balance = coverage.combined_balance_at(END)
    assert balance["status"] == "ok"
    # Bank: 1000 + 2000 - 50 - 300 = 2650. Card: -200 - 120 + 300 - 80 = -100.
    assert balance["total"].amount == Decimal("2550.00")
    assert {c["accountId"]: c["balance"].amount for c in balance["components"]} == {
        BANK: Decimal("2650.00"),
        CARD: Decimal("-100.00"),
    }


# --- Card payment handling (receipts, card-side missing, proposals) -------

import json

from src.card_payment_review import (
    CardPaymentReviewStore,
    SchemaVersionError,
    proposal_id,
)

OTHER_START = date(2025, 2, 1)
OTHER_END = date(2025, 2, 28)


def pair_rows(debit_desc="FASTPAY 4471"):
    """Unguarded bank debit and matching card receipt, both in March."""
    return [
        row(BANK, "2025-03-02", "2000.00", "ACME PAYROLL", category="salary"),
        row(BANK, "2025-03-10", "-300.00", debit_desc),
        row(CARD, "2025-03-11", "300.00", "PAYMENT RECEIVED", account_kind="credit_card"),
        row(CARD, "2025-03-04", "-120.00", "SHOP ALPHA", account_kind="credit_card"),
    ]


def test_unmatched_identified_amex_receipt_is_not_income_or_review():
    rows = [
        row(BANK, "2025-03-02", "2000.00", "ACME PAYROLL", category="salary"),
        row(CARD, "2025-03-11", "300.00", "PAYMENT RECEIVED", account_kind="credit_card"),
    ]
    result = reconcile(rows, coverage=march_coverage())
    p = result.period
    assert p.income.amount == Decimal("2000.00")
    assert p.spending.amount == Decimal("0")
    kinds = {item.kind for item in p.needs_review}
    assert "unclassified_inflow" not in kinds
    receipt = [r for r in p.transactions if r.account_id == CARD][0]
    assert receipt.flow == "ignored"
    assert receipt.label == "Card payment received – not income"
    assert any("no matching bank debit" in w for w in result.warnings)


def test_card_named_debit_without_card_side_is_non_spending_movement():
    rows = [row(BANK, "2025-03-12", "-300.00", "AMEX DIRECT DEBIT")]
    result = reconcile(rows, coverage=march_coverage())
    p = result.period
    assert p.spending.amount == Decimal("0")
    assert p.coverage_complete is False
    (movement,) = p.transactions
    assert movement.flow == "card_payment"
    assert movement.confidence == "uncertain"
    assert "card_side_missing" in {item.kind for item in p.needs_review}
    assert any("card-side import" in w for w in result.warnings)


def test_historical_card_side_warning_not_emitted_outside_period():
    rows = [row(BANK, "2025-02-12", "-300.00", "AMEX DIRECT DEBIT")]
    result = reconcile(rows, coverage=march_coverage())
    assert result.warnings == ()
    assert result.period.coverage_complete is True
    assert result.period.transactions == ()


def test_historical_receipt_warning_not_emitted_outside_period():
    rows = [
        row(CARD, "2025-02-11", "300.00", "PAYMENT RECEIVED", account_kind="credit_card"),
    ]
    # Viewing March: the February receipt is history and must not warn.
    result = reconcile(rows, coverage=march_coverage())
    assert result.warnings == ()
    assert result.period.coverage_complete is True
    # Viewing February: the same receipt is in scope and does warn.
    own = reconcile(rows, start=OTHER_START, end=OTHER_END, coverage=march_coverage())
    assert any("no matching bank debit" in w for w in own.warnings)


def test_unguarded_unique_pair_is_proposed_not_deducted():
    result = reconcile(pair_rows(), coverage=march_coverage())
    assert len(result.card_payment_proposals) == 1
    proposal = result.card_payment_proposals[0]
    assert proposal.amount == Decimal("300.00")
    assert proposal.proposal_id == proposal_id(
        proposal.outflow_fingerprint, proposal.inflow_fingerprint
    )
    # Still an ordinary outflow: 120 purchase + 300 unconfirmed debit.
    assert result.period.spending.amount == Decimal("420.00")
    assert "card_payment_proposed" in {i.kind for i in result.period.needs_review}


def test_confirmed_decision_applies_card_payment(tmp_path):
    store = CardPaymentReviewStore(tmp_path / ".card_payment_review.json")
    first = reconcile(pair_rows(), coverage=march_coverage())
    proposal = first.card_payment_proposals[0]
    store.record(
        outflow_fingerprint=proposal.outflow_fingerprint,
        inflow_fingerprint=proposal.inflow_fingerprint,
        decision="confirm",
    )
    result = reconcile(
        pair_rows(),
        coverage=march_coverage(),
        card_payment_decisions=store.read(),
    )
    assert result.card_payment_proposals == ()
    assert result.stale_card_payment_decisions == ()
    assert result.period.spending.amount == Decimal("120.00")
    assert "card_payment" in set(flows(result).values())


def test_rejected_decision_is_never_proposed_or_applied(tmp_path):
    store = CardPaymentReviewStore(tmp_path / "cpr.json")
    first = reconcile(pair_rows(), coverage=march_coverage())
    proposal = first.card_payment_proposals[0]
    store.record(
        outflow_fingerprint=proposal.outflow_fingerprint,
        inflow_fingerprint=proposal.inflow_fingerprint,
        decision="reject",
    )
    result = reconcile(
        pair_rows(), coverage=march_coverage(), card_payment_decisions=store.read()
    )
    assert result.card_payment_proposals == ()
    assert result.stale_card_payment_decisions == ()
    assert result.period.spending.amount == Decimal("420.00")


def test_decision_goes_stale_when_a_twin_debit_appears(tmp_path):
    store = CardPaymentReviewStore(tmp_path / "cpr.json")
    proposal = reconcile(pair_rows(), coverage=march_coverage()).card_payment_proposals[0]
    store.record(
        outflow_fingerprint=proposal.outflow_fingerprint,
        inflow_fingerprint=proposal.inflow_fingerprint,
        decision="confirm",
    )
    rows = pair_rows() + [row(BANK, "2025-03-12", "-300.00", "OTHER TRANSFER")]
    result = reconcile(rows, coverage=march_coverage(), card_payment_decisions=store.read())
    assert result.stale_card_payment_decisions == (proposal.proposal_id,)
    assert result.card_payment_proposals == ()
    assert "card_payment" not in set(flows(result).values())
    assert any("Ambiguous" in w for w in result.warnings)


def test_proposals_are_scoped_to_selected_period():
    rows = [
        row(BANK, "2025-02-10", "-75.00", "FASTPAY 1"),
        row(CARD, "2025-02-11", "75.00", "PAYMENT RECEIVED", account_kind="credit_card"),
    ]
    result = reconcile(rows, coverage=march_coverage())
    assert result.card_payment_proposals == ()
    assert result.warnings == ()


def test_proposal_ids_are_stable_across_reimport_order():
    a = reconcile(pair_rows(), coverage=march_coverage()).card_payment_proposals
    b = reconcile(list(reversed(pair_rows())), coverage=march_coverage()).card_payment_proposals
    assert [p.proposal_id for p in a] == [p.proposal_id for p in b]


def test_store_round_trip_and_forget(tmp_path):
    path = tmp_path / ".card_payment_review.json"
    store = CardPaymentReviewStore(path)
    assert store.read() == ()
    store.record(outflow_fingerprint="o1", inflow_fingerprint="i1", decision="reject")
    store.record(outflow_fingerprint="o1", inflow_fingerprint="i1", decision="confirm")
    (only,) = store.read()
    assert only.decision == "confirm"
    assert only.proposal_id == proposal_id("o1", "i1")
    assert store.forget(outflow_fingerprint="o1", inflow_fingerprint="i1") is True
    assert store.read() == ()
    assert store.forget(outflow_fingerprint="o1", inflow_fingerprint="i1") is False


def test_store_holds_no_descriptions_or_amounts(tmp_path):
    path = tmp_path / "cpr.json"
    CardPaymentReviewStore(path).record(
        outflow_fingerprint="o1", inflow_fingerprint="i1", decision="confirm"
    )
    doc = json.loads(path.read_text())
    assert doc["schemaVersion"] == 1
    text = path.read_text()
    assert "FASTPAY" not in text and "300" not in text


def test_store_rejects_unknown_schema_and_decision(tmp_path):
    path = tmp_path / "cpr.json"
    path.write_text(json.dumps({"schemaVersion": 99, "decisions": []}))
    with pytest.raises(SchemaVersionError):
        CardPaymentReviewStore(path).read()
    with pytest.raises(ValueError):
        CardPaymentReviewStore(tmp_path / "x.json").record(
            outflow_fingerprint="o", inflow_fingerprint="i", decision="maybe"
        )
