"""Synthetic tests for statement coverage, reconciliation and the metadata adapter."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.statement_coverage import (
    Account,
    Statement,
    StatementCoverage,
    Transaction,
)
from src.parsers.statement_metadata import (
    extract_statement_metadata,
    reconcile_with_parser_transactions,
)

D = Decimal
TODAY = date(2024, 11, 15)


def d(s: str) -> date:
    return date.fromisoformat(s)


CURRENT = Account("current", "asset")
SAVINGS = Account("savings", "asset")
CARD = Account("card", "liability")


def numeric_example(extra_statements=(), extra_txns=(), today=TODAY):
    statements = [
        Statement(
            "current", d("2024-08-01"), d("2024-08-31"), D("1000.00"), D("1800.00")
        ),
        Statement(
            "current", d("2024-09-01"), d("2024-09-30"), D("1800.00"), D("2000.00")
        ),
        Statement(
            "current", d("2024-10-01"), d("2024-10-31"), D("2000.00"), D("2400.00")
        ),
        Statement(
            "savings", d("2024-08-01"), d("2024-08-31"), D("4900.00"), D("5000.00")
        ),
        Statement(
            "savings", d("2024-09-01"), d("2024-09-30"), D("5000.00"), D("5100.00")
        ),
        Statement("card", d("2024-08-01"), d("2024-08-31"), D("-400.00"), D("-420.00")),
        Statement("card", d("2024-10-01"), d("2024-10-31"), D("-420.00"), D("-500.00")),
        *extra_statements,
    ]
    txns = [
        Transaction("current", d("2024-08-15"), D("800.00")),
        Transaction("savings", d("2024-08-10"), D("100.00")),
        Transaction("card", d("2024-08-20"), D("-20.00")),
        *extra_txns,
    ]
    return StatementCoverage([CURRENT, SAVINGS, CARD], statements, txns, today=today)


# --- spec example -----------------------------------------------------------


def test_synthetic_example_selects_august_and_totals_6380():
    cov = numeric_example()
    assert cov.latest_common_month() == "2024-08"
    assert cov.as_of() == d("2024-08-31")
    result = cov.combined_balance_at_shared_as_of()
    assert result["status"] == "ok"
    assert result["total"].amount == D("6380.00")
    assert result["total"].currency == "GBP"
    amounts = {c["accountId"]: c["balance"].amount for c in result["components"]}
    assert amounts == {
        "current": D("1800.00"),
        "savings": D("5000.00"),
        "card": D("-420.00"),
    }


def test_stale_october_balance_never_used():
    cov = numeric_example()
    result = cov.combined_balance_at(d("2024-08-31"))
    assert result["total"].amount != D("6980.00")
    assert result["total"].amount == D("6380.00")


def test_september_gap_on_card_selects_august():
    cov = numeric_example()
    assert cov.coverage("card").months["2024-09"] == "missing"
    assert cov.coverage("savings").months["2024-10"] == "missing"
    assert cov.latest_common_month() == "2024-08"


def test_all_accounts_complete_selects_latest_common_month():
    stmts = [
        Statement("current", d("2024-09-01"), d("2024-09-30"), D("0"), D("0")),
        Statement("savings", d("2024-09-01"), d("2024-09-30"), D("0"), D("0")),
        Statement("card", d("2024-09-01"), d("2024-09-30"), D("0"), D("0")),
    ]
    cov = StatementCoverage([CURRENT, SAVINGS, CARD], stmts, today=TODAY)
    assert cov.latest_common_month() == "2024-09"
    assert cov.as_of() == d("2024-09-30")


def test_no_common_month_is_null_and_unavailable_with_reason():
    stmts = [
        Statement("current", d("2024-09-01"), d("2024-09-30"), D("0"), D("0")),
        Statement("savings", d("2024-08-01"), d("2024-08-31"), D("0"), D("0")),
    ]
    cov = StatementCoverage([CURRENT, SAVINGS], stmts, today=TODAY)
    assert cov.latest_common_month() is None
    assert cov.as_of() is None
    result = cov.combined_balance_at_shared_as_of()
    assert result["status"] == "unavailable"
    assert result["missing"]


def test_no_statements_is_unavailable():
    cov = StatementCoverage([CURRENT], [], today=TODAY)
    assert cov.latest_common_month() is None
    assert cov.combined_balance_at_shared_as_of()["status"] == "unavailable"


# --- coverage rules ---------------------------------------------------------


def test_coverage_uses_statement_dates_not_transaction_dates():
    base = numeric_example()
    with_late_txn = numeric_example(
        extra_txns=[
            Transaction("card", d("2024-09-28"), D("-1.00")),
        ]
    )
    assert base.coverage("card").months == with_late_txn.coverage("card").months
    assert base.latest_common_month() == with_late_txn.latest_common_month()


def test_partial_month_is_not_common_and_gaps_are_exact():
    stmts = [
        Statement("current", d("2024-08-01"), d("2024-08-14"), D("0"), D("0")),
        Statement("current", d("2024-08-20"), d("2024-08-31"), D("0"), D("0")),
        Statement("savings", d("2024-08-01"), d("2024-08-31"), D("0"), D("0")),
    ]
    cov = StatementCoverage([CURRENT, SAVINGS], stmts, today=TODAY)
    assert cov.coverage("current").months["2024-08"] == "partial"
    assert cov.coverage("current").missing_dates() == [
        {"from": "2024-08-15", "to": "2024-08-19"}
    ]
    assert cov.latest_common_month() is None


def test_adjacent_and_overlapping_periods_merge_before_completeness():
    stmts = [
        Statement("current", d("2024-08-01"), d("2024-08-15"), D("0"), D("0")),
        Statement("current", d("2024-08-16"), d("2024-08-31"), D("0"), D("0")),
        Statement("savings", d("2024-08-01"), d("2024-08-20"), D("0"), D("0")),
        Statement("savings", d("2024-08-21"), d("2024-08-31"), D("0"), D("0")),
    ]
    cov = StatementCoverage([CURRENT, SAVINGS], stmts, today=TODAY)
    assert cov.coverage("current").months["2024-08"] == "complete"
    assert cov.coverage("savings").months["2024-08"] == "complete"


def test_off_cycle_union_and_holes_per_account():
    stmts = [
        Statement("current", d("2024-08-01"), d("2024-08-31"), D("0"), D("0")),
        Statement("current", d("2024-10-01"), d("2024-10-31"), D("0"), D("0")),
        Statement("savings", d("2024-07-15"), d("2024-08-14"), D("0"), D("0")),
        Statement("savings", d("2024-08-15"), d("2024-09-14"), D("0"), D("0")),
    ]
    cov = StatementCoverage([CURRENT, SAVINGS], stmts, today=TODAY)
    assert cov.coverage("savings").missing_dates() == [
        {"from": "2024-07-01", "to": "2024-07-14"},
        {"from": "2024-09-15", "to": "2024-10-31"},
    ]
    assert cov.coverage("savings").complete_months == ["2024-08"]
    assert cov.coverage("savings").months["2024-07"] == "partial"
    assert cov.latest_common_month() == "2024-08"


def test_future_statement_not_treated_as_covered():
    stmts = [
        Statement("current", d("2024-11-01"), d("2024-11-30"), D("0"), D("0")),
        Statement("savings", d("2024-11-01"), d("2024-11-30"), D("0"), D("0")),
    ]
    cov = StatementCoverage([CURRENT, SAVINGS], stmts, today=TODAY)
    assert any(x["kind"] == "future" for x in cov.diagnostics)
    assert cov.latest_common_month() is None
    assert cov.coverage_status("current", d("2024-11-20")) == "future"
    assert cov.covers("current", d("2024-11-20")) is False


def test_fixed_clock_is_used_and_month_end_must_not_be_future():
    stmts = [
        Statement("current", d("2024-09-01"), d("2024-09-30"), D("0"), D("0")),
        Statement("savings", d("2024-09-01"), d("2024-09-30"), D("0"), D("0")),
    ]
    early = StatementCoverage([CURRENT, SAVINGS], stmts, today=date(2024, 9, 20))
    assert any(x["kind"] == "future" for x in early.diagnostics)
    assert early.latest_common_month() is None
    late = StatementCoverage([CURRENT, SAVINGS], stmts, today=date(2024, 10, 1))
    assert late.latest_common_month() == "2024-09"


def test_stale_coverage_is_flagged_not_silently_used():
    stmts = [
        Statement("current", d("2024-01-01"), d("2024-01-31"), D("0"), D("0")),
        Statement("savings", d("2024-01-01"), d("2024-01-31"), D("0"), D("0")),
    ]
    cov = StatementCoverage([CURRENT, SAVINGS], stmts, today=TODAY)
    kinds = {(x["kind"], x["accountId"]) for x in cov.diagnostics}
    assert ("stale", "current") in kinds and ("stale", "savings") in kinds
    assert cov.latest_common_month() == "2024-01"


def test_overlapping_conflicting_statements_are_excluded_not_preferred():
    stmts = [
        Statement("current", d("2024-08-01"), d("2024-08-31"), D("1000"), D("1800")),
        Statement("current", d("2024-08-01"), d("2024-08-31"), D("1000"), D("1900")),
        Statement("savings", d("2024-08-01"), d("2024-08-31"), D("0"), D("0")),
    ]
    cov = StatementCoverage([CURRENT, SAVINGS], stmts, today=TODAY)
    assert any(x["kind"] == "overlap" for x in cov.diagnostics)
    assert cov.latest_common_month() is None
    result = cov.combined_balance_at(d("2024-08-31"))
    assert result["status"] == "unavailable"
    assert result["missing"][0]["accountId"] == "current"
    assert "Conflicting" in result["missing"][0]["reason"]


def test_exact_duplicate_statement_is_collapsed():
    s = Statement("current", d("2024-08-01"), d("2024-08-31"), D("0"), D("0"))
    cov = StatementCoverage([CURRENT], [s, s], today=TODAY)
    assert cov.latest_common_month() == "2024-08"
    assert any(x["kind"] == "duplicate" for x in cov.diagnostics)


def test_unknown_account_statements_ignored():
    stmts = [Statement("ghost", d("2024-08-01"), d("2024-08-31"), D("0"), D("0"))]
    cov = StatementCoverage([CURRENT], stmts, today=TODAY)
    assert cov.latest_common_month() is None


# --- date coverage answer for other domains ---------------------------------


def test_covers_and_coverage_status_answers():
    cov = numeric_example()
    assert cov.coverage_status("current", d("2024-08-15")) == "covered"
    assert cov.coverage_status("card", d("2024-09-15")) == "gap"
    assert cov.coverage_status("nope", d("2024-08-15")) == "unknown_account"
    assert cov.covers("card", d("2024-08-31")) is True
    assert cov.covers("card", d("2024-09-01")) is False


def test_coverage_report_is_dates_only():
    report = numeric_example().coverage_report()
    assert report["latestCommonMonth"] == "2024-08"
    assert report["asOf"] == "2024-08-31"
    assert report["accounts"]["card"]["completeMonths"] == ["2024-08", "2024-10"]


# --- balance rule ----------------------------------------------------------


def test_statement_spanning_past_date_supports_balance_at_31_august():
    stmts = [
        Statement(
            "current", d("2024-08-15"), d("2024-09-14"), D("1000.00"), D("1200.00")
        ),
        Statement(
            "current", d("2024-07-01"), d("2024-08-14"), D("900.00"), D("1000.00")
        ),
    ]
    txns = [
        Transaction("current", d("2024-08-20"), D("100.00")),  # after D, ignored at D
        Transaction("current", d("2024-09-05"), D("100.00")),
    ]
    cov = StatementCoverage([CURRENT], stmts, txns, today=d("2024-10-01"))
    # 31 Aug is in 15 Aug-14 Sep statement; opening 1000 + txns through 31 Aug = 1100
    result = cov.combined_balance_at(d("2024-08-31"))
    assert result["status"] == "ok"
    assert result["total"].amount == D("1100.00")


def test_reconciliation_difference_fails_safe_and_names_account():
    stmts = [
        Statement(
            "savings", d("2024-08-01"), d("2024-08-31"), D("4900.00"), D("4980.00")
        ),
        Statement("current", d("2024-08-01"), d("2024-08-31"), D("0"), D("0")),
    ]
    txns = [
        Transaction("savings", d("2024-08-05"), D("100.00")),
        Transaction("savings", d("2024-08-06"), D("-20.00")),
        Transaction("savings", d("2024-08-07"), D("15.00")),
    ]
    cov = StatementCoverage([SAVINGS, CURRENT], stmts, txns, today=TODAY)
    result = cov.combined_balance_at(d("2024-08-31"))
    assert result == {
        "status": "unavailable",
        "missing": [
            {"accountId": "savings", "reason": "Reconciliation difference £15.00"}
        ],
    }


def test_reconciled_movements_give_total():
    stmts = [
        Statement(
            "savings", d("2024-08-01"), d("2024-08-31"), D("4900.00"), D("4980.00")
        ),
    ]
    txns = [
        Transaction("savings", d("2024-08-05"), D("100.00")),
        Transaction("savings", d("2024-08-06"), D("-20.00")),
    ]
    cov = StatementCoverage([SAVINGS], stmts, txns, today=TODAY)
    result = cov.combined_balance_at(d("2024-08-31"))
    assert result["status"] == "ok"
    assert result["total"].amount == D("4980.00")


def test_missing_covering_statement_fails_safe_and_names_account():
    stmts = [
        Statement("current", d("2024-08-01"), d("2024-08-31"), D("0"), D("0")),
        Statement("savings", d("2024-08-01"), d("2024-08-31"), D("0"), D("0")),
    ]
    cov = StatementCoverage([CURRENT, SAVINGS], stmts, today=TODAY)
    result = cov.combined_balance_at(d("2024-09-30"))
    assert result["status"] == "unavailable"
    assert {m["accountId"] for m in result["missing"]} == {"current", "savings"}
    assert "No covering statement" in result["missing"][0]["reason"]


def test_liability_sign_is_negative_in_total():
    stmts = [
        Statement("current", d("2024-08-01"), d("2024-08-31"), D("100"), D("100")),
        Statement("card", d("2024-08-01"), d("2024-08-31"), D("0"), D("-420.00")),
    ]
    txns = [Transaction("card", d("2024-08-12"), D("-420.00"))]
    cov = StatementCoverage([CURRENT, CARD], stmts, txns, today=TODAY)
    result = cov.combined_balance_at(d("2024-08-31"))
    assert result["total"].amount == D("-320.00")


def test_floats_rejected_for_money():
    with pytest.raises(TypeError):
        Statement("current", d("2024-08-01"), d("2024-08-31"), 1000.0, D("1000"))
    with pytest.raises(TypeError):
        Transaction("current", d("2024-08-01"), 1.5)


def test_no_float_or_dash_in_domain_module():
    import ast
    import src.statement_coverage as mod

    tree = ast.parse(open(mod.__file__, encoding="utf-8").read())
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
            assert not any("dash" in n.lower() for n in names)
        if isinstance(node, ast.Name):
            assert node.id != "float"
        if isinstance(node, ast.Attribute):
            assert node.attr != "float"


# --- adapter ---------------------------------------------------------------

AMEX_TEXT = """American Express
xxxx-xxxxxx-12345 24/11/24
Statement Period From 25October to24November2024
Account Summary
£202.00 - £202.00 + £244.81 = £244.81
"""


def test_amex_adapter_extracts_period_and_liability_sign():
    res = extract_statement_metadata(AMEX_TEXT, account_id="card", kind="liability")
    assert res.ok, res.reason
    s = res.statement
    assert (s.period_start, s.period_end) == (d("2024-10-25"), d("2024-11-24"))
    assert s.opening == D("-202.00")
    assert s.closing == D("-244.81")


def test_amex_adapter_fails_closed_when_summary_does_not_add_up():
    bad = AMEX_TEXT.replace("= £244.81", "= £250.00")
    res = extract_statement_metadata(bad, account_id="card", kind="liability")
    assert not res.ok
    assert res.statement is None


def test_adapter_never_infers_dates_from_transactions():
    text = "American Express\nno period here"
    res = extract_statement_metadata(
        text, account_id="card", kind="liability", bank="amex"
    )
    assert not res.ok
    assert res.statement is None


HSBC_TEXT = """HSBC UK Bank
Statement period 1 Aug 2024 to 31 Aug 2024
BALANCE BROUGHT FORWARD 4,900.00
BALANCE CARRIED FORWARD 4,980.00
"""


def test_hsbc_adapter_text_extracts_period_and_balances():
    res = extract_statement_metadata(HSBC_TEXT, account_id="savings", kind="asset")
    assert res.ok, res.reason
    s = res.statement
    assert (s.period_start, s.period_end) == (d("2024-08-01"), d("2024-08-31"))
    assert s.opening == D("4900.00")
    assert s.closing == D("4980.00")


def test_hsbc_unlabelled_header_and_joined_balance_labels():
    text = """HSBC UK Bank
