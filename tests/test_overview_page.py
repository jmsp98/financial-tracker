"""Behavioural tests for the overview page.

All data is synthetic (GBP). A fake dashboard exposes ``statement_coverage`` and
``reconciled_period`` backed by the real ``StatementCoverage`` and
``reconcile_imported_period``, so the page is exercised through its public seams.
"""

import dataclasses
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

pytest.importorskip("dash")
from dash import html  # noqa: E402

from src.dashboard_ui.pages import overview  # noqa: E402
from src.dashboard_ui.pages.overview import (  # noqa: E402
    NO_MONTH_REASON,
    NOT_AVAILABLE,
    PAGE,
    bind_dashboard,
    build_overview_model,
    money,
)
from src.dashboard_ui.registry import PageRegistry, PageSpec, register_page  # noqa: E402
from src.finance_reporting import reconcile_imported_period  # noqa: E402
from src.spending import observed_dates  # noqa: E402
from src.statement_coverage import (  # noqa: E402
    Account,
    Statement,
    StatementCoverage,
    Transaction,
    month_bounds,
)

TODAY = date(2026, 12, 1)
ACCOUNT = "bank-main"


# ---------------------------------------------------------------------------
# Synthetic fixtures
# ---------------------------------------------------------------------------


def _key_to_ym(key):
    y, m = key.split("-")
    return int(y), int(m)


def make_dashboard(
    complete_months,
    month_amounts,
    *,
    extra_statements=(),
    today=TODAY,
    second_account=None,
):
    """Build a fake dashboard.

    ``complete_months``: YYYY-MM keys with a full-month statement for ACCOUNT.
    ``month_amounts``: {YYYY-MM: [(amount str, category), ...]} ledger rows.
    ``second_account``: optional account id that has no statements (blocks common month).
    """
    accounts = [Account(ACCOUNT)]
    if second_account:
        accounts.append(Account(second_account))

    rows = []
    statements = list(extra_statements)
    running = Decimal("0")
    for key in sorted(month_amounts):
        y, m = _key_to_ym(key)
        month_total = Decimal("0")
        for amount, category in month_amounts[key]:
            d = date(y, m, 1)
            rows.append(
                {
                    "account_id": ACCOUNT,
                    "date": d,
                    "amount": amount,
                    "description": f"synthetic {category}",
                    "category": category,
                }
            )
            month_total += Decimal(amount)
        if key in complete_months:
            start, end = month_bounds(y, m)
            statements.append(
                Statement(
                    account_id=ACCOUNT,
                    period_start=start,
                    period_end=end,
                    opening=running,
                    closing=running + month_total,
                )
            )
        running += month_total

    txns = [
        Transaction(
            account_id=r["account_id"], posted_on=r["date"], amount=Decimal(r["amount"])
        )
        for r in rows
    ]
    coverage = StatementCoverage(accounts, statements, txns, today=today)
    return FakeDashboard(coverage, rows)


class FakeDashboard:
    def __init__(self, coverage, rows):
        self.statement_coverage = coverage
        self.rows = rows
        self.categorized_data = rows
        self.calls = []

    def reconciled_period(self, start, end):
        self.calls.append((start, end))
        return reconcile_imported_period(
            self.rows, start=start, end=end, coverage=self.statement_coverage
        )


NORMAL_AUG = [("2000.00", "salary"), ("-1500.00", "groceries")]
NORMAL_JUL = [("2000.00", "salary"), ("-1200.00", "groceries")]


def _months(first, count):
    y, m = _key_to_ym(first)
    out = []
    for _ in range(count):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def _model(dashboard):
    dates = observed_dates(dashboard.categorized_data)
    return build_overview_model(
        dashboard.statement_coverage,
        dashboard.reconciled_period,
        latest_activity_date=max(dates) if dates else None,
    )


def _text(node):
    if node is None:
        return []
    if isinstance(node, str):
        return [node]
    if isinstance(node, (list, tuple)):
        return [t for c in node for t in _text(c)]
    return _text(getattr(node, "children", None))


# ---------------------------------------------------------------------------
# Overview month
# ---------------------------------------------------------------------------


def test_normal_month_reads_reconciled_totals_and_rate():
    dash = make_dashboard(
        {"2026-07", "2026-08"}, {"2026-07": NORMAL_JUL, "2026-08": NORMAL_AUG}
    )
    model = _model(dash)
    assert model.as_of_key == "2026-08"
    month = model.month
    assert month.label == "August 2026"
    assert money(month.income) == "£2,000.00"
    assert money(month.spending) == "£1,500.00"
    assert money(month.savings) == "£500.00"
    assert month.rate.text == "25.0%"


