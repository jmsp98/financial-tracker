"""Synthetic-fixture tests for the reconciled period calculation and its correction store.

All data is synthetic. Amounts are GBP. Run with:
    venv/bin/python -m pytest tests/test_financial_flows.py
"""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from src import financial_flows as ff
from src.financial_corrections import CorrectionStore, SchemaVersionError
from src.financial_flows import (
    Correction,
    Money,
    Transaction,
    assign_fingerprints,
    reconcile_period,
)

MAR = {"start": date(2025, 3, 1), "end": date(2025, 3, 31)}
JAN_FEB = {"start": date(2025, 1, 1), "end": date(2025, 2, 28)}
FEB = {"start": date(2025, 2, 1), "end": date(2025, 2, 28)}


def tx(
    tx_id,
    account="chk",
    kind="bank",
    on=(2025, 3, 1),
    amount="0",
    desc="synthetic",
    ref=None,
    **kw,
):
    return Transaction(
        tx_id=tx_id,
        account_id=account,
        account_kind=kind,
        posted_on=date(*on),
        amount=Decimal(amount),
        description=desc,
        source_ref=ref or f"ref-{tx_id}",
        import_batch_id="batch-1",
        **kw,
    )


def by_id(result, tx_id):
    return next(r for r in result.transactions if r.tx_id == tx_id)


def labels(result):
    return [item.label for item in result.needs_review]


# --- Transfers -------------------------------------------------------------


def test_confirmed_transfer_is_not_income_or_spending():
    txs = [
        tx("out", "chk", amount="-500.00", on=(2025, 3, 5), desc="To savings"),
        tx("in", "sav", amount="500.00", on=(2025, 3, 5), desc="From current"),
    ]
    fps = assign_fingerprints(txs)
    overrides = [Correction("corr-1", fps["out"], "transfer_confirm", fps["in"])]

    result = reconcile_period(txs, **MAR, overrides=overrides)

    assert result.spending == Money(Decimal("0"))
    assert result.income == Money(Decimal("0"))
    assert result.savings == Money(Decimal("0"))
    assert len(result.transfers) == 1
    assert result.transfers[0].amount == Money(Decimal("500.00"))
    assert result.suspected_transfer_count == 0
    assert result.needs_review == ()


def test_suspected_transfer_is_held_out_and_listed_for_review():
    txs = [
        tx("out", "chk", amount="-500.00", on=(2025, 3, 5), desc="To savings"),
        tx("in", "sav", amount="500.00", on=(2025, 3, 5), desc="From current"),
    ]

    result = reconcile_period(txs, **MAR)

    assert result.spending == Money(Decimal("0"))
    assert result.income == Money(Decimal("0"))
    assert result.suspected_transfer_total == Money(Decimal("500.00"))
    assert result.suspected_transfer_count == 1
    assert len(result.needs_review) == 1
    item = result.needs_review[0]
    assert item.label == "Suspected transfer – awaiting confirmation"
    assert item.amount == Money(Decimal("500.00"))
    assert set(item.refs) == {"ref-out", "ref-in"}
    assert result.transfers == ()


def test_rejected_transfer_reverts_outflow_to_provisional_spending_and_inflow_to_unclassified():
    txs = [
        tx("out", "chk", amount="-200.00", on=(2025, 3, 5), desc="To savings"),
        tx("in", "sav", amount="200.00", on=(2025, 3, 5), desc="From current"),
    ]
    fps = assign_fingerprints(txs)
    overrides = [Correction("corr-7", fps["out"], "transfer_reject", fps["in"])]

    result = reconcile_period(txs, **MAR, overrides=overrides)

    assert result.spending == Money(Decimal("200.00"))
    assert result.uncertain == (Money(Decimal("200.00")),)
    assert result.income == Money(Decimal("0"))
    assert result.suspected_transfer_count == 0
    assert result.transfers == ()
    assert by_id(result, "in").flow == "unclassified_inflow"
    assert by_id(result, "in").amount == Money(Decimal("200.00"))
    assert "Unclassified inflow – not counted as income" in labels(result)