10 December to 9 January 2025 Account summary
BALANCEBROUGHTFORWARD . 100.00
BALANCECARRIEDFORWARD 120.00
BALANCEBROUGHTFORWARD 120.00
BALANCECARRIEDFORWARD 130.00
"""
    result = extract_statement_metadata(text, account_id="example")

    assert result.ok, result.reason
    assert result.statement.period_start == d("2024-12-10")
    assert result.statement.period_end == d("2025-01-09")
    assert result.statement.opening == D("100.00")
    assert result.statement.closing == D("130.00")


def test_hsbc_adapter_tables_supply_balances():
    text = "HSBC UK Bank\nStatement period 1 Aug 2024 to 31 Aug 2024"
    tables = [
        [
            ["BALANCE BROUGHT FORWARD", "4,900.00"],
            ["BALANCE CARRIED FORWARD", "4,980.00"],
        ]
    ]
    res = extract_statement_metadata(text, account_id="savings", tables=tables)
    assert res.ok, res.reason
    assert res.statement.closing == D("4980.00")


def test_hsbc_adapter_fails_closed_without_balances():
    text = "HSBC UK Bank\nStatement period 1 Aug 2024 to 31 Aug 2024"
    res = extract_statement_metadata(text, account_id="savings")
    assert not res.ok
    assert res.statement is None


def test_unrecognised_bank_fails_closed():
    res = extract_statement_metadata("Some other bank", account_id="x")
    assert not res.ok


def test_adapter_rejects_bad_kind():
    with pytest.raises(ValueError):
        extract_statement_metadata(HSBC_TEXT, account_id="x", kind="weird")


def test_parser_transactions_cross_check():
    stmt = Statement(
        "savings", d("2024-08-01"), d("2024-08-31"), D("4900.00"), D("4980.00")
    )
    ok_txns = [
        SimpleNamespace(date=_dt(2024, 8, 5), amount=100.0),
        SimpleNamespace(date=_dt(2024, 8, 6), amount=-20.0),
    ]
    assert reconcile_with_parser_transactions(stmt, ok_txns).ok
    bad = ok_txns + [SimpleNamespace(date=_dt(2024, 8, 7), amount=15.0)]
    res = reconcile_with_parser_transactions(stmt, bad)
    assert not res.ok


def _dt(y, m, dd):
    from datetime import datetime

    return datetime(y, m, dd)