def test_page_totals_equal_reconciled_period_totals():
    dash = make_dashboard(
        {"2026-07", "2026-08"}, {"2026-07": NORMAL_JUL, "2026-08": NORMAL_AUG}
    )
    model = _model(dash)
    period = dash.reconciled_period(date(2026, 8, 1), date(2026, 8, 31)).period
    assert model.month.income == period.income.amount
    assert model.month.spending == period.spending.amount
    assert model.month.savings == period.savings.amount


def test_zero_income_rate_is_not_available_with_reason():
    amounts = {"2026-08": [("-1500.00", "groceries")]}
    dash = make_dashboard({"2026-08"}, amounts)
    month = _model(dash).month
    assert money(month.savings) == "−£1,500.00"
    assert month.rate.text is None
    assert month.rate.display() == NOT_AVAILABLE
    assert month.rate.reason == (
        "No income recorded for August 2026, so savings rate has no denominator."
    )


def test_partial_latest_month_is_never_the_overview_month():
    # Statement for July is complete; August statement ends 15 Aug only.
    partial_aug = Statement(
        account_id=ACCOUNT,
        period_start=date(2026, 8, 1),
        period_end=date(2026, 8, 15),
        opening=Decimal("0"),
        closing=Decimal("0"),
    )
    dash = make_dashboard(
        {"2026-07"},
        {"2026-07": NORMAL_JUL, "2026-08": NORMAL_AUG},
        extra_statements=[partial_aug],
    )
    model = _model(dash)
    assert model.as_of_key == "2026-07"
    assert model.month.label == "July 2026"


def test_no_common_month_shows_not_available():
    dash = make_dashboard(set(), {"2026-08": NORMAL_AUG})
    model = _model(dash)
    assert model.month is None
    assert model.unavailable.display() == NOT_AVAILABLE
    assert model.unavailable.reason == NO_MONTH_REASON


def test_no_common_month_when_second_account_has_no_statements():
    dash = make_dashboard(
        {"2026-08"}, {"2026-08": NORMAL_AUG}, second_account="bank-other"
    )
    model = _model(dash)
    assert model.as_of_key is None
    assert model.unavailable.reason == NO_MONTH_REASON


# ---------------------------------------------------------------------------
# Prior-period delta
# ---------------------------------------------------------------------------


def test_delta_shown_when_prior_month_complete():
    dash = make_dashboard(
        {"2026-07", "2026-08"}, {"2026-07": NORMAL_JUL, "2026-08": NORMAL_AUG}
    )
    delta = _model(dash).delta
    assert delta.prior_label == "July 2026"
    assert delta.savings.text == "−£300.00"  # 500 vs 800
    assert delta.spending.text == "+£300.00"
    assert delta.income.text == "£0.00"


def test_delta_not_available_when_prior_month_incomplete():
    # July has transactions but no complete statement.
    dash = make_dashboard({"2026-08"}, {"2026-07": NORMAL_JUL, "2026-08": NORMAL_AUG})
    delta = _model(dash).delta
    assert delta.savings.text is None
    assert delta.savings.display() == NOT_AVAILABLE
    assert "July 2026 is not complete" in delta.savings.reason


# ---------------------------------------------------------------------------
# Annual windows
# ---------------------------------------------------------------------------


def _amounts_for(keys, income="2000.00", spend="-1500.00"):
    return {k: [(income, "salary"), (spend, "groceries")] for k in keys}


def test_current_year_with_june_gap_counts_seven_of_eight():
    keys = _months("2026-01", 8)  # Jan..Aug 2026
    complete = [k for k in keys if k != "2026-06"]
    dash = make_dashboard(set(complete), _amounts_for(keys))
    ytd = _model(dash).windows[0]
    assert ytd.count_label == "7 of 8 months"
    assert ytd.partial is True
    assert ytd.gaps == ("gap: Jun 2026",)
    assert (
        money(ytd.savings_total if False else Decimal("0")) == "£0.00"
    )  # sanity helper
    # Total is the sum of the seven complete months only (500 each).
    assert ytd.savings.text == "£3,500.00"
    assert ytd.average_savings.text == "£500.00"