def test_rejected_pair_is_not_reproposed_on_reimport_order_change():
    txs = [
        tx("out", "chk", amount="-200.00", on=(2025, 3, 5), desc="To savings"),
        tx("in", "sav", amount="200.00", on=(2025, 3, 5), desc="From current"),
    ]
    fps = assign_fingerprints(txs)
    overrides = [Correction("corr-7", fps["out"], "transfer_reject", fps["in"])]

    first = reconcile_period(txs, **MAR, overrides=overrides)
    second = reconcile_period(list(reversed(txs)), **MAR, overrides=overrides)

    assert first.suspected_transfer_count == second.suspected_transfer_count == 0
    assert first.spending == second.spending
    assert first.uncertain == second.uncertain


def test_ambiguous_transfer_is_not_proposed_and_legs_fall_back_to_unknown():
    txs = [
        tx("out", "chk", amount="-100.00", on=(2025, 3, 5), desc="To savings"),
        tx("in1", "sav", amount="100.00", on=(2025, 3, 4), desc="From current"),
        tx("in2", "sav2", amount="100.00", on=(2025, 3, 6), desc="From current"),
    ]

    result = reconcile_period(txs, **MAR)

    assert result.suspected_transfer_count == 0
    assert result.spending == Money(Decimal("100.00"))
    assert result.uncertain == (Money(Decimal("100.00")),)
    assert by_id(result, "in1").flow == "unclassified_inflow"
    assert by_id(result, "in2").flow == "unclassified_inflow"
    assert any(item.kind == "ambiguous_transfer" for item in result.needs_review)


def test_transfer_outside_date_window_is_not_proposed():
    txs = [
        tx("out", "chk", amount="-50.00", on=(2025, 3, 1), desc="To savings"),
        tx("in", "sav", amount="50.00", on=(2025, 3, 20), desc="From current"),
    ]

    result = reconcile_period(txs, **MAR)

    assert result.suspected_transfer_count == 0
    assert result.spending == Money(Decimal("50.00"))


def test_orphaned_transfer_confirmation_is_reported_not_applied():
    txs = [tx("out", "chk", amount="-500.00", on=(2025, 3, 5), desc="To savings")]
    fps = assign_fingerprints(txs)
    overrides = [
        Correction("corr-3", fps["out"], "transfer_confirm", "missing-fingerprint")
    ]

    result = reconcile_period(txs, **MAR, overrides=overrides)

    assert result.transfers == ()
    assert result.spending == Money(Decimal("500.00"))
    assert any(
        item.kind == "orphaned_correction" and item.correction_id == "corr-3"
        for item in result.needs_review
    )


# --- Unknown debits and credits ---------------------------------------------


def test_unknown_debit_is_provisional_spending_and_uncertain():
    txs = [tx("u", "chk", amount="-12.40", on=(2025, 3, 8), desc="ACME LTD")]

    result = reconcile_period(txs, **MAR)

    assert result.spending == Money(Decimal("12.40"))
    assert result.uncertain == (Money(Decimal("12.40")),)
    row = by_id(result, "u")
    assert row.confidence == "uncertain"
    assert row.label == "Needs review"
    assert row.category == "Unclassified"


def test_unknown_credit_is_not_income():
    txs = [tx("c", "chk", amount="50.00", on=(2025, 3, 8), desc="Unknown credit")]

    result = reconcile_period(txs, **MAR)

    assert result.income == Money(Decimal("0"))
    assert result.spending == Money(Decimal("0"))
    assert by_id(result, "c").flow == "unclassified_inflow"


def test_hinted_income_counts_as_income():
    txs = [
        tx(
            "pay",
            "chk",
            amount="2000.00",
            on=(2025, 3, 28),
            desc="Salary",
            flow_hint="income",
        )
    ]

    result = reconcile_period(txs, **MAR)

    assert result.income == Money(Decimal("2000.00"))
    assert result.savings == Money(Decimal("2000.00"))


# --- Card payments and coverage ---------------------------------------------


def _card_month_fixture():
    return [
        tx(
            "pay",
            "chk",
            amount="-300.00",
            on=(2025, 3, 25),
            desc="Card payment",
            flow_hint="card_payment",
            related_account_id="card",
        ),
        tx(
            "p1",
            "card",
            kind="credit_card",
            amount="-120.00",
            on=(2025, 3, 10),
            desc="Supermarket",
            category="Groceries",
        ),
        tx(
            "p2",
            "card",
            kind="credit_card",
            amount="-180.00",
            on=(2025, 3, 20),
            desc="Restaurant",
            category="Dining",
        ),
    ]


def test_covered_card_purchases_count_once_and_payment_is_not_spending():
    result = reconcile_period(
        _card_month_fixture(), **MAR, card_complete={"card": [(2025, 3)]}
    )

    assert result.spending == Money(Decimal("300.00"))
    assert by_id(result, "pay").flow == "card_payment"
    assert result.uncertain == ()
    assert result.needs_review == ()
    assert sum(
        (v.amount for v in result.category_totals.values()), Decimal("0")
    ) == Decimal("300.00")


def test_missing_card_statement_makes_payment_provisional_and_flagged():
    txs = [t for t in _card_month_fixture() if t.tx_id == "pay"]

    result = reconcile_period(txs, **MAR)

    assert result.spending == Money(Decimal("300.00"))
    assert result.uncertain == (Money(Decimal("300.00")),)
    assert "Card statement missing – payment provisional" in labels(result)


def test_partial_card_statement_does_not_double_count_with_provisional_payment():
    # Card March purchases are imported, but March is not declared complete.
    result = reconcile_period(_card_month_fixture(), **MAR, card_complete={})

    assert result.spending == Money(Decimal("300.00"))
    assert result.uncertain == (Money(Decimal("300.00")),)
    assert "Card statement missing – payment provisional" in labels(result)
    assert "Card statement incomplete – purchases not counted" in labels(result)


def test_card_completion_replaces_provisional_payment_with_purchases():
    txs = _card_month_fixture()
    before = reconcile_period(txs, **MAR, card_complete={})
    after = reconcile_period(txs, **MAR, card_complete={"card": [(2025, 3)]})

    assert before.spending == after.spending == Money(Decimal("300.00"))
    assert after.uncertain == ()
    assert by_id(after, "pay").flow == "card_payment"


def test_card_coverage_predicate_is_accepted():
    result = reconcile_period(
        _card_month_fixture(),
        **MAR,
        card_complete=lambda acc, y, m: acc == "card" and m == 3,
    )

    assert result.spending == Money(Decimal("300.00"))
    assert result.uncertain == ()


def test_unequal_purchases_and_repayment_are_not_compared():
    txs = [
        tx(
            "pay",
            "chk",
            amount="-200.00",
            on=(2025, 3, 25),
            desc="Card payment",
            flow_hint="card_payment",
            related_account_id="card",
        ),
        tx(
            "p1",
            "card",
            kind="credit_card",
            amount="-300.00",
            on=(2025, 3, 10),
            desc="Shop",
            category="Shopping",
        ),
    ]

    result = reconcile_period(txs, **MAR, card_complete={"card": [(2025, 3)]})

    assert result.spending == Money(Decimal("300.00"))
    assert result.uncertain == ()
    assert result.needs_review == ()
    assert by_id(result, "pay").flow == "card_payment"


# --- Refunds and categories -------------------------------------------------