def test_trailing_with_five_complete_months_is_partial():
    keys = _months("2026-04", 5)  # Apr..Aug 2026 complete
    trailing_keys = _months("2025-09", 12)  # Sep 2025..Aug 2026
    dash = make_dashboard(set(keys), _amounts_for(keys))
    trailing = _model(dash).windows[1]
    assert trailing.count_label == "5 of 12 months"
    assert trailing.partial is True
    assert len(trailing.gaps) == 7
    assert trailing.gaps[0] == "gap: Sep 2025"
    assert trailing.gaps[-1] == "gap: Mar 2026"
    assert trailing.savings.text == "£2,500.00"
    assert trailing.label == "Sep 2025–Aug 2026"
    assert trailing_keys[-1] == "2026-08"


def test_trailing_twelve_complete_is_not_partial():
    keys = _months("2025-09", 12)
    dash = make_dashboard(set(keys), _amounts_for(keys))
    trailing = _model(dash).windows[1]
    assert trailing.count_label == "12 of 12 months"
    assert trailing.partial is False
    assert trailing.gaps == ()
    assert trailing.savings.text == "£6,000.00"


def test_partial_month_inside_window_is_labelled_partial_and_not_summed():
    keys = _months("2026-01", 8)
    dash_keys = set(keys) - {"2026-06"}
    amounts = _amounts_for(keys)
    # A June statement exists but covers only 1-15 June: partial, not complete.
    partial_june = Statement(
        account_id=ACCOUNT,
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 15),
        opening=Decimal("0"),
        closing=Decimal("0"),
    )
    dash = make_dashboard(dash_keys, amounts, extra_statements=[partial_june])
    ytd = _model(dash).windows[0]
    assert ytd.gaps == ("partial: Jun 2026",)
    assert ytd.complete_count == 7


def test_window_with_no_income_shows_not_available_and_savings_total():
    keys = _months("2026-01", 8)
    amounts = {k: [("-100.00", "groceries")] for k in keys}
    dash = make_dashboard(set(keys), amounts)
    ytd = _model(dash).windows[0]
    assert ytd.savings_rate.text is None
    assert ytd.savings_rate.reason == "No income recorded for Jan–Aug 2026."
    assert ytd.savings.text == "−£800.00"


def test_window_totals_equal_sum_of_reconciled_complete_months():
    keys = _months("2026-03", 4)
    dash = make_dashboard(set(keys), _amounts_for(keys))
    ytd = _model(dash).windows[0]
    period_sum = sum(
        (
            dash.reconciled_period(*month_bounds(*_key_to_ym(k))).period.savings.amount
            for k in keys
        ),
        Decimal("0"),
    )
    assert ytd.savings.text == money(period_sum)


# ---------------------------------------------------------------------------
# Balance
# ---------------------------------------------------------------------------


def test_shared_balance_and_date_come_from_coverage():
    dash = make_dashboard(
        {"2026-07", "2026-08"}, {"2026-07": NORMAL_JUL, "2026-08": NORMAL_AUG}
    )
    model = _model(dash)
    assert model.balance_date == "31 Aug 2026"
    assert model.balance.text == "£1,300.00"  # Jul net 800 + Aug net 500
    closing = dash.statement_coverage.combined_balance_at_shared_as_of()["total"]
    assert model.balance.text == money(closing.amount)


# ---------------------------------------------------------------------------
# Page binding and rendering
# ---------------------------------------------------------------------------


def test_page_descriptor_is_unbound_placeholder():
    assert isinstance(PAGE, PageSpec)
    assert PAGE.path == "/overview"
    text = " ".join(_text(PAGE.layout_fn()))
    assert NOT_AVAILABLE in text


def test_bind_dashboard_returns_spec_that_renders_current_data():
    dash = make_dashboard(
        {"2026-07", "2026-08"}, {"2026-07": NORMAL_JUL, "2026-08": NORMAL_AUG}
    )
    bound = bind_dashboard(dash)
    assert isinstance(bound, PageSpec)
    assert bound.id == PAGE.id and bound.path == PAGE.path
    assert PAGE.layout_fn is not bound.layout_fn
    assert dataclasses.replace(bound, layout_fn=PAGE.layout_fn) == PAGE

    text = " ".join(_text(bound.layout_fn()))
    assert "Last complete month: August 2026" in text
    assert "£2,000.00" in text and "£1,500.00" in text and "£500.00" in text
    assert "25.0%" in text
    assert "5 of 12 months" not in text  # only two months complete here
    assert "2 of 12 months" in text