def test_refund_posts_in_its_own_month_against_its_category():
    txs = [
        tx(
            "buy",
            "chk",
            amount="-80.00",
            on=(2025, 1, 10),
            desc="Grocer",
            category="Groceries",
        ),
        tx(
            "ref",
            "chk",
            amount="25.00",
            on=(2025, 2, 3),
            desc="Grocer refund",
            category="Groceries",
            flow_hint="refund",
        ),
    ]

    jan = reconcile_period(txs, start=date(2025, 1, 1), end=date(2025, 1, 31))
    feb = reconcile_period(txs, start=date(2025, 2, 1), end=date(2025, 2, 28))
    both = reconcile_period(txs, **JAN_FEB)

    assert jan.spending == Money(Decimal("80.00"))
    assert feb.spending == Money(Decimal("-25.00"))
    assert feb.income == Money(Decimal("0"))
    assert both.spending == Money(Decimal("55.00"))
    assert both.category_totals["Groceries"] == Money(Decimal("55.00"))


def test_refund_posting_in_period_offsets_purchase_from_earlier_history():
    txs = [
        tx(
            "buy",
            "card",
            kind="credit_card",
            amount="-80.00",
            on=(2025, 2, 10),
            desc="Grocer",
            category="Groceries",
        ),
        tx(
            "ref",
            "card",
            kind="credit_card",
            amount="25.00",
            on=(2025, 3, 3),
            desc="Refund",
            category="Groceries",
            flow_hint="refund",
        ),
    ]

    result = reconcile_period(
        txs, **MAR, card_complete={"card": [(2025, 2), (2025, 3)]}
    )

    assert result.spending == Money(Decimal("-25.00"))
    assert result.income == Money(Decimal("0"))


def test_low_confidence_category_is_never_confident():
    txs = [
        tx(
            "d",
            "chk",
            amount="-9.99",
            on=(2025, 3, 2),
            desc="Unknown shop",
            category="Dining",
            category_confident=False,
        )
    ]

    result = reconcile_period(txs, **MAR)

    row = by_id(result, "d")
    assert row.category == "Needs review"
    assert row.confidence == "uncertain"
    assert row.label == "Needs review"
    assert "Dining" not in result.category_totals


def test_category_correction_is_confident_and_references_correction():
    txs = [tx("d", "chk", amount="-12.40", on=(2025, 3, 8), desc="ACME LTD")]
    fps = assign_fingerprints(txs)

    result = reconcile_period(
        txs, **MAR, overrides=[Correction("corr-9", fps["d"], "category", "Utilities")]
    )

    row = by_id(result, "d")
    assert row.category == "Utilities"
    assert row.confidence == "confident"
    assert row.source == "correction"
    assert row.correction_id == "corr-9"
    assert result.uncertain == ()


def test_ignored_transaction_is_excluded_from_totals():
    txs = [tx("d", "chk", amount="-40.00", on=(2025, 3, 8), desc="Duplicate")]
    fps = assign_fingerprints(txs)

    result = reconcile_period(
        txs, **MAR, overrides=[Correction("corr-2", fps["d"], "ignore")]
    )

    assert result.spending == Money(Decimal("0"))
    assert by_id(result, "d").flow == "ignored"


# --- Identities, totals and exact money -------------------------------------


def test_totals_are_consistent_across_mixed_period():
    txs = [
        tx(
            "pay",
            "chk",
            amount="2000.00",
            on=(2025, 3, 28),
            desc="Salary",
            flow_hint="income",
        ),
        tx(
            "rent",
            "chk",
            amount="-800.00",
            on=(2025, 3, 1),
            desc="Rent",
            category="Housing",
        ),
        tx("unk", "chk", amount="-12.40", on=(2025, 3, 8), desc="ACME LTD"),
        tx(
            "ref",
            "chk",
            amount="25.00",
            on=(2025, 3, 9),
            desc="Refund",
            category="Housing",
            flow_hint="refund",
        ),
    ]

    result = reconcile_period(txs, **MAR)

    assert result.income.amount - result.spending.amount == result.savings.amount
    assert (
        sum((v.amount for v in result.category_totals.values()), Decimal("0"))
        == result.spending.amount
    )
    assert result.spending == Money(Decimal("787.40"))
    assert result.savings == Money(Decimal("1212.60"))