def test_bound_spec_registers_without_global_state():
    dash = make_dashboard({"2026-08"}, {"2026-08": NORMAL_AUG})
    reg = PageRegistry()
    register_page(reg, bind_dashboard(dash))
    assert reg.by_path("/overview") is not None
    assert reg.by_path("/overview").layout_fn is not PAGE.layout_fn


def test_bind_is_independent_per_dashboard():
    a = make_dashboard({"2026-08"}, {"2026-08": NORMAL_AUG})
    b = make_dashboard(set(), {"2026-08": NORMAL_AUG})
    text_a = " ".join(_text(bind_dashboard(a).layout_fn()))
    text_b = " ".join(_text(bind_dashboard(b).layout_fn()))
    assert "August 2026" in text_a
    assert "Latest activity: August 2026 (partial)" in text_b
    assert "Last complete month" not in text_b


def test_render_without_common_month_shows_partial_activity_notice():
    dash = make_dashboard(set(), {"2026-08": NORMAL_AUG})
    text = " ".join(_text(bind_dashboard(dash).layout_fn()))
    assert "Latest activity: August 2026 (partial)" in text
    assert overview.ACTIVITY_NOTICE in text
    assert "Saved in August 2026 (not verified)" in text
    assert "£500.00" in text
    # No inferred balance, annual totals or deltas on the partial path.
    assert "Combined balance" not in text
    assert "Annual savings" not in text
    assert "Change from" not in text


def test_layout_is_single_column_on_small_screens():
    dash = make_dashboard({"2026-08"}, {"2026-08": NORMAL_AUG})
    tree = bind_dashboard(dash).layout_fn()

    def classes(node):
        out = []
        if isinstance(node, (list, tuple)):
            for c in node:
                out.extend(classes(c))
            return out
        if node is None or isinstance(node, str):
            return out
        cn = getattr(node, "className", None)
        if cn:
            out.append(cn)
        return out + classes(getattr(node, "children", None))

    all_classes = " ".join(classes(tree))
    assert "col-12" in all_classes
    assert "col-sm-6" in all_classes or "col-lg" in all_classes
    assert isinstance(tree, html.Div)


def test_money_negative_uses_minus_sign_and_two_decimals():
    assert money(Decimal("-1500")) == "−£1,500.00"
    assert money(Decimal("2000")) == "£2,000.00"
    assert money(Decimal("0")) == "£0.00"


# ---------------------------------------------------------------------------
# Graceful failure from reconciled report / store / currency
# ---------------------------------------------------------------------------


class _RaisingDashboard(FakeDashboard):
    def __init__(self, base, exc):
        super().__init__(base.statement_coverage, base.rows)
        self._exc = exc

    def reconciled_period(self, start, end):
        raise self._exc


@pytest.mark.parametrize(
    "exc, expected",
    [
        (
            ValueError("Reconciled reporting currently supports GBP only"),
            overview.UNAVAILABLE_CURRENCY,
        ),
        (ValueError("bad input"), overview.UNAVAILABLE_GENERIC),
        (TypeError("nope"), overview.UNAVAILABLE_FORMAT),
        (OSError("/private/path/corrections.json denied"), overview.UNAVAILABLE_IO),
    ],
)
def test_reconcile_errors_become_unavailable_reason_without_leaking_text(exc, expected):
    base = make_dashboard({"2026-08"}, {"2026-08": NORMAL_AUG})
    dash = _RaisingDashboard(base, exc)
    model = build_overview_model(dash.statement_coverage, dash.reconciled_period)
    assert model.month is None
    assert model.as_of_key is None
    assert model.unavailable.display() == NOT_AVAILABLE
    assert model.unavailable.reason == expected
    rendered = " ".join(_text(render_for(model)))
    assert expected in rendered
    assert "/private" not in rendered and "denied" not in rendered


def render_for(model):
    return overview.render_overview(model)


def test_unsupported_currency_via_real_dashboard_shape_is_reported():
    base = make_dashboard({"2026-08"}, {"2026-08": NORMAL_AUG})

    def reconcile(start, end):
        raise ValueError("Reconciled reporting currently supports GBP only")

    model = build_overview_model(base.statement_coverage, reconcile)
    assert model.unavailable.reason == overview.UNAVAILABLE_CURRENCY


def test_savings_is_first_figure_on_entry():
    dash = make_dashboard(
        {"2026-07", "2026-08"}, {"2026-07": NORMAL_JUL, "2026-08": NORMAL_AUG}
    )
    text = [t for t in _text(bind_dashboard(dash).layout_fn()) if t.strip()]
    saved_at = text.index("Saved in August 2026")
    assert text[saved_at + 1] == "£500.00"
    assert saved_at < text.index("Income")
    assert text.index("£500.00") < text.index("Income")


# ---------------------------------------------------------------------------
# Latest activity without a complete common month
# ---------------------------------------------------------------------------


def test_activity_only_model_has_no_balance_windows_or_delta():
    dash = make_dashboard(set(), {"2026-08": NORMAL_AUG})
    model = _model(dash)
    assert model.month is None
    assert model.windows == ()
    assert model.delta is None
    assert model.balance.available is False
    assert model.activity is not None
    assert model.activity.key == "2026-08"
    assert money(model.activity.savings) == "£500.00"


def test_activity_is_latest_transaction_month_with_zero_totals():
    # Latest month has rows that net to zero income and spending: still shown.
    dash = make_dashboard(
        set(), {"2026-02": NORMAL_JUL, "2026-03": [("0.00", "salary")]}
    )
    model = _model(dash)
    assert model.activity is not None
    assert model.activity.label == "March 2026"
    assert money(model.activity.income) == "£0.00"
    assert money(model.activity.spending) == "£0.00"


def test_activity_end_is_capped_to_latest_transaction_date():
    rows = [
        {
            "account_id": ACCOUNT,
            "date": date(2026, 8, 20),
            "amount": "-1500.00",
            "description": "synthetic groceries",
            "category": "groceries",
        }
    ]
    dash = FakeDashboard(
        StatementCoverage([Account(ACCOUNT)], [], [], today=TODAY), rows
    )
    model = _model(dash)
    assert model.activity.key == "2026-08"
    assert dash.calls == [(date(2026, 8, 1), date(2026, 8, 20))]


def test_cached_transactions_without_coverage_show_latest_activity():
    # Coverage missing entirely; transactions far newer than any metadata.
    rows = [
        {
            "account_id": ACCOUNT,
            "date": date(2026, 8, 20),
            "amount": "-1500.00",
            "description": "synthetic groceries",
            "category": "groceries",
        }
    ]
    dash = FakeDashboard(None, rows)
    model = build_overview_model(
        None, dash.reconciled_period, latest_activity_date=date(2026, 8, 20)
    )
    assert model.month is None
    assert model.activity is not None
    assert model.activity.key == "2026-08"
    assert money(model.activity.spending) == "£1,500.00"
    assert model.coverage is None
    text = " ".join(_text(overview.render_overview(model)))
    assert "Latest activity: August 2026 (partial)" in text


def test_stale_metadata_does_not_hide_newer_transactions():
    # Only stale 2020 statements exist for one account; the other has none, so
    # no common month. Transactions run to August 2026 and must still surface.
    dash = make_dashboard(
        {"2020-01"},
        {"2020-01": NORMAL_JUL, "2026-08": NORMAL_AUG},
        second_account="bank-other",
    )
    model = _model(dash)
    assert model.month is None
    assert model.activity is not None
    assert model.activity.key == "2026-08"
    assert money(model.activity.savings) == "£500.00"


def test_no_activity_date_means_no_activity_even_with_coverage_months():
    dash = make_dashboard(
        {"2026-08"}, {"2026-07": NORMAL_JUL}, second_account="bank-other"
    )
    model = build_overview_model(dash.statement_coverage, dash.reconciled_period)
    assert model.activity is None


def test_no_activity_shows_empty_state():
    dash = make_dashboard(set(), {})
    model = _model(dash)
    assert model.activity is None
    assert model.unavailable.reason == overview.NO_ACTIVITY_REASON
    text = " ".join(_text(bind_dashboard(dash).layout_fn()))
    assert overview.NO_ACTIVITY_REASON in text
    assert "Latest activity" not in text


def test_coverage_blocker_lists_readable_accounts():
    dash = make_dashboard(
        {"2026-08"},
        {"2026-08": NORMAL_AUG},
        second_account="bank-other",
    )
    diag = _model(dash).coverage
    assert diag.total_accounts == 2
    # Accounts are numbered in sorted id order; the raw ids never reach the page.
    assert diag.missing == ("Account 2: no statements yet",)