def test_decimal_arithmetic_is_exact():
    txs = [
        tx("a", "chk", amount="0.10", on=(2025, 3, 1), desc="A", flow_hint="income"),
        tx("b", "chk", amount="0.20", on=(2025, 3, 2), desc="B", flow_hint="income"),
    ]

    result = reconcile_period(txs, **MAR)

    assert result.income.amount == Decimal("0.30")
    assert type(result.income.amount) is Decimal
    assert result.income.currency == "GBP"


def test_float_amounts_are_rejected():
    with pytest.raises(TypeError):
        Transaction(
            tx_id="f",
            account_id="chk",
            account_kind="bank",
            posted_on=date(2025, 3, 1),
            amount=12.4,  # type: ignore[arg-type]
            description="float",
            source_ref="r",
            import_batch_id="b",
        )


def test_money_module_has_no_float_types():
    source = Path(ff.__file__).read_text(encoding="utf-8")
    assert "float" not in source


def test_fingerprints_distinguish_same_day_duplicates_and_ignore_input_order():
    txs = [
        tx("c1", "chk", amount="-5.00", on=(2025, 3, 4), desc="Coffee", ref="r1"),
        tx("c2", "chk", amount="-5.00", on=(2025, 3, 4), desc="coffee ", ref="r2"),
    ]

    forward = assign_fingerprints(txs)
    backward = assign_fingerprints(list(reversed(txs)))

    assert forward["c1"] != forward["c2"]
    assert forward == backward


def test_same_day_duplicate_rows_are_both_counted():
    txs = [
        tx("c1", "chk", amount="-5.00", on=(2025, 3, 4), desc="Coffee", ref="r1"),
        tx("c2", "chk", amount="-5.00", on=(2025, 3, 4), desc="Coffee", ref="r2"),
    ]

    result = reconcile_period(txs, **MAR)

    assert result.spending == Money(Decimal("10.00"))


def test_reimport_of_same_fingerprint_is_not_double_counted():
    txs = [
        tx("c1", "chk", amount="-5.00", on=(2025, 3, 4), desc="Coffee", ref="r1"),
    ]
    fps = assign_fingerprints(txs)
    stored = [
        tx("c1", "chk", amount="-5.00", on=(2025, 3, 4), desc="Coffee", ref="r1"),
        tx(
            "c1-again",
            "chk",
            amount="-5.00",
            on=(2025, 3, 4),
            desc="Coffee",
            ref="r1-reimport",
        ),
    ]
    stored = [Transaction(**{**s.__dict__, "fingerprint": fps["c1"]}) for s in stored]

    result = reconcile_period(stored, **MAR)

    assert result.spending == Money(Decimal("5.00"))


# --- Card settlement coverage and last-decision-wins ------------------------


def _feb_purchases_march_payment(*, settled_on=date(2025, 2, 28), payment="-300.00"):
    return [
        tx(
            "p1",
            "card",
            kind="credit_card",
            amount="-300.00",
            on=(2025, 2, 10),
            desc="Shop",
            category="Shopping",
        ),
        tx(
            "pay",
            "chk",
            amount=payment,
            on=(2025, 3, 25),
            desc="Card payment",
            flow_hint="card_payment",
            related_account_id="card",
            settled_on=settled_on,
        ),
    ]


def test_feb_complete_purchases_and_march_incomplete_payment_settling_feb_count_once():
    txs = _feb_purchases_march_payment()
    coverage = {"card": [(2025, 2)]}

    feb = reconcile_period(txs, **FEB, card_complete=coverage)
    mar = reconcile_period(txs, **MAR, card_complete=coverage)

    assert feb.spending == Money(Decimal("300.00"))
    assert mar.spending == Money(Decimal("0"))
    assert feb.spending.amount + mar.spending.amount == Decimal("300.00")
    assert by_id(mar, "pay").flow == "card_payment"
    assert mar.uncertain == ()
    assert feb.coverage_complete is True


def test_payment_coverage_is_checked_at_settled_on_not_posted_on():
    txs = _feb_purchases_march_payment()

    feb = reconcile_period(txs, **FEB, card_complete={})
    mar = reconcile_period(txs, **MAR, card_complete={})

    # Feb statement incomplete and the payment settles Feb: it represents Feb,
    # so the Feb purchases are withheld and the payment is the provisional spend.
    assert feb.spending == Money(Decimal("0"))
    assert mar.spending == Money(Decimal("300.00"))
    assert mar.uncertain == (Money(Decimal("300.00")),)
    assert "Card statement incomplete – purchases not counted" in labels(feb)
    assert feb.coverage_complete is False


def test_payment_without_settled_on_falls_back_to_posted_on_coverage():
    txs = _feb_purchases_march_payment(settled_on=None)
    coverage = {"card": [(2025, 2)]}

    mar = reconcile_period(txs, **MAR, card_complete=coverage)

    # Legacy rows: March (posted_on) is not declared complete, so the payment
    # stays provisional.
    assert by_id(mar, "pay").flow == "spending"
    assert mar.spending == Money(Decimal("300.00"))
    assert mar.uncertain == (Money(Decimal("300.00")),)
    assert "Card statement missing – payment provisional" in labels(mar)


def test_incomplete_month_without_provisional_payment_counts_purchases_provisionally():
    txs = [
        tx(
            "p1",
            "card",
            kind="credit_card",
            amount="-300.00",
            on=(2025, 2, 10),
            desc="Shop",
            category="Shopping",
        ),
    ]

    feb = reconcile_period(txs, **FEB, card_complete={})

    assert feb.spending == Money(Decimal("300.00"))
    assert feb.uncertain == (Money(Decimal("300.00")),)
    assert by_id(feb, "p1").confidence == "uncertain"
    assert feb.coverage_complete is False
    assert "Card statement incomplete – purchases counted provisionally" in labels(feb)
    assert feb.savings == Money(Decimal("-300.00"))


def test_partial_purchases_withheld_only_for_month_represented_by_payment():
    txs = _feb_purchases_march_payment() + [
        tx(
            "p3",
            "card",
            kind="credit_card",
            amount="-120.00",
            on=(2025, 3, 10),
            desc="Cinema",
            category="Leisure",
        ),
    ]

    mar = reconcile_period(txs, **MAR, card_complete={})

    # Payment settles Feb (provisional, Feb not declared complete): Feb purchases
    # are withheld. No payment represents March, so March purchases count provisionally.
    assert by_id(mar, "p3").flow == "spending"
    assert mar.spending == Money(Decimal("420.00"))
    assert set(mar.uncertain) == {Money(Decimal("300.00")), Money(Decimal("120.00"))}
    assert mar.coverage_complete is False


def test_refund_in_incomplete_month_is_withheld_when_payment_represents_it():
    txs = [
        tx(
            "p1",
            "card",
            kind="credit_card",
            amount="-120.00",
            on=(2025, 3, 10),
            desc="Shop",
            category="Shopping",
        ),
        tx(
            "ref",
            "card",
            kind="credit_card",
            amount="25.00",
            on=(2025, 3, 12),
            desc="Refund",
            category="Shopping",
            flow_hint="refund",
        ),
        tx(
            "pay",
            "chk",
            amount="-95.00",
            on=(2025, 3, 31),
            desc="Card payment",
            flow_hint="card_payment",
            related_account_id="card",
            settled_on=date(2025, 3, 31),
        ),
    ]

    mar = reconcile_period(txs, **MAR, card_complete={})

    assert by_id(mar, "ref").flow == "held"
    assert by_id(mar, "p1").flow == "held"
    assert mar.spending == Money(Decimal("95.00"))


def test_last_decision_wins_when_confirm_then_reject():
    txs = [
        tx("out", "chk", amount="-500.00", on=(2025, 3, 5), desc="To savings"),
        tx("in", "sav", amount="500.00", on=(2025, 3, 5), desc="From current"),
    ]
    fps = assign_fingerprints(txs)
    overrides = [
        Correction("c-confirm", fps["out"], "transfer_confirm", fps["in"]),
        Correction("c-reject", fps["out"], "transfer_reject", fps["in"]),
    ]

    result = reconcile_period(txs, **MAR, overrides=overrides)

    assert result.transfers == ()
    assert result.suspected_transfer_count == 0
    assert result.spending == Money(Decimal("500.00"))