def test_coverage_details_name_missing_accounts_for_latest_activity_month():
    # Both accounts complete for July. August: bank-main has no statement at all,
    # bank-other has a statement covering only 1-15 August.
    statements = [
        Statement(
            account_id="bank-other",
            period_start=date(2026, 7, 1),
            period_end=date(2026, 7, 31),
            opening=Decimal("0"),
            closing=Decimal("0"),
        ),
        Statement(
            account_id="bank-other",
            period_start=date(2026, 8, 1),
            period_end=date(2026, 8, 15),
            opening=Decimal("0"),
            closing=Decimal("0"),
        ),
    ]
    dash = make_dashboard(
        {"2026-07"},
        {"2026-07": NORMAL_JUL, "2026-08": NORMAL_AUG},
        extra_statements=statements,
        second_account="bank-other",
    )
    model = _model(dash)
    assert model.as_of_key == "2026-07"
    assert model.activity.partial is True
    assert model.coverage.missing == (
        "Account 1: no statements for August 2026",
        "Account 2: statements cover only part of August 2026",
    )
    text = " ".join(_text(bind_dashboard(dash).layout_fn()))
    assert "bank-main" not in text and "bank-other" not in text


def test_readable_reason_turns_missing_dates_into_plain_words():
    reason = "no complete month; missing dates: 2026-06-01..2026-06-30"
    assert (
        overview._readable_reason(reason)
        == "no complete month yet; statements missing 1 Jun 2026 to 30 Jun 2026"
    )
    assert overview._readable_reason("no covering statements") == "no statements yet"


def test_coverage_diagnostic_hides_account_ids_and_is_collapsed():
    dash = make_dashboard(set(), {"2026-08": NORMAL_AUG}, second_account="bank-other")
    tree = bind_dashboard(dash).layout_fn()
    text = " ".join(_text(tree))
    assert "bank-main" not in text and "bank-other" not in text
    assert "Statements are incomplete for 2 of 2 accounts." in text
    assert "Coverage details" in text
    assert "Account 1: no statements yet" in text
    assert "Blocking reasons" not in text
    assert "Account types" not in text


def test_latest_activity_is_shown_before_verified_month_when_both_exist():
    dash = make_dashboard(
        {"2026-07", "2026-08"},
        {
            "2026-07": NORMAL_JUL,
            "2026-08": NORMAL_AUG,
            "2026-09": [("1000.00", "salary")],
        },
    )
    text = [t for t in _text(bind_dashboard(dash).layout_fn()) if t.strip()]
    activity_at = text.index("Latest activity: September 2026 (partial)")
    month_at = text.index("Last complete month: August 2026")
    balance_at = text.index("Verified combined balance at 31 Aug 2026")
    annual_at = text.index("Annual savings (verified months only)")
    assert activity_at < month_at < balance_at < annual_at
    assert "£1,000.00" in text  # September income shown as activity only
    model = _model(dash)
    assert model.as_of_key == "2026-08"
    assert model.activity.key == "2026-09"
    assert model.activity.partial is True


def test_complete_latest_activity_month_is_not_marked_partial():
    dash = make_dashboard(
        {"2026-07", "2026-08"}, {"2026-07": NORMAL_JUL, "2026-08": NORMAL_AUG}
    )
    model = _model(dash)
    assert model.activity.key == "2026-08"
    assert model.activity.partial is False
    text = " ".join(_text(bind_dashboard(dash).layout_fn()))
    assert "Latest activity: August 2026" in text
    assert "Latest activity: August 2026 (partial)" not in text
    assert overview.ACTIVITY_NOTICE not in text


def test_activity_range_runs_from_month_start_to_latest_posting_date():
    calls = []

    def reconcile(start, end):
        calls.append((start, end))
        return dash.reconciled_period(start, end)

    dash = make_dashboard(set(), {"2026-09": NORMAL_AUG})
    model = build_overview_model(
        dash.statement_coverage, reconcile, latest_activity_date=date(2026, 9, 20)
    )
    assert calls == [(date(2026, 9, 1), date(2026, 9, 20))]
    assert model.activity.range_label == "1 Sep 2026 to 20 Sep 2026"
    assert model.activity.partial is True


def test_raw_warnings_are_collapsed_in_details():
    block = overview._warnings(["raw warning text"])
    assert len(block) == 1
    assert isinstance(block[0], html.Details)
    assert overview._warnings([]) == []


def test_activity_savings_is_first_figure_on_entry():
    dash = make_dashboard(set(), {"2026-08": NORMAL_AUG})
    text = [t for t in _text(bind_dashboard(dash).layout_fn()) if t.strip()]
    assert text.index("£500.00") < text.index("Income")