def test_last_decision_wins_when_reject_then_confirm():
    txs = [
        tx("out", "chk", amount="-500.00", on=(2025, 3, 5), desc="To savings"),
        tx("in", "sav", amount="500.00", on=(2025, 3, 5), desc="From current"),
    ]
    fps = assign_fingerprints(txs)
    overrides = [
        Correction("c-reject", fps["out"], "transfer_reject", fps["in"]),
        Correction("c-confirm", fps["out"], "transfer_confirm", fps["in"]),
    ]

    result = reconcile_period(txs, **MAR, overrides=overrides)

    assert len(result.transfers) == 1
    assert result.transfers[0].correction_id == "c-confirm"
    assert result.spending == Money(Decimal("0"))


# --- Correction store -------------------------------------------------------


def _store(tmp_path):
    return CorrectionStore(tmp_path / "corrections.json")


def test_store_reimport_is_upsert_and_preserves_totals(tmp_path):
    store = _store(tmp_path)
    batch = [
        tx(
            "out",
            "chk",
            amount="-500.00",
            on=(2025, 3, 5),
            desc="To savings",
            ref="s-out",
        ),
        tx(
            "in",
            "sav",
            amount="500.00",
            on=(2025, 3, 5),
            desc="From current",
            ref="s-in",
        ),
        tx("u", "chk", amount="-12.40", on=(2025, 3, 8), desc="ACME LTD", ref="s-u"),
    ]

    first = store.import_transactions(batch)
    second = store.import_transactions(batch)
    snap = store.read()

    assert (first.added, first.skipped) == (3, 0)
    assert (second.added, second.skipped, second.conflicts) == (0, 3, 0)
    assert len(snap.transactions) == 3


def test_store_corrections_persist_across_reimport(tmp_path):
    store = _store(tmp_path)
    store.import_transactions(
        [
            tx(
                "out",
                "chk",
                amount="-500.00",
                on=(2025, 3, 5),
                desc="To savings",
                ref="s-out",
            ),
            tx(
                "in",
                "sav",
                amount="500.00",
                on=(2025, 3, 5),
                desc="From current",
                ref="s-in",
            ),
        ]
    )
    snap = store.read()
    out_fp = next(t.fingerprint for t in snap.transactions if t.tx_id == "out")
    in_fp = next(t.fingerprint for t in snap.transactions if t.tx_id == "in")
    store.append_correction(kind="transfer_confirm", fingerprint=out_fp, value=in_fp)

    store.import_transactions(
        [
            tx(
                "out",
                "chk",
                amount="-500.00",
                on=(2025, 3, 5),
                desc="To savings",
                ref="s-out",
            ),
            tx(
                "in",
                "sav",
                amount="500.00",
                on=(2025, 3, 5),
                desc="From current",
                ref="s-in",
            ),
        ]
    )
    snap = store.read()
    result = reconcile_period(
        list(snap.transactions), **MAR, overrides=list(snap.corrections)
    )

    assert len(snap.corrections) == 1
    assert result.spending == Money(Decimal("0"))
    assert len(result.transfers) == 1
    assert result.suspected_transfer_count == 0


def test_store_changed_value_is_recorded_as_conflict_not_overwritten(tmp_path):
    store = _store(tmp_path)
    store.import_transactions(
        [tx("u", "chk", amount="-12.40", on=(2025, 3, 8), desc="ACME", ref="s-u")]
    )

    changed = store.import_transactions(
        [tx("u", "chk", amount="-12.50", on=(2025, 3, 8), desc="ACME", ref="s-u")]
    )
    again = store.import_transactions(
        [tx("u", "chk", amount="-12.50", on=(2025, 3, 8), desc="ACME", ref="s-u")]
    )
    snap = store.read()
    result = reconcile_period(list(snap.transactions), **MAR)

    assert changed.conflicts == 1
    assert again.conflicts == 0
    assert len(snap.conflicts) == 1
    assert [t.amount for t in snap.transactions] == [Decimal("-12.40")]
    assert result.spending == Money(Decimal("12.40"))


def test_store_orphaned_correction_is_kept_and_reported(tmp_path):
    store = _store(tmp_path)
    store.import_transactions(
        [tx("u", "chk", amount="-12.40", on=(2025, 3, 8), desc="ACME", ref="s-u")]
    )
    fp = store.read().transactions[0].fingerprint
    store.append_correction(kind="category", fingerprint=fp, value="Utilities")

    # Superset re-import keeps the corrected row: no orphan, totals stable.
    reimport = store.import_transactions(
        [
            tx("u", "chk", amount="-12.40", on=(2025, 3, 8), desc="ACME", ref="s-u"),
            tx(
                "other", "chk", amount="-1.00", on=(2025, 3, 9), desc="Other", ref="s-o"
            ),
        ]
    )
    snap = store.read()
    result = reconcile_period(
        list(snap.transactions), **MAR, overrides=list(snap.corrections)
    )

    assert len(snap.corrections) == 1
    assert reimport.orphans == ()
    assert store.list_orphans() == ()
    assert result.spending == Money(Decimal("13.40"))
    assert by_id(result, "u").category == "Utilities"


def test_store_reimport_missing_corrected_row_reports_orphan(tmp_path):
    store = _store(tmp_path)
    store.import_transactions(
        [
            tx("u", "chk", amount="-12.40", on=(2025, 3, 8), desc="ACME", ref="s-u"),
            tx("v", "chk", amount="-1.00", on=(2025, 3, 9), desc="Other", ref="s-v"),
        ]
    )
    fp = next(t.fingerprint for t in store.read().transactions if t.tx_id == "u")
    store.append_correction(kind="category", fingerprint=fp, value="Utilities")

    # Batch for the same account omits the corrected row.
    reimport = store.import_transactions(
        [tx("v", "chk", amount="-1.00", on=(2025, 3, 9), desc="Other", ref="s-v")]
    )

    assert [o.fingerprint for o in reimport.orphans] == [fp]
    assert reimport.orphans[0].correction_id == "corr-1"
    assert reimport.added == reimport.conflicts == 0
    assert fp in {t.fingerprint for t in store.read().transactions}


def test_store_keeps_same_day_duplicates_across_reimports(tmp_path):
    store = _store(tmp_path)
    batch = [
        tx("c1", "chk", amount="-5.00", on=(2025, 3, 4), desc="Coffee", ref="r1"),
        tx("c2", "chk", amount="-5.00", on=(2025, 3, 4), desc="Coffee", ref="r2"),
    ]
    store.import_transactions(batch)
    store.import_transactions(batch)

    result = reconcile_period(list(store.read().transactions), **MAR)

    assert len(store.read().transactions) == 2
    assert result.spending == Money(Decimal("10.00"))


def test_store_writes_schema_version_and_rejects_unknown_version(tmp_path):
    path = tmp_path / "corrections.json"
    store = CorrectionStore(path)
    store.import_transactions(
        [tx("u", "chk", amount="-1.00", on=(2025, 3, 8), desc="X", ref="s-u")]
    )

    assert '"schemaVersion": 1' in path.read_text(encoding="utf-8")
    path.write_text(
        '{"schemaVersion": 99, "imports": [], "corrections": []}', encoding="utf-8"
    )

    with pytest.raises(SchemaVersionError):
        store.read()


def test_store_writes_atomically_without_leftover_temp_files(tmp_path):
    store = _store(tmp_path)
    store.import_transactions(
        [tx("u", "chk", amount="-1.00", on=(2025, 3, 8), desc="X", ref="s-u")]
    )
    store.append_correction(
        kind="ignore", fingerprint=store.read().transactions[0].fingerprint
    )

    assert sorted(p.name for p in tmp_path.iterdir()) == ["corrections.json"]
